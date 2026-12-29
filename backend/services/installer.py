from typing import Any, Callable, Optional
import asyncio
import inspect
import logging
import os
import re
import time
from xml.sax.saxutils import escape as xml_escape

from core.config import Config
from .ssh_service import SSHService
from .validation import ValidationService
from .utils import shell_escape

logger = logging.getLogger(__name__)


# Free space a patch run needs besides the backup: EAR/WAR copies and the exploded deployment.
UPGRADE_WORKING_SPACE_GB = 6


class InstallerService:
    """Download installer kit and run envCheck."""

    def __init__(self, ssh_service: SSHService, validation: ValidationService) -> None:
        self.ssh_service = ssh_service
        self.validation = validation

    def _ensure_oracle_owned_dir_cmd(self, path: str) -> str:
        safe_path = shell_escape(path)
        return (
            "if command -v sudo >/dev/null 2>&1; then "
            f"sudo mkdir -p {safe_path} && "
            f"sudo chown -R oracle:oinstall {safe_path} && "
            f"sudo chmod -R 775 {safe_path}; "
            "else "
            f"mkdir -p {safe_path} && "
            f"if [ \"$(id -un)\" = \"oracle\" ]; then chmod -R 775 {safe_path}; "
            f"else chown -R oracle:oinstall {safe_path} && chmod -R 775 {safe_path}; fi; "
            "fi"
        )

    def _patch_datafile_paths(self, content: str, datafile_dir: Optional[str]) -> str:
        if not datafile_dir:
            return content

        base_dir = datafile_dir.rstrip("/")

        def _repl_datafile(m: re.Match) -> str:
            prefix, path, suffix = m.group(1), m.group(2), m.group(3)
            filename = os.path.basename(path)
            return f'{prefix}{base_dir}/{filename}{suffix}'

        return re.sub(r'(\bDATAFILE=")([^"]+)(")', _repl_datafile, content)

    async def download_and_extract_installer(
        self,
        host: str,
        username: str,
        password: str,
    ) -> dict:
        logs: list[str] = []
        target_dir = "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT"
        repo_dir = Config.REPO_DIR
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        ensure_target_dir_cmd = self._ensure_oracle_owned_dir_cmd(target_dir)

        # If already extracted, skip repo pull/clone and unzip. Proceed directly to scripts.
        await self.ssh_service.execute_command(host, username, password, ensure_target_dir_cmd, get_pty=True)
        check_existing = await self.validation.check_directory_exists(host, username, password, f"{target_dir}/OFS_BD_PACK")
        if check_existing.get("exists"):
            logs.append("[OK] Installer kit already extracted")
            return {"success": True, "logs": logs}

        git_auth_setup = self._git_auth_setup_cmd()
        cmd_prepare = (
            f"{git_auth_setup}"
            f"if [ -d {repo_dir}/.git ]; then "
            f"cd {repo_dir} && "
            f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
            f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
            f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
        )
        result = await self.ssh_service.execute_command(host, username, password, cmd_prepare, timeout=1800, get_pty=True)
        if not result["success"]:
            if result.get("stdout"):
                logs.append(result["stdout"])
            if result.get("stderr"):
                logs.append(result["stderr"])
            return {"success": False, "logs": logs, "error": result.get("stderr") or "Failed to prepare installer repo"}
        logs.append("[OK] Repository ready for installer kit")

        zip_name = (Config.INSTALLER_ZIP_NAME or "").strip()
        if zip_name:
            find_zip_cmd = (
                f"installer_zip=$(find {repo_dir}/BD_PACK -maxdepth 1 -type f -name {shell_escape(zip_name)} -print | head -n 1); "
                "if [ -z \"$installer_zip\" ]; then echo 'INSTALLER_ZIP_NOT_FOUND'; exit 1; fi; "
                "echo $installer_zip"
            )
        else:
            find_zip_cmd = (
                f"installer_zip=$(ls -1t {repo_dir}/BD_PACK/*.zip 2>/dev/null | head -n 1); "
                "if [ -z \"$installer_zip\" ]; then echo 'INSTALLER_ZIP_NOT_FOUND'; exit 1; fi; "
                "echo $installer_zip"
            )
        zip_result = await self.ssh_service.execute_command(host, username, password, find_zip_cmd)
        if not zip_result["success"] or "INSTALLER_ZIP_NOT_FOUND" in zip_result.get("stdout", ""):
            return {"success": False, "logs": logs, "error": "Installer kit zip not found in repo"}

        zip_path = zip_result.get("stdout", "").splitlines()[0].strip()
        logs.append(f"[INFO] Installer zip found: {zip_path}")

        # Requirement: extraction must be performed as the 'oracle' OS user.
        unzip_cmd = (
            "if command -v bsdtar >/dev/null 2>&1; then "
            f"bsdtar -xf {shell_escape(zip_path)} -C {target_dir}; "
            "else "
            f"unzip -oq {shell_escape(zip_path)} -d {target_dir}; "
            "fi"
        )
        unzip_cmd_shell = f"bash -lc {shell_escape(unzip_cmd)}"
        if username == "oracle":
            unzip_as_oracle_cmd = f"{ensure_target_dir_cmd} && {unzip_cmd_shell}"
        else:
            # Ensure target dir is writable by oracle; prefer sudo when available.
            # Note: if the connected user is neither root nor sudo-capable, this will likely fail.
            unzip_as_oracle_cmd = (
                f"{ensure_target_dir_cmd} && "
                "if command -v sudo >/dev/null 2>&1; then "
                f"(sudo chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"sudo -u oracle {unzip_cmd_shell}; "
                "else "
                f"(chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"su - oracle -c {shell_escape(unzip_cmd_shell)}; "
                "fi"
            )

        unzip_result = await self.ssh_service.execute_command(
            host, username, password, unzip_as_oracle_cmd, timeout=1800, get_pty=True
        )
        if not unzip_result["success"]:
            if unzip_result.get("stdout"):
                logs.append(unzip_result["stdout"])
            if unzip_result.get("stderr"):
                logs.append(unzip_result["stderr"])
            rc = unzip_result.get("returncode")
            return {
                "success": False,
                "logs": logs,
                "error": unzip_result.get("stderr")
                or unzip_result.get("stdout")
                or (f"Failed to unzip installer kit (rc={rc})" if rc is not None else "Failed to unzip installer kit"),
            }
        logs.append("[OK] Installer kit extracted")
        return {"success": True, "logs": logs}

    async def set_permissions(self, host: str, username: str, password: str) -> dict:
        cmd = "chmod -R 775 /u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK"
        result = await self.ssh_service.execute_command(host, username, password, cmd, get_pty=True)
        if not result["success"]:
            return {"success": False, "logs": [], "error": result.get("stderr") or "Failed to set permissions"}
        return {"success": True, "logs": ["[OK] Permissions set on OFS_BD_PACK"]}

    async def cleanup_failed_fresh_installation(self, host: str, username: str, password: str) -> dict:
        logs: list[str] = []
        updated_repo_pathspecs: set[str] = set()

        # Stop OFSAA/installer Java first to release file locks and ports.
        # WebLogic (AdminServer, managed servers, Node Manager) is left running —
        # this used to be "pkill -9 -f java", which took the whole domain down.
        from services.recovery_service import stop_non_weblogic_java_script

        logs.append("[CLEANUP] Stopping OFSAA/installer Java processes (WebLogic is left running)...")
        kill_result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(stop_non_weblogic_java_script())}", timeout=120
        )
        for line in (kill_result.get("stdout") or "").splitlines():
            line = line.strip()
            if line.startswith(("STOP ", "KEEP ")):
                action = "Stopping" if line.startswith("STOP ") else "Keeping WebLogic"
                logs.append(f"[CLEANUP] {action} pid {line[5:]}")
            elif line.startswith("FORCE"):
                logs.append(f"[CLEANUP] Force-killed:{line[5:]}")
        logs.append("[CLEANUP] OFSAA/installer Java processes stopped")

        dirs = [
            # Only clean OFSAA runtime directories — keep installer kits intact
            "/u01/OFSAA/FICHOME",
            "/u01/OFSAA/FTPSHARE",
        ]
        dir_list = " ".join(shell_escape(d) for d in dirs)
        remove_cmd = (
            "if command -v sudo >/dev/null 2>&1; then "
            f"sudo rm -rf {dir_list}; "
            "else "
            f"rm -rf {dir_list}; "
            "fi"
        )
        remove_result = await self.ssh_service.execute_command(host, username, password, remove_cmd, timeout=1800, get_pty=True)
        if remove_result.get("success"):
            logs.append("[OK] Cleanup removed installation directories")
        else:
            if remove_result.get("stdout"):
                logs.append(remove_result["stdout"])
            if remove_result.get("stderr"):
                logs.append(remove_result["stderr"])
            logs.append("[WARN] Directory cleanup had errors")

        drop_inner = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            "cd /u01 || exit 1; "
            "if [ -f ./drop_ofsaa_objects.sh ]; then "
            "chmod +x ./drop_ofsaa_objects.sh 2>/dev/null || true; "
            "./drop_ofsaa_objects.sh; "
            "else "
            "echo 'DROP_SCRIPT_NOT_FOUND'; "
            "exit 0; "
            "fi"
        )
        if username == "oracle":
            drop_cmd = f"bash -lc {shell_escape(drop_inner)}"
        else:
            drop_cmd = (
                "if command -v sudo >/dev/null 2>&1; then "
                f"sudo -u oracle bash -lc {shell_escape(drop_inner)}; "
                "else "
                f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(drop_inner))}; "
                "fi"
            )

        drop_result = await self.ssh_service.execute_command(host, username, password, drop_cmd, timeout=1800, get_pty=True)
        out = (drop_result.get("stdout") or "").strip()
        err = (drop_result.get("stderr") or "").strip()
        if "DROP_SCRIPT_NOT_FOUND" in out:
            logs.append("[WARN] /u01/drop_ofsaa_objects.sh not found; schema drop skipped")
        elif drop_result.get("success"):
            logs.append("[OK] Schema cleanup script executed: /u01/drop_ofsaa_objects.sh")
        else:
            if out:
                logs.append(out)
            if err:
                logs.append(err)
            logs.append("[WARN] Schema cleanup script failed")

        return {"success": True, "logs": logs}

    async def verify_fresh_cleanup(self, host: str, username: str, password: str) -> dict:
        logs: list[str] = []
        dirs = [
            "/u01/OFSAA/FICHOME",
            "/u01/OFSAA/FTPSHARE",
        ]
        check_cmd = "; ".join(
            f"test -e {shell_escape(d)} && echo {shell_escape('EXISTS:' + d)}; true"
            for d in dirs
        )
        result = await self.ssh_service.execute_command(host, username, password, check_cmd)
        remaining_paths = []
        for line in (result.get("stdout") or "").splitlines():
            line = line.strip()
            if line.startswith("EXISTS:"):
                remaining_paths.append(line.split(":", 1)[1])

        if remaining_paths:
            logs.append("[WARN] Fresh cleanup verification found remaining paths: " + ", ".join(remaining_paths))
            return {"success": False, "logs": logs, "remaining_paths": remaining_paths}

        logs.append("[OK] Fresh cleanup verified: installation directories removed")
        return {"success": True, "logs": logs, "remaining_paths": []}

    async def apply_config_files_from_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        schema_jdbc_host: Optional[str] = None,
        schema_jdbc_port: Optional[int] = None,
        schema_jdbc_service: Optional[str] = None,
        schema_host: Optional[str] = None,
        schema_setup_env: Optional[str] = None,
        schema_apply_same_for_all: Optional[str] = None,
        schema_default_password: Optional[str] = None,
        schema_datafile_dir: Optional[str] = None,
        schema_tablespace_autoextend: Optional[str] = None,
        schema_external_directory_value: Optional[str] = None,
        schema_config_schema_name: Optional[str] = None,
        schema_atomic_schema_name: Optional[str] = None,
        pack_app_enable: Optional[dict[str, bool]] = None,
        prop_base_country: Optional[str] = None,
        prop_default_jurisdiction: Optional[str] = None,
        prop_smtp_host: Optional[str] = None,
        prop_partition_date_format: Optional[str] = None,
        prop_datadumpdt_minus_0: Optional[str] = None,
        prop_endthisweek_minus_00: Optional[str] = None,
        prop_startnextmnth_minus_00: Optional[str] = None,
        prop_analyst_data_source: Optional[str] = None,
        prop_miner_data_source: Optional[str] = None,
        prop_web_service_user: Optional[str] = None,
        prop_web_service_password: Optional[str] = None,
        prop_nls_length_semantics: Optional[str] = None,
        prop_configure_obiee: Optional[str] = None,
        prop_obiee_url: Optional[str] = None,
        prop_sw_rmiport: Optional[str] = None,
        prop_big_data_enable: Optional[str] = None,
        prop_sqoop_working_dir: Optional[str] = None,
        prop_ssh_auth_alias: Optional[str] = None,
        prop_ssh_host_name: Optional[str] = None,
        prop_ssh_port: Optional[str] = None,

        prop_cssource: Optional[str] = None,
        prop_csloadtype: Optional[str] = None,
        prop_crrsource: Optional[str] = None,
        prop_crrloadtype: Optional[str] = None,
        prop_fsdf_upload_model: Optional[str] = None,
        aai_webappservertype: Optional[str] = None,
        aai_dbserver_ip: Optional[str] = None,
        aai_oracle_service_name: Optional[str] = None,
        aai_abs_driver_path: Optional[str] = None,
        aai_olap_server_implementation: Optional[str] = None,
        aai_sftp_enable: Optional[str] = None,
        aai_file_transfer_port: Optional[str] = None,
        aai_javaport: Optional[str] = None,
        aai_nativeport: Optional[str] = None,
        aai_agentport: Optional[str] = None,
        aai_iccport: Optional[str] = None,
        aai_iccnativeport: Optional[str] = None,
        aai_olapport: Optional[str] = None,
        aai_msgport: Optional[str] = None,
        aai_routerport: Optional[str] = None,
        aai_amport: Optional[str] = None,
        aai_https_enable: Optional[str] = None,
        aai_web_server_ip: Optional[str] = None,
        aai_web_server_port: Optional[str] = None,
        aai_context_name: Optional[str] = None,
        aai_webapp_context_path: Optional[str] = None,
        aai_web_local_path: Optional[str] = None,
        aai_weblogic_domain_home: Optional[str] = None,
        aai_ftspshare_path: Optional[str] = None,
        aai_sftp_user_id: Optional[str] = None,
    ) -> dict:
        """
        Fetch required XML/properties from the git repo and place them into the extracted kit locations.
        """
        logs: list[str] = []
        updated_repo_pathspecs: set[str] = set()
        repo_dir = Config.REPO_DIR
        kit_dir = "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK"
        kit_root_dir = "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT"
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        fast_config_apply = str(Config.FAST_CONFIG_APPLY).strip().lower() in {"1", "true", "yes", "y"}
        ensure_kit_root_cmd = self._ensure_oracle_owned_dir_cmd(kit_root_dir)

        # Ensure repo is present. In fast mode we skip pull to reduce startup delay for osc.sh step.
        git_auth_setup = self._git_auth_setup_cmd()
        if fast_config_apply:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && "
                f"{git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then "
                "echo 'REPO_READY_FAST'; "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        else:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && "
                f"{git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then "
                f"cd {repo_dir} && "
                f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
                f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        repo_result = await self.ssh_service.execute_command(
            host, username, password, cmd_prepare_repo, timeout=1800, get_pty=True
        )
        if not repo_result["success"]:
            if repo_result.get("stdout"):
                logs.append(repo_result["stdout"])
            if repo_result.get("stderr"):
                logs.append(repo_result["stderr"])
            # Attempt a conservative fallback: fetch + hard reset to origin/<branch>
            try:
                fallback_cmd = (
                    f"cd {repo_dir} && git fetch origin && "
                    "BRANCH=$(git rev-parse --abbrev-ref HEAD) && "
                    "git reset --hard origin/$BRANCH"
                )
                fallback_result = await self.ssh_service.execute_command(host, username, password, fallback_cmd, timeout=120)
                if fallback_result.get("success"):
                    logs.append("[INFO] Repo fallback reset to origin/<branch> succeeded")
                else:
                    if fallback_result.get("stdout"):
                        logs.append(fallback_result.get("stdout"))
                    if fallback_result.get("stderr"):
                        logs.append(fallback_result.get("stderr"))
                    return {"success": False, "logs": logs, "error": repo_result.get("stderr") or "Failed to prepare repo"}
            except Exception:
                return {"success": False, "logs": logs, "error": repo_result.get("stderr") or "Failed to prepare repo"}
        logs.append("[OK] Repo prepared for config file fetch")
        if fast_config_apply:
            logs.append("[INFO] Fast config apply mode enabled: skipped git pull")

        mappings = [
            ("OFS_BD_SCHEMA_IN.xml", f"{kit_dir}/schema_creator/conf/OFS_BD_SCHEMA_IN.xml"),
            ("OFS_BD_PACK.xml", f"{kit_dir}/conf/OFS_BD_PACK.xml"),
            ("default.properties", f"{kit_dir}/OFS_AML/conf/default.properties"),
            ("OFSAAI_InstallConfig.xml", f"{kit_dir}/OFS_AAI/conf/OFSAAI_InstallConfig.xml"),
        ]

        # Sanity checks
        check_repo = await self.ssh_service.execute_command(host, username, password, f"test -d {repo_dir}")
        if not check_repo["success"]:
            return {"success": False, "logs": logs, "error": f"Repo dir not found: {repo_dir}"}
        check_kit = await self.ssh_service.execute_command(host, username, password, f"test -d {kit_dir}")
        if not check_kit["success"]:
            return {"success": False, "logs": logs, "error": f"Installer kit not found: {kit_dir}"}

        # Always run patchers so UI values are deterministically synchronized into repo files.
        patch_result = await self._patch_ofs_bd_schema_in_repo(
            host,
            username,
            password,
            repo_dir=repo_dir,
            schema_jdbc_host=schema_jdbc_host,
            schema_jdbc_port=schema_jdbc_port,
            schema_jdbc_service=schema_jdbc_service,
            schema_host=schema_host,
            schema_setup_env=schema_setup_env,
            schema_apply_same_for_all=schema_apply_same_for_all,
            schema_default_password=schema_default_password,
            schema_datafile_dir=schema_datafile_dir,
            schema_tablespace_autoextend=schema_tablespace_autoextend,
            schema_external_directory_value=schema_external_directory_value,
            schema_config_schema_name=schema_config_schema_name,
            schema_atomic_schema_name=schema_atomic_schema_name,
        )
        logs.extend(patch_result.get("logs", []))
        if not patch_result.get("success"):
            return {"success": False, "logs": logs, "error": patch_result.get("error") or "Failed to patch schema XML"}
        schema_changed = bool(patch_result.get("changed"))
        schema_src = patch_result.get("source_path")
        if schema_changed and isinstance(schema_src, str) and schema_src:
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, schema_src))

        pack_changed = False
        if pack_app_enable is not None:
            pack_patch = await self._patch_ofs_bd_pack_xml_repo(
                host,
                username,
                password,
                repo_dir=repo_dir,
                pack_app_enable=pack_app_enable,
            )
            logs.extend(pack_patch.get("logs", []))
            if not pack_patch.get("success"):
                return {"success": False, "logs": logs, "error": pack_patch.get("error") or "Failed to patch pack XML"}
            pack_changed = bool(pack_patch.get("changed"))
            pack_src = pack_patch.get("source_path")
            if pack_changed and isinstance(pack_src, str) and pack_src:
                updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, pack_src))

        silent_props = {
            "BASE_COUNTRY": prop_base_country,
            "DEFAULT_JURISDICTION": prop_default_jurisdiction,
            "SMTP_HOST": prop_smtp_host,
            "PARTITION_DATE_FORMAT": prop_partition_date_format,
            "DATADUMPDT_MINUS_0": prop_datadumpdt_minus_0,
            "ENDTHISWEEK_MINUS_00": prop_endthisweek_minus_00,
            "STARTNEXTMNTH_MINUS_00": prop_startnextmnth_minus_00,
            "ANALYST_DATA_SOURCE": prop_analyst_data_source,
            "MINER_DATA_SOURCE": prop_miner_data_source,
            "WEB_SERVICE_USER": prop_web_service_user,
            "WEB_SERVICE_PASSWORD": prop_web_service_password,
            "NLS_LENGTH_SEMANTICS": prop_nls_length_semantics,
            "CONFIGURE_OBIEE": prop_configure_obiee,
            "OBIEE_URL": prop_obiee_url,
            "SW_RMIPORT": prop_sw_rmiport,
            "BIG_DATA_ENABLE": prop_big_data_enable,
            "SQOOP_WORKING_DIR": prop_sqoop_working_dir,
            "SSH_AUTH_ALIAS": prop_ssh_auth_alias,
            "SSH_HOST_NAME": prop_ssh_host_name,
            "SSH_PORT": prop_ssh_port,

            "CSSOURCE": prop_cssource,
            "CSLOADTYPE": prop_csloadtype,
            "CRRSOURCE": prop_crrsource,
            "CRRLOADTYPE": prop_crrloadtype,
            "FSDF_UPLOAD_MODEL": prop_fsdf_upload_model,
        }
        props_patch = await self._patch_default_properties_repo(
            host, username, password, repo_dir=repo_dir, updates=silent_props
        )
        logs.extend(props_patch.get("logs", []))
        if not props_patch.get("success"):
            return {"success": False, "logs": logs, "error": props_patch.get("error") or "Failed to patch default.properties"}
        props_changed = bool(props_patch.get("changed"))
        props_src = props_patch.get("source_path")
        if props_changed and isinstance(props_src, str) and props_src:
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, props_src))

        aai_updates = {
            "WEBAPPSERVERTYPE": aai_webappservertype,
            "DBSERVER_IP": aai_dbserver_ip,
            "ORACLE_SID/SERVICE_NAME": aai_oracle_service_name,
            "ABS_DRIVER_PATH": aai_abs_driver_path,
            "OLAP_SERVER_IMPLEMENTATION": aai_olap_server_implementation,
            "SFTP_ENABLE": aai_sftp_enable,
            "FILE_TRANSFER_PORT": aai_file_transfer_port,
            "JAVAPORT": aai_javaport,
            "NATIVEPORT": aai_nativeport,
            "AGENTPORT": aai_agentport,
            "ICCPORT": aai_iccport,
            "ICCNATIVEPORT": aai_iccnativeport,
            "OLAPPORT": aai_olapport,
            "MSGPORT": aai_msgport,
            "ROUTERPORT": aai_routerport,
            "AMPORT": aai_amport,
            "HTTPS_ENABLE": aai_https_enable,
            "WEB_SERVER_IP": aai_web_server_ip,
            "WEB_SERVER_PORT": aai_web_server_port,
            "CONTEXT_NAME": aai_context_name,
            "WEBAPP_CONTEXT_PATH": aai_webapp_context_path,
            "WEB_LOCAL_PATH": aai_web_local_path,
            "WEBLOGIC_DOMAIN_HOME": aai_weblogic_domain_home,
            "OFSAAI_FTPSHARE_PATH": aai_ftspshare_path,
            "OFSAAI_SFTP_USER_ID": aai_sftp_user_id,
        }
        aai_patch = await self._patch_ofsaai_install_config_repo(
            host, username, password, repo_dir=repo_dir, updates=aai_updates
        )
        logs.extend(aai_patch.get("logs", []))
        if not aai_patch.get("success"):
            return {"success": False, "logs": logs, "error": aai_patch.get("error") or "Failed to patch OFSAAI_InstallConfig.xml"}
        aai_changed = bool(aai_patch.get("changed"))
        aai_src = aai_patch.get("source_path")
        if aai_changed and isinstance(aai_src, str) and aai_src:
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, aai_src))
        logs.append(
            "[INFO] UI sync summary: "
            f"OFS_BD_SCHEMA_IN.xml={'UPDATED' if schema_changed else 'UNCHANGED'}, "
            f"OFS_BD_PACK.xml={'UPDATED' if pack_changed else 'UNCHANGED'}, "
            f"default.properties={'UPDATED' if props_changed else 'UNCHANGED'}, "
            f"OFSAAI_InstallConfig.xml={'UPDATED' if aai_changed else 'UNCHANGED'}"
        )
        if updated_repo_pathspecs:
            logs.append(
                f"[INFO] Git update summary: {len(updated_repo_pathspecs)} BD repo file(s) changed: "
                + ", ".join(sorted(updated_repo_pathspecs))
            )
        else:
            logs.append("[INFO] Git update summary: 0 BD repo file(s) changed")

        for filename, dest_path in mappings:
            src_path = await self._resolve_repo_bd_pack_file_path(
                host, username, password, repo_dir=repo_dir, filename=filename
            )
            if not src_path:
                return {"success": False, "logs": logs, "error": f"File not found in repo: {filename}"}
            logs.append(f"[INFO] Using {filename} from repo: {src_path}")

            copy_cmd = (
                f"mkdir -p $(dirname {dest_path}) && "
                f"cp -f {src_path} {dest_path} && "
                f"chown oracle:oinstall {dest_path} && "
                f"chmod 664 {dest_path}"
            )
            copy_result = await self.ssh_service.execute_command(host, username, password, copy_cmd, get_pty=True)
            if not copy_result["success"]:
                return {
                    "success": False,
                    "logs": logs,
                    "error": copy_result.get("stderr") or f"Failed to copy {filename} to kit",
                }
            logs.append(f"[OK] Updated kit file: {dest_path}")

        if updated_repo_pathspecs:
            push_result = await self._commit_and_push_repo_changes(
                host,
                username,
                password,
                repo_dir=repo_dir,
                commit_message="Update OFSAA installer configs from UI inputs",
                pathspecs=sorted(updated_repo_pathspecs),
            )
            logs.extend(push_result.get("logs", []))
        else:
            logs.append("[INFO] Config push skipped: no repo config files changed")

        return {"success": True, "logs": logs}

    async def _read_remote_file(self, host: str, username: str, password: str, path: str) -> dict:
        result = await self.ssh_service.execute_command(host, username, password, f"cat {path}")
        if not result.get("success"):
            return {"success": False, "error": result.get("stderr") or f"Failed to read {path}"}
        return {"success": True, "content": result.get("stdout", "")}

    async def _write_remote_file(self, host: str, username: str, password: str, path: str, content: str) -> dict:
        cmd = f"cat <<'EOF' > {path}\n{content}\nEOF"
        result = await self.ssh_service.execute_command(host, username, password, cmd, get_pty=True)
        if not result.get("success"):
            return {"success": False, "error": result.get("stderr") or f"Failed to write {path}"}
        return {"success": True}

    async def _resolve_repo_bd_pack_file_path(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        filename: str,
    ) -> Optional[str]:
        preferred_path = f"{repo_dir}/BD_PACK/{filename}"
        preferred_check = await self.ssh_service.execute_command(
            host, username, password, f"test -f {shell_escape(preferred_path)} && echo FOUND"
        )
        if preferred_check.get("success") and "FOUND" in (preferred_check.get("stdout") or ""):
            return preferred_path

        fallback_cmd = (
            f"src=$(find {repo_dir} -type f -name '{filename}' ! -name '*_BEFORE*' -print | head -n 1); "
            "if [ -z \"$src\" ]; then echo 'NOT_FOUND'; exit 0; fi; "
            "echo $src"
        )
        fallback_result = await self.ssh_service.execute_command(host, username, password, fallback_cmd)
        src_lines = (fallback_result.get("stdout") or "").splitlines()
        if not src_lines:
            return None
        first = src_lines[0].strip()
        if not first or first == "NOT_FOUND":
            return None
        return first

    async def _commit_and_push_repo_changes(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        commit_message: str,
        pathspecs: Optional[list[str]] = None,
    ) -> dict:
        logs: list[str] = []
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        git_auth_setup = self._git_auth_setup_cmd()
        pathspec_items = pathspecs or ["BD_PACK"]
        pathspec_str = " ".join(shell_escape(item) for item in pathspec_items)
        cmd = (
            f"cd {repo_dir} >/dev/null 2>&1 || exit 1; "
            f"(git config --global --add safe.directory {repo_dir} >/dev/null 2>&1 || true); "
            f"if ! git {safe_dir_cfg} rev-parse --is-inside-work-tree >/dev/null 2>&1; then "
            "echo 'NOT_A_GIT_REPO'; exit 0; "
            "fi; "
            f"if ! git {safe_dir_cfg} remote get-url origin >/dev/null 2>&1; then echo 'NO_ORIGIN_REMOTE'; exit 0; fi; "
            f"{git_auth_setup}"
            "export GIT_TERMINAL_PROMPT=0; "
            f"git {safe_dir_cfg} add -A -- {pathspec_str} >/dev/null 2>&1; "
            f"if git {safe_dir_cfg} diff --cached --quiet -- {pathspec_str}; then echo 'NO_CHANGES'; exit 0; fi; "
            f"git {safe_dir_cfg} -c user.name='ofsaa-ui' -c user.email='ofsaa-ui@local' "
            f"commit -m {shell_escape(commit_message)} >/dev/null 2>&1 || true; "
            f"git -c http.sslVerify=false {safe_dir_cfg} push"
        )

        result = await self.ssh_service.execute_command(host, username, password, cmd, timeout=1800, get_pty=True)
        out = (result.get('stdout') or '').strip()
        err = (result.get('stderr') or '').strip()

        if "NOT_A_GIT_REPO" in out:
            logs.append("[INFO] Repo push skipped: not a git repo")
            return {"success": True, "logs": logs}
        if "NO_CHANGES" in out:
            logs.append("[INFO] Repo push skipped: no config changes")
            return {"success": True, "logs": logs}
        if "NO_ORIGIN_REMOTE" in out:
            logs.append("[INFO] Repo push skipped: origin remote not set")
            return {"success": True, "logs": logs}

        if not result.get("success"):
            if out:
                logs.append(out)
            if err:
                logs.append(err)
            logs.append("[WARN] Repo push failed; changes applied locally on the target host only")
            return {"success": True, "logs": logs}

        logs.append("[OK] Repo updated: pushed XML/properties changes to origin")
        return {"success": True, "logs": logs}

    def _repo_rel_path(self, repo_dir: str, src_path: str) -> str:
        base = repo_dir.rstrip("/")
        prefix = f"{base}/"
        if src_path.startswith(prefix):
            return src_path[len(prefix):]
        return src_path

    def _git_auth_setup_cmd(self) -> str:
        git_username = Config.GIT_USERNAME
        git_password = Config.GIT_PASSWORD
        if not git_username or not git_password:
            return ""

        safe_user = shell_escape(git_username)
        safe_pass = shell_escape(git_password)
        return (
            f"export OFSAA_GIT_USERNAME={safe_user}; "
            f"export OFSAA_GIT_PASSWORD={safe_pass}; "
            "askpass=$(mktemp) || exit 1; "
            "trap 'rm -f \"$askpass\"' EXIT; "
            "cat >\"$askpass\" <<'EOF'\n"
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "*Username*|*username*) printf '%s\\n' \"$OFSAA_GIT_USERNAME\";;\n"
            "*Password*|*password*) printf '%s\\n' \"$OFSAA_GIT_PASSWORD\";;\n"
            "*) printf '\\n';;\n"
            "esac\n"
            "EOF\n"
            "chmod 700 \"$askpass\"; "
            "export GIT_ASKPASS=\"$askpass\"; "
            "export GIT_TERMINAL_PROMPT=0; "
        )

        return updated

    async def _ensure_repo_updated(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Best-effort git pull/clone of the OFSAA repo so the PATCH/ folder is current.

        The server may have an old clone that predates a newly published patch,
        so the upgrade must refresh it from GitLab before searching for the zip.
        Failure is non-fatal: the caller still searches whatever is on disk.
        """
        logs: list[str] = []
        repo_dir = Config.REPO_DIR
        if not repo_dir:
            logs.append("[WARN] OFSAA_REPO_DIR not configured; skipping repo update")
            return {"success": False, "logs": logs, "error": "OFSAA_REPO_DIR not configured"}

        safe_dir = shell_escape(repo_dir)
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        git_auth_setup = self._git_auth_setup_cmd()
        repo_url = (Config.REPO_URL or "").strip()

        pull_or_clone = (
            f"{git_auth_setup}"
            f"if [ -d {safe_dir}/.git ]; then "
            f"cd {safe_dir} && "
            f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
            f"(git config --global --add safe.directory {safe_dir} && "
            f"git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
        )
        if repo_url:
            pull_or_clone += (
                f"elif [ -d {safe_dir} ]; then cd {safe_dir} && "
                f"git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} rev-parse --is-inside-work-tree "
                ">/dev/null 2>&1 && echo 'REPO_DIR_NOT_GIT' || echo 'REPO_DIR_EXISTS_NO_GIT'; "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags "
                f"{shell_escape(repo_url)} {safe_dir}; fi"
            )
        else:
            pull_or_clone += "else echo 'REPO_URL_NOT_CONFIGURED'; exit 1; fi"

        result = await self.ssh_service.execute_command(
            host, username, password, pull_or_clone, timeout=1800, get_pty=True
        )
        stdout = (result.get("stdout") or "").strip()
        stderr = (result.get("stderr") or "").strip()
        if stdout:
            for line in stdout.splitlines():
                if line.strip():
                    logs.append(f"[REPO] {line.strip()}")
        if stderr:
            for line in stderr.splitlines():
                if line.strip() and "warning:" not in line.lower():
                    logs.append(f"[REPO] {line.strip()}")

        if not result.get("success"):
            logs.append("[WARN] Git repo update failed; will search existing files")
            return {"success": False, "logs": logs, "error": stderr or "git pull/clone failed"}

        logs.append(f"[OK] Git repo updated: {repo_dir}")
        return {"success": True, "logs": logs}

    def _patch_ofs_bd_schema_in_content(
        self,
        content: str,
        *,
        schema_jdbc_host: Optional[str],
        schema_jdbc_port: Optional[int],
        schema_jdbc_service: Optional[str],
        schema_host: Optional[str],
        schema_setup_env: Optional[str],
        schema_apply_same_for_all: Optional[str],
        schema_default_password: Optional[str],
        schema_datafile_dir: Optional[str],
        schema_tablespace_autoextend: Optional[str],
        schema_external_directory_value: Optional[str],
        schema_config_schema_name: Optional[str],
        schema_atomic_schema_name: Optional[str],
    ) -> str:
        updated = content

        if schema_jdbc_host is not None and schema_jdbc_port is not None and schema_jdbc_service is not None:
            jdbc_url = f"jdbc:oracle:thin:@//{schema_jdbc_host}:{schema_jdbc_port}/{schema_jdbc_service}"
            updated = re.sub(
                r"<JDBC_URL>.*?</JDBC_URL>",
                f"<JDBC_URL>{jdbc_url}</JDBC_URL>",
                updated,
                flags=re.DOTALL,
            )

        if schema_host is not None and str(schema_host).strip():
            updated = re.sub(r"<HOST>.*?</HOST>", f"<HOST>{schema_host}</HOST>", updated, flags=re.DOTALL)

        if schema_setup_env is not None:
            updated = re.sub(
                r'(<SETUPINFO\b[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{schema_setup_env}\g<2>",
                updated,
            )

        if schema_apply_same_for_all is not None:
            updated = re.sub(
                r'(<PASSWORD\b[^>]*\bAPPLYSAMEFORALL=")[^"]*(")',
                rf"\g<1>{schema_apply_same_for_all}\g<2>",
                updated,
            )

        if schema_default_password is not None:
            updated = re.sub(
                r'(<PASSWORD\b[^>]*\bDEFAULT=")[^"]*(")',
                rf"\g<1>{schema_default_password}\g<2>",
                updated,
            )

        if schema_tablespace_autoextend is not None:
            updated = re.sub(
                r'(\bAUTOEXTEND=")[^"]*(")',
                rf"\g<1>{schema_tablespace_autoextend}\g<2>",
                updated,
            )

        updated = self._patch_datafile_paths(updated, schema_datafile_dir)

        if schema_external_directory_value is not None:
            updated = re.sub(
                r'(<DIRECTORY\b[^>]*\bID="OFS_BD_PACK_EXTERNAL_DIRECTORY_1"[^>]*\bVALUE=")[^"]*(")',
                rf"\g<1>{schema_external_directory_value}\g<2>",
                updated,
            )

        if schema_config_schema_name is not None:
            updated = re.sub(
                r'(<SCHEMA\b[^>]*\bTYPE="CONFIG"[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{schema_config_schema_name}\g<2>",
                updated,
            )

        if schema_atomic_schema_name is not None:
            updated = re.sub(
                r'(<SCHEMA\b[^>]*\bTYPE="ATOMIC"[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{schema_atomic_schema_name}\g<2>",
                updated,
            )

        return updated

    async def _patch_ofs_bd_schema_in_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        schema_jdbc_host: Optional[str],
        schema_jdbc_port: Optional[int],
        schema_jdbc_service: Optional[str],
        schema_host: Optional[str],
        schema_setup_env: Optional[str],
        schema_apply_same_for_all: Optional[str],
        schema_default_password: Optional[str],
        schema_datafile_dir: Optional[str],
        schema_tablespace_autoextend: Optional[str],
        schema_external_directory_value: Optional[str],
        schema_config_schema_name: Optional[str],
        schema_atomic_schema_name: Optional[str],
    ) -> dict:
        logs: list[str] = []

        src_path = await self._resolve_repo_bd_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFS_BD_SCHEMA_IN.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "OFS_BD_SCHEMA_IN.xml not found in repo"}
        logs.append(f"[INFO] Patching repo XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched = self._patch_ofs_bd_schema_in_content(
            original,
            schema_jdbc_host=schema_jdbc_host,
            schema_jdbc_port=schema_jdbc_port,
            schema_jdbc_service=schema_jdbc_service,
            schema_host=schema_host,
            schema_setup_env=schema_setup_env,
            schema_apply_same_for_all=schema_apply_same_for_all,
            schema_default_password=schema_default_password,
            schema_datafile_dir=schema_datafile_dir,
            schema_tablespace_autoextend=schema_tablespace_autoextend,
            schema_external_directory_value=schema_external_directory_value,
            schema_config_schema_name=schema_config_schema_name,
            schema_atomic_schema_name=schema_atomic_schema_name,
        )

        if patched == original:
            logs.append("[INFO] No changes needed for OFS_BD_SCHEMA_IN.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_cmd = f"cp -f {src_path} {src_path}.backup.{ts}"
        await self.ssh_service.execute_command(host, username, password, backup_cmd, get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated OFS_BD_SCHEMA_IN.xml in repo (local clone)")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    def _patch_ofs_bd_pack_xml_content(self, content: str, *, pack_app_enable: dict[str, bool]) -> str:
        updated = content

        def _set_enable_for_app(app_id: str, enable: bool, text: str) -> str:
            value = "YES" if enable else ""

            # Preferred: update ENABLE="..." in place
            pat = re.compile(
                r'(<APP_ID\b[^>]*\bENABLE=")([^"]*)("[^>]*>\s*' + re.escape(app_id) + r'\s*</APP_ID>)',
                flags=re.IGNORECASE,
            )
            if pat.search(text):
                return pat.sub(rf"\1{value}\3", text)

            # Fallback: inject ENABLE attr if missing
            pat2 = re.compile(
                r'(<APP_ID\b)([^>]*>\s*' + re.escape(app_id) + r'\s*</APP_ID>)',
                flags=re.IGNORECASE,
            )
            return pat2.sub(rf'\1 ENABLE="{value}"\2', text)

        for app_id, enabled in pack_app_enable.items():
            updated = _set_enable_for_app(app_id, bool(enabled), updated)

        return updated

    async def _patch_ofs_bd_pack_xml_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        pack_app_enable: dict[str, bool],
    ) -> dict:
        logs: list[str] = []
        src_path = await self._resolve_repo_bd_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFS_BD_PACK.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "OFS_BD_PACK.xml not found in repo"}
        logs.append(f"[INFO] Patching repo XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched = self._patch_ofs_bd_pack_xml_content(original, pack_app_enable=pack_app_enable)

        if patched == original:
            logs.append("[INFO] No changes needed for OFS_BD_PACK.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        await self.ssh_service.execute_command(host, username, password, f"cp -f {src_path} {src_path}.backup.{ts}", get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated OFS_BD_PACK.xml in repo (local clone)")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    def _patch_default_properties_content(self, content: str, *, updates: dict[str, Optional[str]]) -> str:
        """
        Preserve exact template order/layout and rewrite only dynamically editable
        property lines (those containing both '=' and '--').
        Also supports reruns after comments were removed in a prior run by
        updating user-input-section keys if UI provided a non-None value.
        """
        lines = content.splitlines(keepends=True)
        out_lines: list[str] = []
        in_user_input_section = False

        for raw_line in lines:
            line_no_eol = raw_line.rstrip("\r\n")
            eol = raw_line[len(line_no_eol):]

            if "##Start: User input required for silent installer" in line_no_eol:
                in_user_input_section = True
                out_lines.append(raw_line)
                continue
            if "## End: User input required for silent installer" in line_no_eol:
                in_user_input_section = False
                out_lines.append(raw_line)
                continue

            # Keep headers and blank lines exactly as-is.
            if not line_no_eol or line_no_eol.startswith("##"):
                out_lines.append(raw_line)
                continue

            # Editable lines are dynamic: must contain '=' and '--'.
            if "=" in line_no_eol and "--" in line_no_eol:
                key_part, rhs = line_no_eol.split("=", 1)
                key = key_part.strip()
                value_before_comment = rhs.split("--", 1)[0].strip()
                user_value = updates.get(key)
                effective_value = value_before_comment if user_value is None else str(user_value)
                out_lines.append(f"{key}={effective_value}{eol}")
                continue

            # Rerun support: once inline comments are stripped, keep updating
            # user-input-section keys from UI without touching auto-populated section.
            if in_user_input_section and "=" in line_no_eol:
                key_part, rhs = line_no_eol.split("=", 1)
                key = key_part.strip()
                user_value = updates.get(key)
                if user_value is not None:
                    out_lines.append(f"{key}={str(user_value)}{eol}")
                    continue

            # All non-editable/system lines are copied byte-for-byte.
            out_lines.append(raw_line)

        return "".join(out_lines)

    async def _patch_default_properties_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        updates: dict[str, Optional[str]],
    ) -> dict:
        logs: list[str] = []
        src_path = await self._resolve_repo_bd_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="default.properties"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "default.properties not found in repo"}
        logs.append(f"[INFO] Patching repo properties: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched = self._patch_default_properties_content(original, updates=updates)

        if patched == original:
            logs.append("[INFO] No changes needed for default.properties")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        await self.ssh_service.execute_command(host, username, password, f"cp -f {src_path} {src_path}.backup.{ts}", get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated default.properties in repo (local clone)")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    def _patch_ofsaai_install_config_content(self, content: str, *, updates: dict[str, Optional[str]]) -> tuple[str, list[str]]:
        updated = content
        warnings: list[str] = []

        for name, value in updates.items():
            if value is None:
                continue
            pat = re.compile(
                rf'(<InteractionVariable\b[^>]*\bname\s*=\s*["\']{re.escape(name)}["\'][^>]*>)(.*?)(</InteractionVariable>)',
                flags=re.DOTALL | re.IGNORECASE,
            )
            if not pat.search(updated):
                warnings.append(f"[WARN] InteractionVariable not found: {name}")
                continue
            updated = pat.sub(rf"\g<1>{value}\g<3>", updated)

        return updated, warnings

    async def _patch_ofsaai_install_config_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        updates: dict[str, Optional[str]],
    ) -> dict:
        logs: list[str] = []
        src_path = await self._resolve_repo_bd_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFSAAI_InstallConfig.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "OFSAAI_InstallConfig.xml not found in repo"}
        logs.append(f"[INFO] Patching repo XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched, warnings = self._patch_ofsaai_install_config_content(original, updates=updates)
        logs.extend(warnings)

        if patched == original:
            logs.append("[INFO] No changes needed for OFSAAI_InstallConfig.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        await self.ssh_service.execute_command(host, username, password, f"cp -f {src_path} {src_path}.backup.{ts}", get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated OFSAAI_InstallConfig.xml in repo (local clone)")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    async def run_osc_schema_creator(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        osc_candidates = [
            "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK/schema_creator/bin/osc.sh",
        ]
        osc_path = None
        for candidate in osc_candidates:
            check = await self.ssh_service.execute_command(host, username, password, f"test -x {candidate}")
            if check["success"]:
                osc_path = candidate
                break
        if osc_path is None:
            return {"success": False, "logs": [], "error": "osc.sh not found or not executable in expected locations"}

        schema_creator_dir = os.path.dirname(os.path.dirname(osc_path))
        pack_root_dir = os.path.dirname(schema_creator_dir)

        # Align Linux version compatibility for osc path too (not only envCheck path).
        # Some kits keep VerInfo.txt in different subfolders under OFS_BD_PACK.
        verinfo_preflight_cmd = (
            f"pack_root={shell_escape(pack_root_dir)}; "
            "patched=0; "
            "found=0; "
            "while IFS= read -r vf; do "
            "  found=1; "
            "  if grep -Eq '^[[:space:]]*Linux_VERSION' \"$vf\"; then "
            "    sed -i -E 's/^[[:space:]]*Linux_VERSION.*$/Linux_VERSION=7,8,9/' \"$vf\"; "
            "  else "
            "    echo 'Linux_VERSION=7,8,9' >> \"$vf\"; "
            "  fi; "
            "  patched=$((patched+1)); "
            "  echo \"[INFO] VerInfo patched: $vf\"; "
            "done < <(find \"$pack_root\" -type f -name 'VerInfo.txt' 2>/dev/null); "
            "if [ \"$found\" -eq 0 ]; then "
            "  echo '[WARN] VerInfo.txt not found under OFS_BD_PACK'; "
            "else "
            "  echo \"[INFO] VerInfo files patched count: $patched\"; "
            "fi"
        )

        # User requirement: run from schema_creator/bin and use lowercase -s
        # Some kits also accept -S; if -s fails, we retry with -S.
        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"{verinfo_preflight_cmd}; "
            f"cd $(dirname {osc_path}) && "
            "(./osc.sh -s || ./osc.sh -S)"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = (
                "if command -v sudo >/dev/null 2>&1; then "
                f"sudo -u oracle bash -lc {shell_escape(inner_cmd)}; "
                "else "
                f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}; "
                "fi"
            )

        captured_lines: list[str] = []
        pending = ""

        async def output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return

            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending = parts[-1]

            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=3600,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        fatal_runtime_patterns = [
            re.compile(r"Exception in thread \"main\"", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
            re.compile(r"\bSP2-0306\b", re.IGNORECASE),
            re.compile(r"\bSP2-0157\b", re.IGNORECASE),
            re.compile(r"\bORA-01017\b", re.IGNORECASE),
            re.compile(r"\bFAIL\b", re.IGNORECASE),
            re.compile(r"ERROR while applying", re.IGNORECASE),
        ]
        runtime_fatal_lines = [
            line for line in captured_lines if any(p.search(line) for p in fatal_runtime_patterns)
        ]
        if runtime_fatal_lines:
            logs = ["[ERROR] osc.sh runtime output contains fatal errors:"] + [
                f"[OSCOUT] {line}" for line in runtime_fatal_lines[:20]
            ]
            return {"success": False, "logs": logs, "error": "osc.sh runtime output contains fatal errors"}

        logs_dir = f"{schema_creator_dir}/logs"

        latest_log_cmd = (
            f"log_file=$(ls -1t {logs_dir}/* 2>/dev/null | head -n 1); "
            "if [ -z \"$log_file\" ]; then echo 'LOG_NOT_FOUND'; exit 0; fi; "
            "echo $log_file"
        )
        latest_log_result = await self.ssh_service.execute_command(host, username, password, latest_log_cmd)
        latest_log = (latest_log_result.get("stdout") or "").splitlines()[0].strip() if latest_log_result.get("stdout") else ""

        if not latest_log or latest_log == "LOG_NOT_FOUND":
            return {
                "success": False,
                "logs": ["[ERROR] osc.sh completed but schema_creator log file was not found"],
                "error": "schema_creator log file not found",
            }

        grep_cmd = f"grep -Ein 'ERROR|FAIL' {shell_escape(latest_log)} || true"
        grep_result = await self.ssh_service.execute_command(host, username, password, grep_cmd)
        matches = [line.strip() for line in (grep_result.get('stdout') or '').splitlines() if line.strip()]

        schema_exists_pattern = re.compile(r"(already\s+exist|already\s+exists|ora-00955|name is already used)", re.IGNORECASE)
        schema_exists_lines = [line for line in matches if schema_exists_pattern.search(line)]
        fatal_lines = [line for line in matches if line not in schema_exists_lines]

        if schema_exists_lines:
            logs = [f"[INFO] Checked log: {latest_log}"]
            logs.append("[WARN] Schema already exists. Skipping schema creation and moving to next step.")
            logs.extend([f"[OSCLOG] {line}" for line in schema_exists_lines])
            if fatal_lines:
                logs.extend([f"[OSCLOG] {line}" for line in fatal_lines])
                return {"success": False, "logs": logs, "error": "osc.sh log contains non-skippable ERROR/FAIL"}
            return {"success": True, "logs": logs}

        if fatal_lines:
            logs = [f"[ERROR] osc.sh log contains ERROR/FAIL in {latest_log}:"] + [f"[OSCLOG] {line}" for line in fatal_lines]
            return {"success": False, "logs": logs, "error": "osc.sh log contains ERROR/FAIL"}

        if not result.get("success"):
            return {"success": False, "logs": [f"[INFO] Checked log: {latest_log}"], "error": "osc.sh failed"}

        return {"success": True, "logs": [f"[INFO] Checked log: {latest_log}", "[OK] No Error , after osc.sh"]}

    async def run_setup_silent(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
        pack_app_enable: Optional[dict[str, bool]] = None,
        installation_mode: Optional[str] = None,

        install_sanc: Optional[bool] = None,
    ) -> dict:
        setup_candidates = [
            "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK/bin/setup.sh",
        ]

        setup_path = None
        for candidate in setup_candidates:
            check = await self.ssh_service.execute_command(host, username, password, f"test -x {candidate}")
            if check["success"]:
                setup_path = candidate
                break
        if setup_path is None:
            return {"success": False, "logs": [], "error": "setup.sh not found or not executable in expected locations"}

        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"cd $(dirname {setup_path}) && "
            "./setup.sh SILENT"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = (
                "if command -v sudo >/dev/null 2>&1; then "
                f"sudo -u oracle bash -lc {shell_escape(inner_cmd)}; "
                "else "
                f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}; "
                "fi"
            )

        # Capture output lines for failure-pattern detection
        captured_lines: list[str] = []
        pending_buf = ""

        async def _setup_output_collector(text: str) -> None:
            nonlocal pending_buf
            if not text:
                return
            pending_buf += text.replace("\r", "\n")
            parts = pending_buf.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending_buf = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=_setup_output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=36000,
        )
        tail = pending_buf.strip()
        if tail:
            captured_lines.append(tail)

        summary = await self._collect_installation_summary_after_setup(
            host,
            username,
            password,
            pack_app_enable=pack_app_enable,
            installation_mode=installation_mode,

            install_sanc=install_sanc,
        )
        summary_logs = summary.get("logs", [])

        # Detect application-level failures (setup.sh may exit 0 even on failure)
        setup_fatal_patterns = [
            re.compile(r"Installation terminated", re.IGNORECASE),
            re.compile(r"Pre-?Check failed", re.IGNORECASE),
            re.compile(r"APP Pre-?Check failed", re.IGNORECASE),
            re.compile(r"Installation\s+failed", re.IGNORECASE),
            re.compile(r"INSTALLATION.*FAIL", re.IGNORECASE),
            re.compile(r"Exception in thread", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
        ]
        fatal_output_lines = [
            line for line in captured_lines if any(p.search(line) for p in setup_fatal_patterns)
        ]

        if not result.get("success") or fatal_output_lines:
            error_detail = "setup.sh SILENT failed"
            if fatal_output_lines:
                error_detail = f"setup.sh SILENT application failure detected: {fatal_output_lines[0][:120]}"
            error_logs = []
            if fatal_output_lines:
                error_logs = ["[ERROR] setup.sh output contains fatal errors:"] + [
                    f"[SETUP] {line}" for line in fatal_output_lines[:10]
                ]
            return {"success": False, "logs": error_logs + summary_logs, "error": error_detail}

        logs = [f"[OK] setup.sh SILENT completed from {setup_path}"] + summary_logs
        return {"success": True, "logs": logs}

    async def _collect_installation_summary_after_setup(
        self,
        host: str,
        username: str,
        password: str,
        **_kwargs,
    ) -> dict:
        pack_log_path = "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK/logs/Pack_Install.log"
        cmd = (
            f'log={shell_escape(pack_log_path)}; '
            'if [ -f "$log" ]; then '
            'tail -80 "$log"; '
            'else '
            'echo "FILE_NOT_FOUND"; '
            'fi'
        )
        result = await self.ssh_service.execute_command(host, username, password, cmd)
        out = (result.get("stdout") or "").strip()
        if not out or out == "FILE_NOT_FOUND":
            return {
                "success": True,
                "logs": [f"[WARN] Pack_Install.log not found at: {pack_log_path}"],
                "has_missing": True,
            }
        logs = ["", f"--- Pack_Install.log ({pack_log_path}) ---"] + out.splitlines()
        return {"success": True, "logs": logs, "has_missing": False}

    async def run_environment_check(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        bin_dir = "/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK/OFS_AAI/bin"
        envcheck_path = f"{bin_dir}/envCheck.sh"
        verinfo_path = f"{bin_dir}/VerInfo.txt"

        check_cmd = f"test -x {envcheck_path}"
        check = await self.ssh_service.execute_command(host, username, password, check_cmd)
        if not check["success"]:
            return {"success": False, "logs": [], "error": "envCheck.sh not found or not executable"}

        # envCheck expects VerInfo.txt in the *current folder* (observed error: "VerInfo.txt file not present in current folder.")
        # Also, some kits ship with Linux_VERSION limited to 7,8; patch it to 7,8,9 to support OEL/RHEL 9 environments.
        # Note: envCheck commonly parses VerInfo with `cut -d'=' -f2`, so this must be a single '=' (not '==').
        preflight_cmd = (
            f"cd {bin_dir} || exit 1; "
            f"if [ -f {verinfo_path} ]; then "
            "echo '[INFO] VerInfo Linux_VERSION (before):'; "
            f"grep -n 'Linux_VERSION' {verinfo_path} || true; "
            f"if grep -Eq '^[[:space:]]*Linux_VERSION' {verinfo_path}; then "
            f"sed -i -E 's/^[[:space:]]*Linux_VERSION.*$/Linux_VERSION=7,8,9/' {verinfo_path}; "
            "else "
            f"echo 'Linux_VERSION=7,8,9' >> {verinfo_path}; "
            "fi; "
            "echo '[INFO] VerInfo Linux_VERSION (after):'; "
            f"grep -n 'Linux_VERSION' {verinfo_path} || true; "
            "else echo '[WARN] VerInfo.txt not found at expected path'; fi"
        )

        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"{preflight_cmd}; "
            f"cd {bin_dir} && ./envCheck.sh -s"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = (
                "if command -v sudo >/dev/null 2>&1; then "
                f"sudo -u oracle bash -lc {shell_escape(inner_cmd)}; "
                "else "
                f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}; "
                "fi"
            )

        captured_lines: list[str] = []
        pending = ""

        async def output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return

            # Keep a line-buffer copy so we can inspect envCheck output content.
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending = parts[-1]

            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=3600,
        )
        if not result.get("success"):
            return {"success": False, "logs": [], "error": "envCheck.sh failed"}

        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        error_fail_pattern = re.compile(r"\b(?:ERROR|FAIL)\b", re.IGNORECASE)
        matched_lines = [line for line in captured_lines if error_fail_pattern.search(line)]

        if matched_lines:
            logs = ["[ERROR] envCheck detected ERROR/FAIL lines:"] + [f"[ENVCHK] {line}" for line in matched_lines]
            return {"success": False, "logs": logs, "error": "envCheck output contains ERROR/FAIL"}

        return {"success": True, "logs": ["[OK] No Error, envCheck SUCCESS"]}

    # ============== ECM MODULE METHODS ==============

    async def download_and_extract_ecm_installer(
        self,
        host: str,
        username: str,
        password: str,
    ) -> dict:
        """Download and extract ECM installer kit from ECM_PACK folder in repo."""
        logs: list[str] = []
        target_dir = "/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT"
        repo_dir = Config.REPO_DIR
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        ensure_target_dir_cmd = self._ensure_oracle_owned_dir_cmd(target_dir)

        # Check if already extracted
        await self.ssh_service.execute_command(host, username, password, ensure_target_dir_cmd, get_pty=True)
        check_existing = await self.validation.check_directory_exists(host, username, password, f"{target_dir}/OFS_ECM_PACK")
        if check_existing.get("exists"):
            logs.append("[OK] ECM installer kit already extracted")
            return {"success": True, "logs": logs}

        git_auth_setup = self._git_auth_setup_cmd()
        cmd_prepare = (
            f"{git_auth_setup}"
            f"if [ -d {repo_dir}/.git ]; then "
            f"cd {repo_dir} && "
            f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
            f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
            f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
        )
        result = await self.ssh_service.execute_command(host, username, password, cmd_prepare, timeout=1800, get_pty=True)
        if not result["success"]:
            if result.get("stdout"):
                logs.append(result["stdout"])
            if result.get("stderr"):
                logs.append(result["stderr"])
            return {"success": False, "logs": logs, "error": result.get("stderr") or "Failed to prepare installer repo"}
        logs.append("[OK] Repository ready for ECM installer kit")

        # Find ECM zip file in ECM_PACK folder
        find_zip_cmd = (
            f"installer_zip=$(ls -1t {repo_dir}/ECM_PACK/*.zip 2>/dev/null | head -n 1); "
            "if [ -z \"$installer_zip\" ]; then echo 'INSTALLER_ZIP_NOT_FOUND'; exit 1; fi; "
            "echo $installer_zip"
        )
        zip_result = await self.ssh_service.execute_command(host, username, password, find_zip_cmd)
        if not zip_result["success"] or "INSTALLER_ZIP_NOT_FOUND" in zip_result.get("stdout", ""):
            return {"success": False, "logs": logs, "error": "ECM installer kit zip not found in repo ECM_PACK folder"}

        zip_path = zip_result.get("stdout", "").splitlines()[0].strip()
        logs.append(f"[INFO] ECM installer zip found: {zip_path}")

        # Extract as oracle user
        unzip_cmd = (
            "if command -v bsdtar >/dev/null 2>&1; then "
            f"bsdtar -xf {shell_escape(zip_path)} -C {target_dir}; "
            "else "
            f"unzip -oq {shell_escape(zip_path)} -d {target_dir}; "
            "fi"
        )
        unzip_cmd_shell = f"bash -lc {shell_escape(unzip_cmd)}"
        if username == "oracle":
            unzip_as_oracle_cmd = f"{ensure_target_dir_cmd} && {unzip_cmd_shell}"
        else:
            unzip_as_oracle_cmd = (
                f"{ensure_target_dir_cmd} && "
                "if command -v sudo >/dev/null 2>&1; then "
                f"(sudo chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"sudo -u oracle {unzip_cmd_shell}; "
                "else "
                f"(chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"su - oracle -c {shell_escape(unzip_cmd_shell)}; "
                "fi"
            )

        unzip_result = await self.ssh_service.execute_command(
            host, username, password, unzip_as_oracle_cmd, timeout=1800, get_pty=True
        )
        if not unzip_result["success"]:
            if unzip_result.get("stdout"):
                logs.append(unzip_result["stdout"])
            if unzip_result.get("stderr"):
                logs.append(unzip_result["stderr"])
            rc = unzip_result.get("returncode")
            return {
                "success": False,
                "logs": logs,
                "error": unzip_result.get("stderr")
                or unzip_result.get("stdout")
                or (f"Failed to unzip ECM installer kit (rc={rc})" if rc is not None else "Failed to unzip ECM installer kit"),
            }
        logs.append("[OK] ECM installer kit extracted")

        # Set oracle ownership and 775 permissions on extracted folder
        ecm_pack_dir = f"{target_dir}/OFS_ECM_PACK"
        chown_chmod_cmd = f"chown -R oracle:oinstall {ecm_pack_dir} && chmod -R 775 {ecm_pack_dir}"
        perm_result = await self.ssh_service.execute_command(
            host, username, password, chown_chmod_cmd, timeout=300, get_pty=True
        )
        if perm_result["success"]:
            logs.append("[OK] ECM pack ownership set to oracle:oinstall with 775 permissions")
        else:
            logs.append(f"[WARN] Failed to set permissions: {perm_result.get('stderr', '')}")

        return {"success": True, "logs": logs}

    async def set_ecm_permissions(self, host: str, username: str, password: str) -> dict:
        """Set permissions and ownership on ECM kit directory."""
        cmd = "chown -R oracle:oinstall /u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK && chmod -R 775 /u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK"
        result = await self.ssh_service.execute_command(host, username, password, cmd, get_pty=True)
        if not result["success"]:
            return {"success": False, "logs": [], "error": result.get("stderr") or "Failed to set ECM permissions"}
        return {"success": True, "logs": ["[OK] Ownership and permissions set on OFS_ECM_PACK"]}

    async def _resolve_repo_ecm_pack_file_path(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        filename: str,
    ) -> Optional[str]:
        """Resolve file path in ECM_PACK folder of repo."""
        preferred_path = f"{repo_dir}/ECM_PACK/{filename}"
        preferred_check = await self.ssh_service.execute_command(
            host, username, password, f"test -f {shell_escape(preferred_path)} && echo FOUND"
        )
        if preferred_check.get("success") and "FOUND" in (preferred_check.get("stdout") or ""):
            return preferred_path

        fallback_cmd = (
            f"src=$(find {repo_dir}/ECM_PACK -type f -name '{filename}' ! -name '*_BEFORE*' -print | head -n 1); "
            "if [ -z \"$src\" ]; then echo 'NOT_FOUND'; exit 0; fi; "
            "echo $src"
        )
        fallback_result = await self.ssh_service.execute_command(host, username, password, fallback_cmd)
        src_lines = (fallback_result.get("stdout") or "").splitlines()
        if not src_lines:
            return None
        first = src_lines[0].strip()
        if not first or first == "NOT_FOUND":
            return None
        return first

    async def _resolve_repo_sanc_pack_file_path(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        filename: str,
    ) -> Optional[str]:
        """Resolve file path for SANC files in the repo.

        Prefer SANC-specific folders if they exist, but fall back to a generic
        search so layout changes in the Git repo don't break automation.
        """
        # First try a SANC-specific subfolder (SANC_PACK or SANC_INSTALLER_KIT_AUTOMATION)
        candidate_dirs = [
            f"{repo_dir}/SANC_PACK",
            f"{repo_dir}/SANC_INSTALLER_KIT_AUTOMATION",
        ]
        for base in candidate_dirs:
            preferred_path = f"{base}/{filename}"
            preferred_check = await self.ssh_service.execute_command(
                host,
                username,
                password,
                f"test -f {shell_escape(preferred_path)} && echo FOUND",
            )
            if preferred_check.get("success") and "FOUND" in (preferred_check.get("stdout") or ""):
                return preferred_path

        # Fallback: search anywhere under repo for the given filename, but avoid *_BEFORE copies.
        fallback_cmd = (
            f"src=$(find {repo_dir} -type f -name '{filename}' ! -name '*_BEFORE*' -print | head -n 1); "
            "if [ -z \"$src\" ]; then echo 'NOT_FOUND'; exit 0; fi; "
            "echo $src"
        )
        fallback_result = await self.ssh_service.execute_command(host, username, password, fallback_cmd)
        src_lines = (fallback_result.get("stdout") or "").splitlines()
        if not src_lines:
            return None
        first = src_lines[0].strip()
        if not first or first == "NOT_FOUND":
            return None
        return first

    def _patch_ofs_ecm_schema_in_content(
        self,
        content: str,
        *,
        ecm_schema_jdbc_host: Optional[str],
        ecm_schema_jdbc_port: Optional[int],
        ecm_schema_jdbc_service: Optional[str],
        ecm_schema_host: Optional[str],
        ecm_schema_setup_env: Optional[str],
        ecm_schema_prefix_schema_name: Optional[str],
        ecm_schema_apply_same_for_all: Optional[str],
        ecm_schema_default_password: Optional[str],
        ecm_schema_datafile_dir: Optional[str],
        ecm_schema_config_schema_name: Optional[str],
        ecm_schema_atomic_schema_name: Optional[str],
    ) -> str:
        """Patch OFS_ECM_SCHEMA_IN.xml content with provided values."""
        updated = content

        # Update JDBC_URL
        if ecm_schema_jdbc_host is not None and ecm_schema_jdbc_port is not None and ecm_schema_jdbc_service is not None:
            jdbc_url = f"jdbc:oracle:thin:@//{ecm_schema_jdbc_host}:{ecm_schema_jdbc_port}/{ecm_schema_jdbc_service}"
            updated = re.sub(
                r"<JDBC_URL>.*?</JDBC_URL>",
                f"<JDBC_URL>{jdbc_url}</JDBC_URL>",
                updated,
                flags=re.DOTALL,
            )

        # Update HOST
        if ecm_schema_host is not None and str(ecm_schema_host).strip():
            updated = re.sub(r"<HOST>.*?</HOST>", f"<HOST>{ecm_schema_host}</HOST>", updated, flags=re.DOTALL)

        # Update SETUPINFO NAME and PREFIX_SCHEMA_NAME
        if ecm_schema_setup_env is not None or ecm_schema_prefix_schema_name is not None:
            def replace_setupinfo(m: re.Match) -> str:
                tag = m.group(0)
                if ecm_schema_setup_env is not None:
                    tag = re.sub(r'NAME="[^"]*"', f'NAME="{ecm_schema_setup_env}"', tag)
                if ecm_schema_prefix_schema_name is not None:
                    tag = re.sub(r'PREFIX_SCHEMA_NAME="[^"]*"', f'PREFIX_SCHEMA_NAME="{ecm_schema_prefix_schema_name}"', tag)
                return tag
            updated = re.sub(r'<SETUPINFO\b[^>]*/>', replace_setupinfo, updated)

        # Update PASSWORD
        if ecm_schema_apply_same_for_all is not None:
            updated = re.sub(
                r'(<PASSWORD\b[^>]*\bAPPLYSAMEFORALL=")[^"]*(")',
                rf"\g<1>{ecm_schema_apply_same_for_all}\g<2>",
                updated,
            )

        if ecm_schema_default_password is not None:
            updated = re.sub(
                r'(<PASSWORD\b[^>]*\bDEFAULT=")[^"]*(")',
                rf"\g<1>{ecm_schema_default_password}\g<2>",
                updated,
            )

        # Update DATAFILE paths
        updated = self._patch_datafile_paths(updated, ecm_schema_datafile_dir)

        # Update CONFIG schema name
        if ecm_schema_config_schema_name is not None:
            updated = re.sub(
                r'(<SCHEMA\b[^>]*\bTYPE="CONFIG"[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{ecm_schema_config_schema_name}\g<2>",
                updated,
            )

        # Update ATOMIC schema name
        if ecm_schema_atomic_schema_name is not None:
            updated = re.sub(
                r'(<SCHEMA\b[^>]*\bTYPE="ATOMIC"[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{ecm_schema_atomic_schema_name}\g<2>",
                updated,
            )

        return updated

    async def _patch_ofs_ecm_schema_in_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        ecm_schema_jdbc_host: Optional[str],
        ecm_schema_jdbc_port: Optional[int],
        ecm_schema_jdbc_service: Optional[str],
        ecm_schema_host: Optional[str],
        ecm_schema_setup_env: Optional[str],
        ecm_schema_prefix_schema_name: Optional[str],
        ecm_schema_apply_same_for_all: Optional[str],
        ecm_schema_default_password: Optional[str],
        ecm_schema_datafile_dir: Optional[str],
        ecm_schema_config_schema_name: Optional[str],
        ecm_schema_atomic_schema_name: Optional[str],
    ) -> dict:
        """Patch OFS_ECM_SCHEMA_IN.xml in the repo."""
        logs: list[str] = []

        src_path = await self._resolve_repo_ecm_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFS_ECM_SCHEMA_IN.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "OFS_ECM_SCHEMA_IN.xml not found in repo ECM_PACK folder"}
        logs.append(f"[INFO] Patching ECM schema XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched = self._patch_ofs_ecm_schema_in_content(
            original,
            ecm_schema_jdbc_host=ecm_schema_jdbc_host,
            ecm_schema_jdbc_port=ecm_schema_jdbc_port,
            ecm_schema_jdbc_service=ecm_schema_jdbc_service,
            ecm_schema_host=ecm_schema_host,
            ecm_schema_setup_env=ecm_schema_setup_env,
            ecm_schema_prefix_schema_name=ecm_schema_prefix_schema_name,
            ecm_schema_apply_same_for_all=ecm_schema_apply_same_for_all,
            ecm_schema_default_password=ecm_schema_default_password,
            ecm_schema_datafile_dir=ecm_schema_datafile_dir,
            ecm_schema_config_schema_name=ecm_schema_config_schema_name,
            ecm_schema_atomic_schema_name=ecm_schema_atomic_schema_name,
        )

        if patched == original:
            logs.append("[INFO] No changes needed for OFS_ECM_SCHEMA_IN.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_cmd = f"cp -f {src_path} {src_path}.backup.{ts}"
        await self.ssh_service.execute_command(host, username, password, backup_cmd, get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated OFS_ECM_SCHEMA_IN.xml in repo")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    # ============== SANC MODULE HELPERS ==============

    def _patch_ofs_sanc_schema_in_content(
        self,
        content: str,
        *,
        sanc_schema_jdbc_host: Optional[str],
        sanc_schema_jdbc_port: Optional[int],
        sanc_schema_jdbc_service: Optional[str],
        sanc_schema_host: Optional[str],
        sanc_schema_setup_env: Optional[str],
        sanc_schema_apply_same_for_all: Optional[str],
        sanc_schema_default_password: Optional[str],
        sanc_schema_datafile_dir: Optional[str],
        sanc_schema_tablespace_autoextend: Optional[str],
        sanc_schema_external_directory_value: Optional[str],
        sanc_schema_config_schema_name: Optional[str],
        sanc_schema_atomic_schema_name: Optional[str],
    ) -> str:
        """Patch OFS_SANC_SCHEMA_IN.xml content with UI-provided values.

        This mirrors the BD/ECM schema behaviour but targets the SANC schema file.
        """
        updated = content

        # JDBC URL
        if (
            sanc_schema_jdbc_host is not None
            and sanc_schema_jdbc_port is not None
            and sanc_schema_jdbc_service is not None
        ):
            jdbc_url = f"jdbc:oracle:thin:@//{sanc_schema_jdbc_host}:{sanc_schema_jdbc_port}/{sanc_schema_jdbc_service}"
            updated = re.sub(
                r"<JDBC_URL>.*?</JDBC_URL>",
                f"<JDBC_URL>{jdbc_url}</JDBC_URL>",
                updated,
                flags=re.DOTALL,
            )

        # HOST
        if sanc_schema_host is not None and str(sanc_schema_host).strip():
            updated = re.sub(r"<HOST>.*?</HOST>", f"<HOST>{sanc_schema_host}</HOST>", updated, flags=re.DOTALL)

        # SETUPINFO NAME
        if sanc_schema_setup_env is not None:
            updated = re.sub(
                r'(<SETUPINFO\b[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{sanc_schema_setup_env}\g<2>",
                updated,
            )

        # PASSWORD attributes
        if sanc_schema_apply_same_for_all is not None:
            updated = re.sub(
                r'(<PASSWORD\b[^>]*\bAPPLYSAMEFORALL=")[^"]*(")',
                rf"\g<1>{sanc_schema_apply_same_for_all}\g<2>",
                updated,
            )

        if sanc_schema_default_password is not None:
            updated = re.sub(
                r'(<PASSWORD\b[^>]*\bDEFAULT=")[^"]*(")',
                rf"\g<1>{sanc_schema_default_password}\g<2>",
                updated,
            )

        # TABLESPACE AUTOEXTEND
        if sanc_schema_tablespace_autoextend is not None:
            updated = re.sub(
                r'(\bAUTOEXTEND=")[^"]*(")',
                rf"\g<1>{sanc_schema_tablespace_autoextend}\g<2>",
                updated,
            )

        # DATAFILE directory
        updated = self._patch_datafile_paths(updated, sanc_schema_datafile_dir)

        # DIRECTORY VALUE (no strict ID match – SANC XML may use its own IDs)
        if sanc_schema_external_directory_value is not None:
            updated = re.sub(
                r'(<DIRECTORY\b[^>]*\bVALUE=")[^"]*(")',
                rf"\g<1>{sanc_schema_external_directory_value}\g<2>",
                updated,
            )

        # CONFIG schema name
        if sanc_schema_config_schema_name is not None:
            updated = re.sub(
                r'(<SCHEMA\b[^>]*\bTYPE="CONFIG"[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{sanc_schema_config_schema_name}\g<2>",
                updated,
            )

        # ATOMIC schema name
        if sanc_schema_atomic_schema_name is not None:
            updated = re.sub(
                r'(<SCHEMA\b[^>]*\bTYPE="ATOMIC"[^>]*\bNAME=")[^"]*(")',
                rf"\g<1>{sanc_schema_atomic_schema_name}\g<2>",
                updated,
            )

        return updated

    async def _patch_ofs_sanc_schema_in_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        sanc_schema_jdbc_host: Optional[str],
        sanc_schema_jdbc_port: Optional[int],
        sanc_schema_jdbc_service: Optional[str],
        sanc_schema_host: Optional[str],
        sanc_schema_setup_env: Optional[str],
        sanc_schema_apply_same_for_all: Optional[str],
        sanc_schema_default_password: Optional[str],
        sanc_schema_datafile_dir: Optional[str],
        sanc_schema_tablespace_autoextend: Optional[str],
        sanc_schema_external_directory_value: Optional[str],
        sanc_schema_config_schema_name: Optional[str],
        sanc_schema_atomic_schema_name: Optional[str],
    ) -> dict:
        """Patch OFS_SANC_SCHEMA_IN.xml in the repo."""
        logs: list[str] = []

        src_path = await self._resolve_repo_sanc_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFS_SANC_SCHEMA_IN.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "OFS_SANC_SCHEMA_IN.xml not found in repo"}
        logs.append(f"[INFO] Patching SANC schema XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched = self._patch_ofs_sanc_schema_in_content(
            original,
            sanc_schema_jdbc_host=sanc_schema_jdbc_host,
            sanc_schema_jdbc_port=sanc_schema_jdbc_port,
            sanc_schema_jdbc_service=sanc_schema_jdbc_service,
            sanc_schema_host=sanc_schema_host,
            sanc_schema_setup_env=sanc_schema_setup_env,
            sanc_schema_apply_same_for_all=sanc_schema_apply_same_for_all,
            sanc_schema_default_password=sanc_schema_default_password,
            sanc_schema_datafile_dir=sanc_schema_datafile_dir,
            sanc_schema_tablespace_autoextend=sanc_schema_tablespace_autoextend,
            sanc_schema_external_directory_value=sanc_schema_external_directory_value,
            sanc_schema_config_schema_name=sanc_schema_config_schema_name,
            sanc_schema_atomic_schema_name=sanc_schema_atomic_schema_name,
        )

        if patched == original:
            logs.append("[INFO] No changes needed for OFS_SANC_SCHEMA_IN.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        backup_cmd = f"cp -f {src_path} {src_path}.backup.{ts}"
        await self.ssh_service.execute_command(host, username, password, backup_cmd, get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated OFS_SANC_SCHEMA_IN.xml in repo")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    def _patch_sanc_properties_swiftinfo(self, content: str, swiftinfo: Optional[str]) -> str:
        """Patch or inject SWIFTINFO property in a default.properties-style file."""
        if swiftinfo is None:
            return content

        lines = content.splitlines()
        updated_lines: list[str] = []
        found = False
        for line in lines:
            if re.match(r"^\s*SWIFTINFO\s*=", line):
                updated_lines.append(f"SWIFTINFO={swiftinfo}")
                found = True
            else:
                updated_lines.append(line)
        if not found:
            updated_lines.append(f"SWIFTINFO={swiftinfo}")
        return "\n".join(updated_lines) + "\n"

    def _patch_ecm_default_properties_content(self, content: str, *, updates: dict[str, Optional[str]]) -> str:
        """Patch ECM default.properties content with provided values."""
        lines = content.splitlines(keepends=True)
        out_lines: list[str] = []

        for raw_line in lines:
            line_no_eol = raw_line.rstrip("\r\n")
            eol = raw_line[len(line_no_eol):]

            # Keep headers and blank lines
            if not line_no_eol or line_no_eol.startswith("##"):
                out_lines.append(raw_line)
                continue

            # Handle property lines
            if "=" in line_no_eol:
                key_part = line_no_eol.split("=", 1)[0].strip()
                user_value = updates.get(key_part)
                if user_value is not None:
                    # Strip inline comments if present
                    if "--" in line_no_eol:
                        out_lines.append(f"{key_part}={str(user_value)}{eol}")
                    else:
                        out_lines.append(f"{key_part}={str(user_value)}{eol}")
                    continue

            out_lines.append(raw_line)

        return "".join(out_lines)

    async def _patch_ecm_default_properties_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        updates: dict[str, Optional[str]],
    ) -> dict:
        """Patch ECM default.properties in the repo."""
        logs: list[str] = []
        src_path = await self._resolve_repo_ecm_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="default.properties"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "ECM default.properties not found in repo"}
        logs.append(f"[INFO] Patching ECM properties: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched = self._patch_ecm_default_properties_content(original, updates=updates)

        if patched == original:
            logs.append("[INFO] No changes needed for ECM default.properties")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        await self.ssh_service.execute_command(host, username, password, f"cp -f {src_path} {src_path}.backup.{ts}", get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated ECM default.properties in repo")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    async def _patch_ecm_ofsaai_install_config_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        updates: dict[str, Optional[str]],
    ) -> dict:
        """Patch ECM OFSAAI_InstallConfig.xml in the repo."""
        logs: list[str] = []
        src_path = await self._resolve_repo_ecm_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFSAAI_InstallConfig.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "ECM OFSAAI_InstallConfig.xml not found in repo"}
        logs.append(f"[INFO] Patching ECM OFSAAI XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched, warnings = self._patch_ofsaai_install_config_content(original, updates=updates)
        logs.extend(warnings)

        if patched == original:
            logs.append("[INFO] No changes needed for ECM OFSAAI_InstallConfig.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        await self.ssh_service.execute_command(host, username, password, f"cp -f {src_path} {src_path}.backup.{ts}", get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated ECM OFSAAI_InstallConfig.xml in repo")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    async def _patch_sanc_ofsaai_install_config_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        updates: dict[str, Optional[str]],
    ) -> dict:
        """Patch SANC OFSAAI_InstallConfig.xml in the repo."""
        logs: list[str] = []
        src_path = await self._resolve_repo_sanc_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="OFSAAI_InstallConfig.xml"
        )
        if not src_path:
            return {"success": False, "logs": logs, "error": "SANC OFSAAI_InstallConfig.xml not found in repo"}
        logs.append(f"[INFO] Patching SANC OFSAAI XML: {src_path}")

        read = await self._read_remote_file(host, username, password, src_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}

        original = read.get("content", "")
        patched, warnings = self._patch_ofsaai_install_config_content(original, updates=updates)
        logs.extend(warnings)

        if patched == original:
            logs.append("[INFO] No changes needed for SANC OFSAAI_InstallConfig.xml")
            return {"success": True, "logs": logs, "changed": False, "source_path": src_path}

        ts = time.strftime("%Y%m%d_%H%M%S")
        await self.ssh_service.execute_command(host, username, password, f"cp -f {src_path} {src_path}.backup.{ts}", get_pty=True)
        write = await self._write_remote_file(host, username, password, src_path, patched)
        if not write.get("success"):
            return {"success": False, "logs": logs, "error": write.get("error")}

        logs.append("[OK] Updated SANC OFSAAI_InstallConfig.xml in repo")
        return {"success": True, "logs": logs, "changed": True, "source_path": src_path}

    async def apply_ecm_config_files_from_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        # OFS_ECM_SCHEMA_IN.xml params
        ecm_schema_jdbc_host: Optional[str] = None,
        ecm_schema_jdbc_port: Optional[int] = None,
        ecm_schema_jdbc_service: Optional[str] = None,
        ecm_schema_host: Optional[str] = None,
        ecm_schema_setup_env: Optional[str] = None,
        ecm_schema_prefix_schema_name: Optional[str] = None,
        ecm_schema_apply_same_for_all: Optional[str] = None,
        ecm_schema_default_password: Optional[str] = None,
        ecm_schema_datafile_dir: Optional[str] = None,
        ecm_schema_config_schema_name: Optional[str] = None,
        ecm_schema_atomic_schema_name: Optional[str] = None,
        # ECM default.properties params
        ecm_prop_base_country: Optional[str] = None,
        ecm_prop_default_jurisdiction: Optional[str] = None,
        ecm_prop_smtp_host: Optional[str] = None,
        ecm_prop_web_service_user: Optional[str] = None,
        ecm_prop_web_service_password: Optional[str] = None,
        ecm_prop_nls_length_semantics: Optional[str] = None,
        ecm_prop_analyst_data_source: Optional[str] = None,
        ecm_prop_miner_data_source: Optional[str] = None,
        ecm_prop_configure_obiee: Optional[str] = None,
        ecm_prop_fsdf_upload_model: Optional[str] = None,
        ecm_prop_amlsource: Optional[str] = None,
        ecm_prop_kycsource: Optional[str] = None,
        ecm_prop_cssource: Optional[str] = None,
        ecm_prop_externalsystemsource: Optional[str] = None,
        ecm_prop_tbamlsource: Optional[str] = None,
        ecm_prop_fatcasource: Optional[str] = None,
        ecm_prop_ofsecm_datasrcname: Optional[str] = None,
        ecm_prop_comn_gateway_ds: Optional[str] = None,
        ecm_prop_t2jurl: Optional[str] = None,
        ecm_prop_j2turl: Optional[str] = None,
        ecm_prop_cmngtwyurl: Optional[str] = None,
        ecm_prop_bdurl: Optional[str] = None,
        ecm_prop_ofss_wls_url: Optional[str] = None,
        ecm_prop_aai_url: Optional[str] = None,
        ecm_prop_cs_url: Optional[str] = None,
        ecm_prop_arachnys_nns_service_url: Optional[str] = None,
        # ECM OFSAAI_InstallConfig.xml params
        ecm_aai_webappservertype: Optional[str] = None,
        ecm_aai_dbserver_ip: Optional[str] = None,
        ecm_aai_oracle_service_name: Optional[str] = None,
        ecm_aai_abs_driver_path: Optional[str] = None,
        ecm_aai_olap_server_implementation: Optional[str] = None,
        ecm_aai_sftp_enable: Optional[str] = None,
        ecm_aai_file_transfer_port: Optional[str] = None,
        ecm_aai_javaport: Optional[str] = None,
        ecm_aai_nativeport: Optional[str] = None,
        ecm_aai_agentport: Optional[str] = None,
        ecm_aai_iccport: Optional[str] = None,
        ecm_aai_iccnativeport: Optional[str] = None,
        ecm_aai_olapport: Optional[str] = None,
        ecm_aai_msgport: Optional[str] = None,
        ecm_aai_routerport: Optional[str] = None,
        ecm_aai_amport: Optional[str] = None,
        ecm_aai_https_enable: Optional[str] = None,
        ecm_aai_web_server_ip: Optional[str] = None,
        ecm_aai_web_server_port: Optional[str] = None,
        ecm_aai_context_name: Optional[str] = None,
        ecm_aai_webapp_context_path: Optional[str] = None,
        ecm_aai_web_local_path: Optional[str] = None,
        ecm_aai_weblogic_domain_home: Optional[str] = None,
        ecm_aai_ftspshare_path: Optional[str] = None,
        ecm_aai_sftp_user_id: Optional[str] = None,
    ) -> dict:
        """
        Fetch ECM config files from git repo, patch with UI values, and copy to ECM kit locations.
        """
        logs: list[str] = []
        updated_repo_pathspecs: set[str] = set()
        repo_dir = Config.REPO_DIR
        kit_dir = "/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK"
        kit_root_dir = "/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT"
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        fast_config_apply = str(Config.FAST_CONFIG_APPLY).strip().lower() in {"1", "true", "yes", "y"}
        ensure_kit_root_cmd = self._ensure_oracle_owned_dir_cmd(kit_root_dir)

        # Ensure repo is present
        git_auth_setup = self._git_auth_setup_cmd()
        if fast_config_apply:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && "
                f"{git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then "
                "echo 'REPO_READY_FAST'; "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        else:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && "
                f"{git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then "
                f"cd {repo_dir} && "
                f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
                f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        repo_result = await self.ssh_service.execute_command(
            host, username, password, cmd_prepare_repo, timeout=1800, get_pty=True
        )
        if not repo_result["success"]:
            if repo_result.get("stdout"):
                logs.append(repo_result["stdout"])
            if repo_result.get("stderr"):
                logs.append(repo_result["stderr"])
            return {"success": False, "logs": logs, "error": repo_result.get("stderr") or "Failed to prepare repo for ECM"}
        logs.append("[OK] Repo prepared for ECM config file fetch")

        # ECM file mappings (source in repo -> destination in kit)
        mappings = [
            ("OFS_ECM_SCHEMA_IN.xml", f"{kit_dir}/schema_creator/conf/OFS_ECM_SCHEMA_IN.xml"),
            ("default.properties", f"{kit_dir}/OFS_NGECM/conf/default.properties"),
            ("OFSAAI_InstallConfig.xml", f"{kit_dir}/OFS_AAI/conf/OFSAAI_InstallConfig.xml"),
        ]

        # Sanity checks
        check_repo = await self.ssh_service.execute_command(host, username, password, f"test -d {repo_dir}")
        if not check_repo["success"]:
            return {"success": False, "logs": logs, "error": f"Repo dir not found: {repo_dir}"}
        check_kit = await self.ssh_service.execute_command(host, username, password, f"test -d {kit_dir}")
        if not check_kit["success"]:
            return {"success": False, "logs": logs, "error": f"ECM installer kit not found: {kit_dir}"}

        # Patch OFS_ECM_SCHEMA_IN.xml
        schema_patch = await self._patch_ofs_ecm_schema_in_repo(
            host, username, password,
            repo_dir=repo_dir,
            ecm_schema_jdbc_host=ecm_schema_jdbc_host,
            ecm_schema_jdbc_port=ecm_schema_jdbc_port,
            ecm_schema_jdbc_service=ecm_schema_jdbc_service,
            ecm_schema_host=ecm_schema_host,
            ecm_schema_setup_env=ecm_schema_setup_env,
            ecm_schema_prefix_schema_name=ecm_schema_prefix_schema_name,
            ecm_schema_apply_same_for_all=ecm_schema_apply_same_for_all,
            ecm_schema_default_password=ecm_schema_default_password,
            ecm_schema_datafile_dir=ecm_schema_datafile_dir,
            ecm_schema_config_schema_name=ecm_schema_config_schema_name,
            ecm_schema_atomic_schema_name=ecm_schema_atomic_schema_name,
        )
        logs.extend(schema_patch.get("logs", []))
        if not schema_patch.get("success"):
            return {"success": False, "logs": logs, "error": schema_patch.get("error")}
        schema_changed = bool(schema_patch.get("changed"))
        if schema_changed and schema_patch.get("source_path"):
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, schema_patch["source_path"]))

        # Patch ECM default.properties
        # Apply defaults using target host IP dynamically
        base_url = f"http://{host}:7002"
        ecm_props = {
            "BASE_COUNTRY": ecm_prop_base_country or "US",
            "DEFAULT_JURISDICTION": ecm_prop_default_jurisdiction or "AMEA",
            "SMTP_HOST": ecm_prop_smtp_host or host,
            "WEB_SERVICE_USER": ecm_prop_web_service_user,
            "WEB_SERVICE_PASSWORD": ecm_prop_web_service_password,
            "NLS_LENGTH_SEMANTICS": ecm_prop_nls_length_semantics or "CHAR",
            "ANALYST_DATA_SOURCE": ecm_prop_analyst_data_source or "ANALYST",
            "MINER_DATA_SOURCE": ecm_prop_miner_data_source or "MINER",
            "CONFIGURE_OBIEE": ecm_prop_configure_obiee or "0",
            "FSDF_UPLOAD_MODEL": ecm_prop_fsdf_upload_model or "1",
            "AMLSOURCE": ecm_prop_amlsource or "FCCMATOMIC",
            "KYCSOURCE": ecm_prop_kycsource or "FCCMATOMIC",
            "CSSOURCE": ecm_prop_cssource or "FCCMATOMIC",
            "EXTERNALSYSTEMSOURCE": ecm_prop_externalsystemsource or "FCCMATOMIC",
            "TBAMLSOURCE": ecm_prop_tbamlsource or "FCCMATOMIC",
            "FATCASOURCE": ecm_prop_fatcasource or "",
            "OFSECM_DATASRCNAME": ecm_prop_ofsecm_datasrcname or "FCCMINFO",
            "COMN_GATWAY_DS": ecm_prop_comn_gateway_ds or "FCCMINFO",
            "T2JURL": ecm_prop_t2jurl or base_url,
            "J2TURL": ecm_prop_j2turl or base_url,
            "CMNGTWYURL": ecm_prop_cmngtwyurl or base_url,
            "BDURL": ecm_prop_bdurl or f"{base_url}/FICHOME",
            "OFSS_WLS_URL": ecm_prop_ofss_wls_url or base_url,
            "AAI_URL": ecm_prop_aai_url or f"{base_url}/FICHOME",
            "CS_URL": ecm_prop_cs_url or f"{base_url}/FICHOME",
            "ARACHNYS_NNS_SERVICE_URL": ecm_prop_arachnys_nns_service_url or f"{base_url}/FICHOME",
        }
        props_patch = await self._patch_ecm_default_properties_repo(
            host, username, password, repo_dir=repo_dir, updates=ecm_props
        )
        logs.extend(props_patch.get("logs", []))
        if not props_patch.get("success"):
            return {"success": False, "logs": logs, "error": props_patch.get("error")}
        props_changed = bool(props_patch.get("changed"))
        if props_changed and props_patch.get("source_path"):
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, props_patch["source_path"]))

        # Patch ECM OFSAAI_InstallConfig.xml
        ecm_aai_updates = {
            "WEBAPPSERVERTYPE": ecm_aai_webappservertype,
            "DBSERVER_IP": ecm_aai_dbserver_ip,
            "ORACLE_SID/SERVICE_NAME": ecm_aai_oracle_service_name,
            "ABS_DRIVER_PATH": ecm_aai_abs_driver_path,
            "OLAP_SERVER_IMPLEMENTATION": ecm_aai_olap_server_implementation,
            "SFTP_ENABLE": ecm_aai_sftp_enable,
            "FILE_TRANSFER_PORT": ecm_aai_file_transfer_port,
            "JAVAPORT": ecm_aai_javaport,
            "NATIVEPORT": ecm_aai_nativeport,
            "AGENTPORT": ecm_aai_agentport,
            "ICCPORT": ecm_aai_iccport,
            "ICCNATIVEPORT": ecm_aai_iccnativeport,
            "OLAPPORT": ecm_aai_olapport,
            "MSGPORT": ecm_aai_msgport,
            "ROUTERPORT": ecm_aai_routerport,
            "AMPORT": ecm_aai_amport,
            "HTTPS_ENABLE": ecm_aai_https_enable,
            "WEB_SERVER_IP": ecm_aai_web_server_ip,
            "WEB_SERVER_PORT": ecm_aai_web_server_port,
            "CONTEXT_NAME": ecm_aai_context_name,
            "WEBAPP_CONTEXT_PATH": ecm_aai_webapp_context_path,
            "WEB_LOCAL_PATH": ecm_aai_web_local_path,
            "WEBLOGIC_DOMAIN_HOME": ecm_aai_weblogic_domain_home,
            "OFSAAI_FTPSHARE_PATH": ecm_aai_ftspshare_path,
            "OFSAAI_SFTP_USER_ID": ecm_aai_sftp_user_id,
        }
        aai_patch = await self._patch_ecm_ofsaai_install_config_repo(
            host, username, password, repo_dir=repo_dir, updates=ecm_aai_updates
        )
        logs.extend(aai_patch.get("logs", []))
        if not aai_patch.get("success"):
            return {"success": False, "logs": logs, "error": aai_patch.get("error")}
        aai_changed = bool(aai_patch.get("changed"))
        if aai_changed and aai_patch.get("source_path"):
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, aai_patch["source_path"]))

        logs.append(
            "[INFO] ECM UI sync summary: "
            f"OFS_ECM_SCHEMA_IN.xml={'UPDATED' if schema_changed else 'UNCHANGED'}, "
            f"default.properties={'UPDATED' if props_changed else 'UNCHANGED'}, "
            f"OFSAAI_InstallConfig.xml={'UPDATED' if aai_changed else 'UNCHANGED'}"
        )
        if updated_repo_pathspecs:
            logs.append(
                f"[INFO] Git update summary: {len(updated_repo_pathspecs)} ECM repo file(s) changed: "
                + ", ".join(sorted(updated_repo_pathspecs))
            )
        else:
            logs.append("[INFO] Git update summary: 0 ECM repo file(s) changed")

        # Copy files from repo to kit locations
        for filename, dest_path in mappings:
            src_path = await self._resolve_repo_ecm_pack_file_path(
                host, username, password, repo_dir=repo_dir, filename=filename
            )
            if not src_path:
                return {"success": False, "logs": logs, "error": f"ECM file not found in repo: {filename}"}
            logs.append(f"[INFO] Using ECM {filename} from repo: {src_path}")

            # Backup existing file before replacing
            backup_cmd = (
                f"if [ -f {dest_path} ]; then "
                f"cp -f {dest_path} {dest_path}.backup.$(date +%Y%m%d_%H%M%S); "
                "fi"
            )
            await self.ssh_service.execute_command(host, username, password, backup_cmd, get_pty=True)

            copy_cmd = (
                f"mkdir -p $(dirname {dest_path}) && "
                f"cp -f {src_path} {dest_path} && "
                f"chown oracle:oinstall {dest_path} && "
                f"chmod 664 {dest_path}"
            )
            copy_result = await self.ssh_service.execute_command(host, username, password, copy_cmd, get_pty=True)
            if not copy_result["success"]:
                return {
                    "success": False,
                    "logs": logs,
                    "error": copy_result.get("stderr") or f"Failed to copy ECM {filename} to kit",
                }
            logs.append(f"[OK] Updated ECM kit file: {dest_path}")

        # Fix ownership of entire ECM kit directory to oracle
        fix_ownership_cmd = "chown -R oracle:oinstall /u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK && chmod -R 775 /u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK"
        await self.ssh_service.execute_command(host, username, password, fix_ownership_cmd, get_pty=True)
        logs.append("[OK] Fixed ECM kit ownership to oracle:oinstall")

        # Always push ECM config changes so the server-side clone stays aligned with UI-updated installer files.
        if updated_repo_pathspecs:
            push_result = await self._commit_and_push_repo_changes(
                host, username, password,
                repo_dir=repo_dir,
                commit_message="Update ECM installer configs from UI inputs",
                pathspecs=sorted(updated_repo_pathspecs),
            )
            logs.extend(push_result.get("logs", []))
        else:
            logs.append("[INFO] ECM config push skipped: no repo config files changed")

        return {"success": True, "logs": logs}

    async def apply_sanc_config_files_from_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        # OFS_SANC_SCHEMA_IN.xml params
        sanc_schema_jdbc_host: Optional[str] = None,
        sanc_schema_jdbc_port: Optional[int] = None,
        sanc_schema_jdbc_service: Optional[str] = None,
        sanc_schema_host: Optional[str] = None,
        sanc_schema_setup_env: Optional[str] = None,
        sanc_schema_apply_same_for_all: Optional[str] = None,
        sanc_schema_default_password: Optional[str] = None,
        sanc_schema_datafile_dir: Optional[str] = None,
        sanc_schema_tablespace_autoextend: Optional[str] = None,
        sanc_schema_external_directory_value: Optional[str] = None,
        sanc_schema_config_schema_name: Optional[str] = None,
        sanc_schema_atomic_schema_name: Optional[str] = None,
        # SANC default.properties SWIFTINFO values
        sanc_cs_swiftinfo: Optional[str] = None,
        sanc_tflt_swiftinfo: Optional[str] = None,
        # OFSAAI_InstallConfig.xml params (reuse BD Pack structure)
        aai_webappservertype: Optional[str] = None,
        aai_dbserver_ip: Optional[str] = None,
        aai_oracle_service_name: Optional[str] = None,
        aai_abs_driver_path: Optional[str] = None,
        aai_olap_server_implementation: Optional[str] = None,
        aai_sftp_enable: Optional[str] = None,
        aai_file_transfer_port: Optional[str] = None,
        aai_javaport: Optional[str] = None,
        aai_nativeport: Optional[str] = None,
        aai_agentport: Optional[str] = None,
        aai_iccport: Optional[str] = None,
        aai_iccnativeport: Optional[str] = None,
        aai_olapport: Optional[str] = None,
        aai_msgport: Optional[str] = None,
        aai_routerport: Optional[str] = None,
        aai_amport: Optional[str] = None,
        aai_https_enable: Optional[str] = None,
        aai_web_server_ip: Optional[str] = None,
        aai_web_server_port: Optional[str] = None,
        aai_context_name: Optional[str] = None,
        aai_webapp_context_path: Optional[str] = None,
        aai_web_local_path: Optional[str] = None,
        aai_weblogic_domain_home: Optional[str] = None,
        aai_ftspshare_path: Optional[str] = None,
        aai_sftp_user_id: Optional[str] = None,
    ) -> dict:
        """Fetch SANC config files from git repo, patch with UI values, and copy to SANC kit locations."""
        logs: list[str] = []
        updated_repo_pathspecs: set[str] = set()
        repo_dir = Config.REPO_DIR
        kit_dir = "/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK"
        kit_root_dir = "/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT"
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        fast_config_apply = str(Config.FAST_CONFIG_APPLY).strip().lower() in {"1", "true", "yes", "y"}
        ensure_kit_root_cmd = self._ensure_oracle_owned_dir_cmd(kit_root_dir)

        # Ensure repo is present
        git_auth_setup = self._git_auth_setup_cmd()
        if fast_config_apply:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && "
                f"{git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then "
                "echo 'REPO_READY_FAST'; "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        else:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && "
                f"{git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then "
                f"cd {repo_dir} && "
                f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
                f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )

        result = await self.ssh_service.execute_command(host, username, password, cmd_prepare_repo, timeout=1800, get_pty=True)
        if not result.get("success"):
            if result.get("stdout"):
                logs.append(result["stdout"])
            if result.get("stderr"):
                logs.append(result["stderr"])
            return {"success": False, "logs": logs, "error": result.get("stderr") or "Failed to prepare SANC installer repo"}
        logs.append("[OK] Repository ready for SANC configs")

        # SANC file mappings (source in repo -> destination in kit)
        mappings = [
            ("OFS_SANC_SCHEMA_IN.xml",   f"{kit_dir}/schema_creator/conf/OFS_SANC_SCHEMA_IN.xml"),
            ("default.properties_CS",    f"{kit_dir}/OFS_CS/conf/default.properties"),
            ("default.properties_TFLT",  f"{kit_dir}/OFS_TFLT/conf/default.properties"),
            ("OFSAAI_InstallConfig.xml",  f"{kit_dir}/OFS_AAI/conf/OFSAAI_InstallConfig.xml"),
        ]

        # Sanity checks
        check_repo = await self.ssh_service.execute_command(host, username, password, f"test -d {repo_dir}")
        if not check_repo["success"]:
            return {"success": False, "logs": logs, "error": f"Repo dir not found: {repo_dir}"}
        check_kit = await self.ssh_service.execute_command(host, username, password, f"test -d {kit_dir}")
        if not check_kit["success"]:
            return {"success": False, "logs": logs, "error": f"SANC installer kit not found: {kit_dir}"}

        # Patch OFS_SANC_SCHEMA_IN.xml
        schema_patch = await self._patch_ofs_sanc_schema_in_repo(
            host, username, password,
            repo_dir=repo_dir,
            sanc_schema_jdbc_host=sanc_schema_jdbc_host,
            sanc_schema_jdbc_port=sanc_schema_jdbc_port,
            sanc_schema_jdbc_service=sanc_schema_jdbc_service,
            sanc_schema_host=sanc_schema_host,
            sanc_schema_setup_env=sanc_schema_setup_env,
            sanc_schema_apply_same_for_all=sanc_schema_apply_same_for_all,
            sanc_schema_default_password=sanc_schema_default_password,
            sanc_schema_datafile_dir=sanc_schema_datafile_dir,
            sanc_schema_tablespace_autoextend=sanc_schema_tablespace_autoextend,
            sanc_schema_external_directory_value=sanc_schema_external_directory_value,
            sanc_schema_config_schema_name=sanc_schema_config_schema_name,
            sanc_schema_atomic_schema_name=sanc_schema_atomic_schema_name,
        )
        logs.extend(schema_patch.get("logs", []))
        if not schema_patch.get("success"):
            return {"success": False, "logs": logs, "error": schema_patch.get("error")}
        schema_changed = bool(schema_patch.get("changed"))
        if schema_changed and schema_patch.get("source_path"):
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, schema_patch["source_path"]))

        # Patch default.properties_CS (SWIFTINFO)
        cs_src = await self._resolve_repo_sanc_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="default.properties_CS"
        )
        cs_changed = False
        if cs_src:
            read_cs = await self._read_remote_file(host, username, password, cs_src)
            if not read_cs.get("success"):
                return {"success": False, "logs": logs, "error": read_cs.get("error")}
            original_cs = read_cs.get("content", "")
            patched_cs = self._patch_sanc_properties_swiftinfo(original_cs, sanc_cs_swiftinfo)
            if patched_cs != original_cs:
                ts = time.strftime("%Y%m%d_%H%M%S")
                await self.ssh_service.execute_command(host, username, password, f"cp -f {cs_src} {cs_src}.backup.{ts}", get_pty=True)
                write_cs = await self._write_remote_file(host, username, password, cs_src, patched_cs)
                if not write_cs.get("success"):
                    return {"success": False, "logs": logs, "error": write_cs.get("error")}
                logs.append("[OK] Updated default.properties_CS in repo")
                updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, cs_src))
                cs_changed = True
        else:
            logs.append("[WARN] default.properties_CS not found in repo - CS SWIFTINFO will not be patched")

        # Patch default.properties_TFLT (SWIFTINFO)
        tflt_src = await self._resolve_repo_sanc_pack_file_path(
            host, username, password, repo_dir=repo_dir, filename="default.properties_TFLT"
        )
        tflt_changed = False
        if tflt_src:
            read_tflt = await self._read_remote_file(host, username, password, tflt_src)
            if not read_tflt.get("success"):
                return {"success": False, "logs": logs, "error": read_tflt.get("error")}
            original_tflt = read_tflt.get("content", "")
            patched_tflt = self._patch_sanc_properties_swiftinfo(original_tflt, sanc_tflt_swiftinfo)
            if patched_tflt != original_tflt:
                ts = time.strftime("%Y%m%d_%H%M%S")
                await self.ssh_service.execute_command(host, username, password, f"cp -f {tflt_src} {tflt_src}.backup.{ts}", get_pty=True)
                write_tflt = await self._write_remote_file(host, username, password, tflt_src, patched_tflt)
                if not write_tflt.get("success"):
                    return {"success": False, "logs": logs, "error": write_tflt.get("error")}
                logs.append("[OK] Updated default.properties_TFLT in repo")
                updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, tflt_src))
                tflt_changed = True
        else:
            logs.append("[WARN] default.properties_TFLT not found in repo - TFLT SWIFTINFO will not be patched")

        # Patch OFSAAI_InstallConfig.xml
        aai_updates = {
            "WEBAPPSERVERTYPE": aai_webappservertype,
            "DBSERVER_IP": aai_dbserver_ip,
            "ORACLE_SID/SERVICE_NAME": aai_oracle_service_name,
            "ABS_DRIVER_PATH": aai_abs_driver_path,
            "OLAP_SERVER_IMPLEMENTATION": aai_olap_server_implementation,
            "SFTP_ENABLE": aai_sftp_enable,
            "FILE_TRANSFER_PORT": aai_file_transfer_port,
            "JAVAPORT": aai_javaport,
            "NATIVEPORT": aai_nativeport,
            "AGENTPORT": aai_agentport,
            "ICCPORT": aai_iccport,
            "ICCNATIVEPORT": aai_iccnativeport,
            "OLAPPORT": aai_olapport,
            "MSGPORT": aai_msgport,
            "ROUTERPORT": aai_routerport,
            "AMPORT": aai_amport,
            "HTTPS_ENABLE": aai_https_enable,
            "WEB_SERVER_IP": aai_web_server_ip,
            "WEB_SERVER_PORT": aai_web_server_port,
            "CONTEXT_NAME": aai_context_name,
            "WEBAPP_CONTEXT_PATH": aai_webapp_context_path,
            "WEB_LOCAL_PATH": aai_web_local_path,
            "WEBLOGIC_DOMAIN_HOME": aai_weblogic_domain_home,
            "OFSAAI_FTPSHARE_PATH": aai_ftspshare_path,
            "OFSAAI_SFTP_USER_ID": aai_sftp_user_id,
        }
        aai_patch = await self._patch_sanc_ofsaai_install_config_repo(
            host, username, password, repo_dir=repo_dir, updates=aai_updates,
        )
        logs.extend(aai_patch.get("logs", []))
        if not aai_patch.get("success"):
            return {"success": False, "logs": logs, "error": aai_patch.get("error")}
        aai_changed = bool(aai_patch.get("changed"))
        if aai_changed and aai_patch.get("source_path"):
            updated_repo_pathspecs.add(self._repo_rel_path(repo_dir, aai_patch["source_path"]))

        logs.append(
            "[INFO] SANC UI sync summary: "
            f"OFS_SANC_SCHEMA_IN.xml={'UPDATED' if schema_changed else 'UNCHANGED'}, "
            f"default.properties_CS={'UPDATED' if cs_changed else 'UNCHANGED'}, "
            f"default.properties_TFLT={'UPDATED' if tflt_changed else 'UNCHANGED'}, "
            f"OFSAAI_InstallConfig.xml={'UPDATED' if aai_changed else 'UNCHANGED'}"
        )
        if updated_repo_pathspecs:
            logs.append(
                f"[INFO] Git update summary: {len(updated_repo_pathspecs)} SANC repo file(s) changed: "
                + ", ".join(sorted(updated_repo_pathspecs))
            )
        else:
            logs.append("[INFO] Git update summary: 0 SANC repo file(s) changed")

        # Copy all files from repo to kit locations (always — kit is re-extracted fresh after restore)
        for filename, dest_path in mappings:
            src_path = await self._resolve_repo_sanc_pack_file_path(
                host, username, password, repo_dir=repo_dir, filename=filename
            )
            if not src_path:
                logs.append(f"[WARN] SANC file not found in repo, skipping copy: {filename}")
                continue
            logs.append(f"[INFO] Using SANC {filename} from repo: {src_path}")

            backup_cmd = (
                f"if [ -f {dest_path} ]; then "
                f"cp -f {dest_path} {dest_path}.backup.$(date +%Y%m%d_%H%M%S); "
                "fi"
            )
            await self.ssh_service.execute_command(host, username, password, backup_cmd, get_pty=True)

            copy_cmd = (
                f"mkdir -p $(dirname {dest_path}) && "
                f"cp -f {src_path} {dest_path} && "
                f"chown oracle:oinstall {dest_path} && "
                f"chmod 664 {dest_path}"
            )
            copy_result = await self.ssh_service.execute_command(host, username, password, copy_cmd, get_pty=True)
            if not copy_result["success"]:
                return {
                    "success": False,
                    "logs": logs,
                    "error": copy_result.get("stderr") or f"Failed to copy SANC {filename} to kit",
                }
            logs.append(f"[OK] Updated SANC kit file: {dest_path}")

        # Fix ownership of entire SANC kit directory to oracle
        fix_ownership_cmd = (
            f"chown -R oracle:oinstall {kit_dir} && chmod -R 775 {kit_dir}"
        )
        await self.ssh_service.execute_command(host, username, password, fix_ownership_cmd, get_pty=True)
        logs.append("[OK] Fixed SANC kit ownership to oracle:oinstall")

        # Push SANC config changes to git
        if updated_repo_pathspecs:
            push_result = await self._commit_and_push_repo_changes(
                host, username, password,
                repo_dir=repo_dir,
                commit_message="Update SANC installer configs from UI inputs",
                pathspecs=sorted(updated_repo_pathspecs),
            )
            logs.extend(push_result.get("logs", []))
        else:
            logs.append("[INFO] SANC config push skipped: no repo config files changed")

        return {"success": True, "logs": logs}

    async def run_ecm_osc_schema_creator(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Run ECM schema creator osc.sh."""
        osc_path = "/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK/schema_creator/bin/osc.sh"
        
        check = await self.ssh_service.execute_command(host, username, password, f"test -x {osc_path}")
        if not check["success"]:
            return {"success": False, "logs": [], "error": "ECM osc.sh not found or not executable"}

        schema_creator_dir = os.path.dirname(os.path.dirname(osc_path))
        pack_root_dir = os.path.dirname(schema_creator_dir)

        # Patch VerInfo.txt for Linux version compatibility
        verinfo_preflight_cmd = (
            f"pack_root={shell_escape(pack_root_dir)}; "
            "patched=0; "
            "found=0; "
            "while IFS= read -r vf; do "
            "  found=1; "
            "  if grep -Eq '^[[:space:]]*Linux_VERSION' \"$vf\"; then "
            "    sed -i -E 's/^[[:space:]]*Linux_VERSION.*$/Linux_VERSION=7,8,9/' \"$vf\"; "
            "  else "
            "    echo 'Linux_VERSION=7,8,9' >> \"$vf\"; "
            "  fi; "
            "  patched=$((patched+1)); "
            "  echo \"[INFO] VerInfo patched: $vf\"; "
            "done < <(find \"$pack_root\" -type f -name 'VerInfo.txt' 2>/dev/null); "
            "if [ \"$found\" -eq 0 ]; then "
            "  echo '[WARN] VerInfo.txt not found under OFS_ECM_PACK'; "
            "else "
            "  echo \"[INFO] VerInfo files patched count: $patched\"; "
            "fi"
        )

        # Use script -c to provide a proper TTY for osc.sh which reads from /dev/tty
        osc_run_cmd = f"cd $(dirname {osc_path}) && (./osc.sh -s || ./osc.sh -S)"
        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"{verinfo_preflight_cmd}; "
            f"script -q -c {shell_escape(osc_run_cmd)} /dev/null"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}"

        captured_lines: list[str] = []
        pending = ""

        async def output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return

            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending = parts[-1]

            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host, username, password, command,
            on_output_callback=output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=3600,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        # Check for fatal errors in output
        fatal_runtime_patterns = [
            re.compile(r"Exception in thread \"main\"", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
            re.compile(r"\bSP2-0306\b", re.IGNORECASE),
            re.compile(r"\bSP2-0157\b", re.IGNORECASE),
            re.compile(r"\bORA-01017\b", re.IGNORECASE),
            re.compile(r"\bFAIL\b", re.IGNORECASE),
            re.compile(r"ERROR while applying", re.IGNORECASE),
        ]
        runtime_fatal_lines = [
            line for line in captured_lines if any(p.search(line) for p in fatal_runtime_patterns)
        ]
        if runtime_fatal_lines:
            logs = ["[ERROR] ECM osc.sh runtime output contains fatal errors:"] + [
                f"[OSCOUT] {line}" for line in runtime_fatal_lines[:20]
            ]
            return {"success": False, "logs": logs, "error": "ECM osc.sh runtime output contains fatal errors"}

        # Check log file
        logs_dir = f"{schema_creator_dir}/logs"
        latest_log_cmd = (
            f"log_file=$(ls -1t {logs_dir}/* 2>/dev/null | head -n 1); "
            "if [ -z \"$log_file\" ]; then echo 'LOG_NOT_FOUND'; exit 0; fi; "
            "echo $log_file"
        )
        latest_log_result = await self.ssh_service.execute_command(host, username, password, latest_log_cmd)
        latest_log = (latest_log_result.get("stdout") or "").splitlines()[0].strip() if latest_log_result.get("stdout") else ""

        if not latest_log or latest_log == "LOG_NOT_FOUND":
            return {
                "success": False,
                "logs": ["[ERROR] ECM osc.sh completed but schema_creator log file was not found"],
                "error": "ECM schema_creator log file not found",
            }

        grep_cmd = f"grep -Ein 'ERROR|FAIL' {shell_escape(latest_log)} || true"
        grep_result = await self.ssh_service.execute_command(host, username, password, grep_cmd)
        matches = [line.strip() for line in (grep_result.get('stdout') or '').splitlines() if line.strip()]

        schema_exists_pattern = re.compile(r"(already\s+exist|already\s+exists|ora-00955|name is already used)", re.IGNORECASE)
        schema_exists_lines = [line for line in matches if schema_exists_pattern.search(line)]
        fatal_lines = [line for line in matches if line not in schema_exists_lines]

        if schema_exists_lines:
            logs = [f"[INFO] Checked ECM log: {latest_log}"]
            logs.append("[WARN] ECM Schema already exists. Skipping schema creation and moving to next step.")
            logs.extend([f"[OSCLOG] {line}" for line in schema_exists_lines])
            if fatal_lines:
                logs.extend([f"[OSCLOG] {line}" for line in fatal_lines])
                return {"success": False, "logs": logs, "error": "ECM osc.sh log contains non-skippable ERROR/FAIL"}
            return {"success": True, "logs": logs}

        if fatal_lines:
            logs = [f"[ERROR] ECM osc.sh log contains ERROR/FAIL in {latest_log}:"] + [f"[OSCLOG] {line}" for line in fatal_lines]
            return {"success": False, "logs": logs, "error": "ECM osc.sh log contains ERROR/FAIL"}

        if not result.get("success"):
            return {"success": False, "logs": [f"[INFO] Checked ECM log: {latest_log}"], "error": "ECM osc.sh failed"}

        return {"success": True, "logs": [f"[INFO] Checked ECM log: {latest_log}", "[OK] No Error, ECM osc.sh SUCCESS"]}

    async def run_ecm_setup_silent(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Run ECM setup.sh SILENT."""
        setup_path = "/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK/bin/setup.sh"

        check = await self.ssh_service.execute_command(host, username, password, f"test -x {setup_path}")
        if not check["success"]:
            return {"success": False, "logs": [], "error": "ECM setup.sh not found or not executable"}

        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"cd $(dirname {setup_path}) && "
            "./setup.sh SILENT"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}"

        # Capture output lines for failure-pattern detection
        captured_lines: list[str] = []
        pending_buf = ""

        async def _ecm_setup_output_collector(text: str) -> None:
            nonlocal pending_buf
            if not text:
                return
            pending_buf += text.replace("\r", "\n")
            parts = pending_buf.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending_buf = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host, username, password, command,
            on_output_callback=_ecm_setup_output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=36000,
        )
        tail = pending_buf.strip()
        if tail:
            captured_lines.append(tail)

        # Collect installation summary
        pack_log_path = "/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK/logs/Pack_Install.log"
        summary_cmd = (
            f'log={shell_escape(pack_log_path)}; '
            'if [ -f "$log" ]; then '
            'tail -80 "$log"; '
            'else '
            'echo "FILE_NOT_FOUND"; '
            'fi'
        )
        summary_result = await self.ssh_service.execute_command(host, username, password, summary_cmd)
        summary_out = (summary_result.get("stdout") or "").strip()

        summary_logs: list[str] = []
        if not summary_out or summary_out == "FILE_NOT_FOUND":
            summary_logs.append(f"[WARN] ECM Pack_Install.log not found at: {pack_log_path}")
        else:
            summary_logs = ["", f"--- ECM Pack_Install.log ({pack_log_path}) ---"] + summary_out.splitlines()

        # Detect application-level failures (setup.sh may exit 0 even on failure)
        setup_fatal_patterns = [
            re.compile(r"Installation terminated", re.IGNORECASE),
            re.compile(r"Pre-?Check failed", re.IGNORECASE),
            re.compile(r"APP Pre-?Check failed", re.IGNORECASE),
            re.compile(r"Installation\s+failed", re.IGNORECASE),
            re.compile(r"INSTALLATION.*FAIL", re.IGNORECASE),
            re.compile(r"Exception in thread", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
        ]
        fatal_output_lines = [
            line for line in captured_lines if any(p.search(line) for p in setup_fatal_patterns)
        ]

        if not result.get("success") or fatal_output_lines:
            error_detail = "ECM setup.sh SILENT failed"
            if fatal_output_lines:
                error_detail = f"ECM setup.sh SILENT application failure detected: {fatal_output_lines[0][:120]}"
            error_logs = []
            if fatal_output_lines:
                error_logs = ["[ERROR] ECM setup.sh output contains fatal errors:"] + [
                    f"[SETUP] {line}" for line in fatal_output_lines[:10]
                ]
            return {"success": False, "logs": error_logs + summary_logs, "error": error_detail}

        logs = [f"[OK] ECM setup.sh SILENT completed from {setup_path}"] + summary_logs
        return {"success": True, "logs": logs}

    # ============== SANC MODULE METHODS ==============

    async def download_and_extract_sanc_installer(
        self,
        host: str,
        username: str,
        password: str,
    ) -> dict:
        """Download and extract SANC installer kit from SANC folder in repo."""
        logs: list[str] = []
        target_dir = "/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT"
        repo_dir = Config.REPO_DIR
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        ensure_target_dir_cmd = self._ensure_oracle_owned_dir_cmd(target_dir)

        # Check if already extracted
        await self.ssh_service.execute_command(host, username, password, ensure_target_dir_cmd, get_pty=True)
        check_existing = await self.validation.check_directory_exists(
            host, username, password, f"{target_dir}/OFS_SANC_PACK"
        )
        if check_existing.get("exists"):
            logs.append("[OK] SANC installer kit already extracted")
            return {"success": True, "logs": logs}

        git_auth_setup = self._git_auth_setup_cmd()
        cmd_prepare = (
            f"{git_auth_setup}"
            f"if [ -d {repo_dir}/.git ]; then "
            f"cd {repo_dir} && "
            f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
            f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
            f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
        )
        result = await self.ssh_service.execute_command(host, username, password, cmd_prepare, timeout=1800, get_pty=True)
        if not result.get("success"):
            if result.get("stdout"):
                logs.append(result["stdout"])
            if result.get("stderr"):
                logs.append(result["stderr"])
            return {"success": False, "logs": logs, "error": result.get("stderr") or "Failed to prepare SANC installer repo"}
        logs.append("[OK] Repository ready for SANC installer kit")

        # Prefer zip inside SANC_PACK; fall back to first SANC*.zip anywhere
        find_zip_cmd = (
            f"installer_zip=$(ls -1t {repo_dir}/SANC_PACK/*.zip 2>/dev/null | head -n 1); "
            "if [ -z \"$installer_zip\" ]; then "
            f"installer_zip=$(find {repo_dir} -maxdepth 4 -type f -name '*SANC*.zip' 2>/dev/null | head -n 1); "
            "fi; "
            "if [ -z \"$installer_zip\" ]; then echo 'INSTALLER_ZIP_NOT_FOUND'; exit 1; fi; "
            "echo $installer_zip"
        )
        zip_result = await self.ssh_service.execute_command(host, username, password, find_zip_cmd)
        if not zip_result.get("success") or "INSTALLER_ZIP_NOT_FOUND" in (zip_result.get("stdout") or ""):
            return {"success": False, "logs": logs, "error": "SANC installer kit zip not found in repo"}

        zip_path = (zip_result.get("stdout") or "").splitlines()[0].strip()
        logs.append(f"[INFO] SANC installer zip found: {zip_path}")

        # Extract as oracle user
        unzip_cmd = (
            "if command -v bsdtar >/dev/null 2>&1; then "
            f"bsdtar -xf {shell_escape(zip_path)} -C {target_dir}; "
            "else "
            f"unzip -oq {shell_escape(zip_path)} -d {target_dir}; "
            "fi"
        )
        unzip_cmd_shell = f"bash -lc {shell_escape(unzip_cmd)}"
        if username == "oracle":
            unzip_as_oracle_cmd = f"{ensure_target_dir_cmd} && {unzip_cmd_shell}"
        else:
            unzip_as_oracle_cmd = (
                f"{ensure_target_dir_cmd} && "
                "if command -v sudo >/dev/null 2>&1; then "
                f"(sudo chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"sudo -u oracle {unzip_cmd_shell}; "
                "else "
                f"(chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"su - oracle -c {shell_escape(unzip_cmd_shell)}; "
                "fi"
            )

        unzip_result = await self.ssh_service.execute_command(
            host, username, password, unzip_as_oracle_cmd, timeout=1800, get_pty=True
        )
        if not unzip_result.get("success"):
            if unzip_result.get("stdout"):
                logs.append(unzip_result["stdout"])
            if unzip_result.get("stderr"):
                logs.append(unzip_result["stderr"])
            rc = unzip_result.get("returncode")
            return {
                "success": False,
                "logs": logs,
                "error": unzip_result.get("stderr")
                or unzip_result.get("stdout")
                or (f"Failed to unzip SANC installer kit (rc={rc})" if rc is not None else "Failed to unzip SANC installer kit"),
            }
        logs.append("[OK] SANC installer kit extracted")

        # Ensure SANC pack folder has correct ownership/permissions
        sanc_pack_dir = f"{target_dir}/OFS_SANC_PACK"
        chown_chmod_cmd = f"chown -R oracle:oinstall {sanc_pack_dir} && chmod -R 775 {sanc_pack_dir}"
        perm_result = await self.ssh_service.execute_command(
            host, username, password, chown_chmod_cmd, timeout=300, get_pty=True
        )
        if perm_result.get("success"):
            logs.append("[OK] SANC pack ownership set to oracle:oinstall with 775 permissions")
        else:
            logs.append(f"[WARN] Failed to set SANC permissions: {perm_result.get('stderr', '')}")

        return {"success": True, "logs": logs}

    async def set_sanc_permissions(self, host: str, username: str, password: str) -> dict:
        """Set permissions and ownership on SANC kit directory."""
        cmd = "chown -R oracle:oinstall /u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK && chmod -R 775 /u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK"
        result = await self.ssh_service.execute_command(host, username, password, cmd, get_pty=True)
        if not result.get("success"):
            return {"success": False, "logs": [], "error": result.get("stderr") or "Failed to set SANC permissions"}
        return {"success": True, "logs": ["[OK] Ownership and permissions set on OFS_SANC_PACK"]}

    async def run_sanc_osc_schema_creator(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Run SANC schema creator osc.sh."""
        osc_path = "/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK/schema_creator/bin/osc.sh"

        check = await self.ssh_service.execute_command(host, username, password, f"test -x {osc_path}")
        if not check.get("success"):
            return {"success": False, "logs": [], "error": "SANC osc.sh not found or not executable"}

        schema_creator_dir = os.path.dirname(os.path.dirname(osc_path))
        pack_root_dir = os.path.dirname(schema_creator_dir)

        verinfo_preflight_cmd = (
            f"pack_root={shell_escape(pack_root_dir)}; "
            "patched=0; "
            "found=0; "
            "while IFS= read -r vf; do "
            "  found=1; "
            "  if grep -Eq '^[[:space:]]*Linux_VERSION' \"$vf\"; then "
            "    sed -i -E 's/^[[:space:]]*Linux_VERSION.*$/Linux_VERSION=7,8,9/' \"$vf\"; "
            "  else "
            "    echo 'Linux_VERSION=7,8,9' >> \"$vf\"; "
            "  fi; "
            "  patched=$((patched+1)); "
            "  echo \"[INFO] VerInfo patched: $vf\"; "
            "done < <(find \"$pack_root\" -type f -name 'VerInfo.txt' 2>/dev/null); "
            "if [ \"$found\" -eq 0 ]; then "
            "  echo '[WARN] VerInfo.txt not found under OFS_SANC_PACK'; "
            "else "
            "  echo \"[INFO] VerInfo files patched count: $patched\"; "
            "fi"
        )

        osc_run_cmd = f"cd $(dirname {osc_path}) && (./osc.sh -s || ./osc.sh -S)"
        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"{verinfo_preflight_cmd}; "
            f"script -q -c {shell_escape(osc_run_cmd)} /dev/null"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}"

        captured_lines: list[str] = []
        pending = ""

        async def _sanc_osc_output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return

            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending = parts[-1]

            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=_sanc_osc_output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=3600,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        fatal_runtime_patterns = [
            re.compile(r"Exception in thread \"main\"", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
            re.compile(r"\bSP2-0306\b", re.IGNORECASE),
            re.compile(r"\bSP2-0157\b", re.IGNORECASE),
            re.compile(r"\bORA-01017\b", re.IGNORECASE),
            re.compile(r"\bFAIL\b", re.IGNORECASE),
            re.compile(r"ERROR while applying", re.IGNORECASE),
        ]
        runtime_fatal_lines = [
            line for line in captured_lines if any(p.search(line) for p in fatal_runtime_patterns)
        ]
        if runtime_fatal_lines:
            logs = ["[ERROR] SANC osc.sh runtime output contains fatal errors:"] + [
                f"[OSCOUT] {line}" for line in runtime_fatal_lines[:20]
            ]
            return {"success": False, "logs": logs, "error": "SANC osc.sh runtime output contains fatal errors"}

        logs_dir = f"{schema_creator_dir}/logs"
        latest_log_cmd = (
            f"log_file=$(ls -1t {logs_dir}/* 2>/dev/null | head -n 1); "
            "if [ -z \"$log_file\" ]; then echo 'LOG_NOT_FOUND'; exit 0; fi; "
            "echo $log_file"
        )
        latest_log_result = await self.ssh_service.execute_command(host, username, password, latest_log_cmd)
        latest_log = (latest_log_result.get("stdout") or "").splitlines()[0].strip() if latest_log_result.get("stdout") else ""

        if not latest_log or latest_log == "LOG_NOT_FOUND":
            return {
                "success": False,
                "logs": ["[ERROR] SANC osc.sh completed but schema_creator log file was not found"],
                "error": "SANC schema_creator log file not found",
            }

        grep_cmd = f"grep -Ein 'ERROR|FAIL' {shell_escape(latest_log)} || true"
        grep_result = await self.ssh_service.execute_command(host, username, password, grep_cmd)
        matches = [line.strip() for line in (grep_result.get("stdout") or "").splitlines() if line.strip()]

        schema_exists_pattern = re.compile(r"(already\s+exist|already\s+exists|ora-00955|name is already used)", re.IGNORECASE)
        schema_exists_lines = [line for line in matches if schema_exists_pattern.search(line)]
        fatal_lines = [line for line in matches if line not in schema_exists_lines]

        if schema_exists_lines:
            logs = [f"[INFO] Checked SANC log: {latest_log}"]
            logs.append("[WARN] SANC schema already exists. Skipping schema creation and moving to next step.")
            logs.extend([f"[OSCLOG] {line}" for line in schema_exists_lines])
            if fatal_lines:
                logs.extend([f"[OSCLOG] {line}" for line in fatal_lines])
                return {"success": False, "logs": logs, "error": "SANC osc.sh log contains non-skippable ERROR/FAIL"}
            return {"success": True, "logs": logs}

        if fatal_lines:
            logs = [
                f"[ERROR] SANC osc.sh log contains ERROR/FAIL in {latest_log}:"
            ] + [f"[OSCLOG] {line}" for line in fatal_lines]
            return {"success": False, "logs": logs, "error": "SANC osc.sh log contains ERROR/FAIL"}

        if not result.get("success"):
            return {
                "success": False,
                "logs": [f"[INFO] Checked SANC log: {latest_log}"],
                "error": "SANC osc.sh failed",
            }

        return {"success": True, "logs": [f"[INFO] Checked SANC log: {latest_log}", "[OK] No Error, SANC osc.sh SUCCESS"]}

    async def run_sanc_setup_silent(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Run SANC setup.sh SILENT."""
        setup_path = "/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK/bin/setup.sh"

        check = await self.ssh_service.execute_command(host, username, password, f"test -x {setup_path}")
        if not check.get("success"):
            return {"success": False, "logs": [], "error": "SANC setup.sh not found or not executable"}

        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"cd $(dirname {setup_path}) && "
            "./setup.sh SILENT"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}"

        captured_lines: list[str] = []
        pending_buf = ""

        async def _sanc_setup_output_collector(text: str) -> None:
            nonlocal pending_buf
            if not text:
                return
            pending_buf += text.replace("\r", "\n")
            parts = pending_buf.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending_buf = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=_sanc_setup_output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=36000,
        )
        tail = pending_buf.strip()
        if tail:
            captured_lines.append(tail)

        pack_log_path = "/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK/logs/Pack_Install.log"
        summary_cmd = (
            f"log={shell_escape(pack_log_path)}; "
            "if [ -f \"$log\" ]; then "
            "tail -80 \"$log\"; "
            "else "
            "echo \"FILE_NOT_FOUND\"; "
            "fi"
        )
        summary_result = await self.ssh_service.execute_command(host, username, password, summary_cmd)
        summary_out = (summary_result.get("stdout") or "").strip()

        summary_logs: list[str] = []
        if not summary_out or summary_out == "FILE_NOT_FOUND":
            summary_logs.append(f"[WARN] SANC Pack_Install.log not found at: {pack_log_path}")
        else:
            summary_logs = ["", f"--- SANC Pack_Install.log ({pack_log_path}) ---"] + summary_out.splitlines()
        setup_fatal_patterns = [
            re.compile(r"Installation terminated", re.IGNORECASE),
            re.compile(r"Pre-?Check failed", re.IGNORECASE),
            re.compile(r"APP Pre-?Check failed", re.IGNORECASE),
            re.compile(r"Installation\s+failed", re.IGNORECASE),
            re.compile(r"Exception in thread", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
        ]
        fatal_output_lines = [
            line for line in captured_lines if any(p.search(line) for p in setup_fatal_patterns)
        ]
        if not result.get("success") or fatal_output_lines:
            error_detail = "SANC setup.sh SILENT failed"
            if fatal_output_lines:
                error_detail = f"SANC setup.sh SILENT application failure detected: {fatal_output_lines[0][:120]}"
            error_logs: list[str] = []
            if fatal_output_lines:
                error_logs = ["[ERROR] SANC setup.sh output contains fatal errors:"] + [
                    f"[SETUP] {line}" for line in fatal_output_lines[:10]
                ]
            return {"success": False, "logs": error_logs + summary_logs, "error": error_detail}

        logs = [f"[OK] SANC setup.sh SILENT completed from {setup_path}"] + summary_logs
        return {"success": True, "logs": logs}

    # ============== CRR MODULE ==============

    CRR_KIT_ROOT = "/u01/Installation_Kit/CRR_PACK_INSTALLATION_KIT"
    CRR_KIT_DIR = "/u01/Installation_Kit/CRR_PACK_INSTALLATION_KIT/OFS_CRR_PACK"
    CRR_REPO_FOLDER = "CRR_PACK"

    async def download_and_extract_crr_installer(self, host: str, username: str, password: str) -> dict:
        """Extract the CRR kit (CRR_PACK/p33940400_81100_Linux-x86-64.zip) into CRR_PACK_INSTALLATION_KIT.

        An existing OFS_CRR_PACK folder is reused, never removed.
        """
        logs: list[str] = []
        target_dir = self.CRR_KIT_ROOT
        repo_dir = Config.REPO_DIR
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        ensure_target_dir_cmd = self._ensure_oracle_owned_dir_cmd(target_dir)

        await self.ssh_service.execute_command(host, username, password, ensure_target_dir_cmd, get_pty=True)
        check_existing = await self.validation.check_directory_exists(host, username, password, self.CRR_KIT_DIR)
        if check_existing.get("exists"):
            logs.append("[OK] CRR installer kit already extracted - reusing existing OFS_CRR_PACK")
            return {"success": True, "logs": logs}

        git_auth_setup = self._git_auth_setup_cmd()
        cmd_prepare = (
            f"{git_auth_setup}"
            f"if [ -d {repo_dir}/.git ]; then "
            f"cd {repo_dir} && "
            f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
            f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
            f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
        )
        result = await self.ssh_service.execute_command(host, username, password, cmd_prepare, timeout=1800, get_pty=True)
        if not result.get("success"):
            if result.get("stdout"):
                logs.append(result["stdout"])
            if result.get("stderr"):
                logs.append(result["stderr"])
            return {"success": False, "logs": logs, "error": result.get("stderr") or "Failed to prepare CRR installer repo"}
        logs.append("[OK] Repository ready for CRR installer kit")

        find_zip_cmd = (
            f"installer_zip=$(ls -1t {repo_dir}/{self.CRR_REPO_FOLDER}/p33940400*.zip 2>/dev/null | head -n 1); "
            "if [ -z \"$installer_zip\" ]; then "
            f"installer_zip=$(ls -1t {repo_dir}/{self.CRR_REPO_FOLDER}/*.zip 2>/dev/null | head -n 1); "
            "fi; "
            "if [ -z \"$installer_zip\" ]; then "
            f"installer_zip=$(find {repo_dir} -maxdepth 4 -type f -name '*33940400*.zip' 2>/dev/null | head -n 1); "
            "fi; "
            "if [ -z \"$installer_zip\" ]; then echo 'INSTALLER_ZIP_NOT_FOUND'; exit 1; fi; "
            "echo $installer_zip"
        )
        zip_result = await self.ssh_service.execute_command(host, username, password, find_zip_cmd)
        if not zip_result.get("success") or "INSTALLER_ZIP_NOT_FOUND" in (zip_result.get("stdout") or ""):
            return {"success": False, "logs": logs, "error": "CRR installer kit zip not found in repo (CRR_PACK/p33940400_81100_Linux-x86-64.zip)"}
        zip_path = (zip_result.get("stdout") or "").splitlines()[0].strip()
        logs.append(f"[INFO] CRR installer zip found: {zip_path}")

        unzip_cmd = (
            "if command -v bsdtar >/dev/null 2>&1; then "
            f"bsdtar -xf {shell_escape(zip_path)} -C {target_dir}; "
            "else "
            f"unzip -oq {shell_escape(zip_path)} -d {target_dir}; "
            "fi"
        )
        unzip_cmd_shell = f"bash -lc {shell_escape(unzip_cmd)}"
        if username == "oracle":
            unzip_as_oracle_cmd = f"{ensure_target_dir_cmd} && {unzip_cmd_shell}"
        else:
            unzip_as_oracle_cmd = (
                f"{ensure_target_dir_cmd} && "
                "if command -v sudo >/dev/null 2>&1; then "
                f"(sudo chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"sudo -u oracle {unzip_cmd_shell}; "
                "else "
                f"(chmod a+r {shell_escape(zip_path)} 2>/dev/null || true) && "
                f"su - oracle -c {shell_escape(unzip_cmd_shell)}; "
                "fi"
            )
        unzip_result = await self.ssh_service.execute_command(
            host, username, password, unzip_as_oracle_cmd, timeout=1800, get_pty=True
        )
        if not unzip_result.get("success"):
            if unzip_result.get("stdout"):
                logs.append(unzip_result["stdout"])
            if unzip_result.get("stderr"):
                logs.append(unzip_result["stderr"])
            return {
                "success": False,
                "logs": logs,
                "error": unzip_result.get("stderr") or unzip_result.get("stdout") or "Failed to unzip CRR installer kit",
            }
        logs.append("[OK] CRR installer kit extracted")

        check_after = await self.validation.check_directory_exists(host, username, password, self.CRR_KIT_DIR)
        if not check_after.get("exists"):
            return {"success": False, "logs": logs, "error": "OFS_CRR_PACK folder not found after unzip"}
        return {"success": True, "logs": logs}

    async def set_crr_permissions(self, host: str, username: str, password: str) -> dict:
        """chmod -R 755 OFS_CRR_PACK (owned by oracle:oinstall so the installer can write its logs/conf)."""
        cmd = f"chown -R oracle:oinstall {self.CRR_KIT_DIR} && chmod -R 755 {self.CRR_KIT_DIR}"
        result = await self.ssh_service.execute_command(host, username, password, cmd, get_pty=True)
        if not result.get("success"):
            return {"success": False, "logs": [], "error": result.get("stderr") or "Failed to set CRR permissions"}
        return {"success": True, "logs": ["[OK] chmod -R 755 applied on OFS_CRR_PACK (owner oracle:oinstall)"]}

    def _patch_ofs_crr_schema_in_content(self, content: str, **kw) -> str:
        """Patch OFS_CRR_SCHEMA_IN.xml. Same rules as SANC; autoextend only if provided; no DIRECTORY element.

        Also makes sure <IS_TCPS> is present (the installer's XSD requires it right before JDBC_URL;
        the kit's file ships without it) and sets SETUPINFO PREFIX_SCHEMA_NAME.
        """
        out = self._patch_ofs_sanc_schema_in_content(
            content,
            sanc_schema_jdbc_host=kw.get("crr_schema_jdbc_host"),
            sanc_schema_jdbc_port=kw.get("crr_schema_jdbc_port"),
            sanc_schema_jdbc_service=kw.get("crr_schema_jdbc_service"),
            sanc_schema_host=kw.get("crr_schema_host"),
            sanc_schema_setup_env=kw.get("crr_schema_setup_env"),
            sanc_schema_apply_same_for_all=kw.get("crr_schema_apply_same_for_all"),
            sanc_schema_default_password=kw.get("crr_schema_default_password"),
            sanc_schema_datafile_dir=kw.get("crr_schema_datafile_dir") or None,
            sanc_schema_tablespace_autoextend=kw.get("crr_schema_tablespace_autoextend") or None,
            sanc_schema_external_directory_value=None,
            sanc_schema_config_schema_name=kw.get("crr_schema_config_schema_name"),
            sanc_schema_atomic_schema_name=kw.get("crr_schema_atomic_schema_name"),
        )
        is_tcps = str(kw.get("crr_schema_is_tcps") or "FALSE").strip().upper()
        if is_tcps not in ("TRUE", "FALSE"):
            is_tcps = "FALSE"
        if "<IS_TCPS>" in out:
            out = re.sub(r"<IS_TCPS>.*?</IS_TCPS>", f"<IS_TCPS>{is_tcps}</IS_TCPS>", out, count=1, flags=re.DOTALL)
        else:
            out = re.sub(
                r"(<APP_PACK_ID>.*?</APP_PACK_ID>)",
                lambda m: m.group(1) + f"\n\t<IS_TCPS>{is_tcps}</IS_TCPS>",
                out, count=1, flags=re.DOTALL,
            )
        prefix = kw.get("crr_schema_prefix_schema_name")
        if prefix:
            out = re.sub(
                r'(<SETUPINFO\b[^>]*\bPREFIX_SCHEMA_NAME=")[^"]*(")',
                lambda m: f"{m.group(1)}{prefix}{m.group(2)}",
                out,
            )
        return out

    async def _patch_crr_repo_file(
        self,
        host: str,
        username: str,
        password: str,
        *,
        repo_dir: str,
        repo_name: str,
        kit_rel: str,
        patch_fn: Callable[[str], tuple],
        label: str,
    ) -> dict:
        """Patch one CRR config file kept in <repo>/CRR_PACK/<repo_name>.

        If the repo does not have it yet it is seeded from the extracted kit first,
        so the pushed copy becomes the source of truth for later runs.
        """
        logs: list[str] = []
        repo_path = f"{repo_dir}/{self.CRR_REPO_FOLDER}/{repo_name}"
        kit_path = f"{self.CRR_KIT_DIR}/{kit_rel}"
        seeded = False
        exists = await self.ssh_service.execute_command(
            host, username, password, f"test -f {shell_escape(repo_path)} && echo FOUND"
        )
        if not (exists.get("success") and "FOUND" in (exists.get("stdout") or "")):
            seed = await self.ssh_service.execute_command(
                host, username, password,
                f"mkdir -p {shell_escape(repo_dir + '/' + self.CRR_REPO_FOLDER)} && cp -f {shell_escape(kit_path)} {shell_escape(repo_path)}",
                get_pty=True,
            )
            if not seed.get("success"):
                return {"success": False, "logs": logs, "error": f"{label} not in repo and kit copy failed: {kit_path}"}
            seeded = True
            logs.append(f"[INFO] {label} not in repo - seeded from kit into {self.CRR_REPO_FOLDER}/{repo_name}")

        read = await self._read_remote_file(host, username, password, repo_path)
        if not read.get("success"):
            return {"success": False, "logs": logs, "error": read.get("error")}
        original = read.get("content", "")
        patched, warnings = patch_fn(original)
        logs.extend(warnings)
        changed = patched != original
        if changed:
            ts = time.strftime("%Y%m%d_%H%M%S")
            await self.ssh_service.execute_command(host, username, password, f"cp -f {repo_path} {repo_path}.backup.{ts}", get_pty=True)
            write = await self._write_remote_file(host, username, password, repo_path, patched)
            if not write.get("success"):
                return {"success": False, "logs": logs, "error": write.get("error")}
            logs.append(f"[OK] Updated {label} in repo")
        else:
            logs.append(f"[INFO] No changes needed for {label}")
        return {"success": True, "logs": logs, "changed": changed or seeded, "repo_path": repo_path, "kit_path": kit_path}

    async def apply_crr_config_files_from_repo(
        self,
        host: str,
        username: str,
        password: str,
        *,
        crr_schema: Optional[dict] = None,
        rr_upload_model: Optional[str] = None,
        aai_updates: Optional[dict] = None,
    ) -> dict:
        """Patch CRR config files in the git repo with UI values, copy them into the kit, push to git."""
        logs: list[str] = []
        repo_dir = Config.REPO_DIR
        kit_dir = self.CRR_KIT_DIR
        safe_dir_cfg = f"-c safe.directory={repo_dir}"
        git_auth_setup = self._git_auth_setup_cmd()
        fast_config_apply = str(Config.FAST_CONFIG_APPLY).strip().lower() in {"1", "true", "yes", "y"}
        ensure_kit_root_cmd = self._ensure_oracle_owned_dir_cmd(self.CRR_KIT_ROOT)

        if fast_config_apply:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && {git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then echo 'REPO_READY_FAST'; "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        else:
            cmd_prepare_repo = (
                f"{ensure_kit_root_cmd} && {git_auth_setup}"
                f"if [ -d {repo_dir}/.git ]; then cd {repo_dir} && "
                f"(git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags || "
                f"(git config --global --add safe.directory {repo_dir} && git -c http.sslVerify=false -c protocol.version=2 {safe_dir_cfg} pull --ff-only --no-tags)); "
                f"else git -c http.sslVerify=false -c protocol.version=2 clone --depth 1 --single-branch --no-tags {Config.REPO_URL} {repo_dir}; fi"
            )
        result = await self.ssh_service.execute_command(host, username, password, cmd_prepare_repo, timeout=1800, get_pty=True)
        if not result.get("success"):
            if result.get("stdout"):
                logs.append(result["stdout"])
            if result.get("stderr"):
                logs.append(result["stderr"])
            return {"success": False, "logs": logs, "error": result.get("stderr") or "Failed to prepare CRR installer repo"}
        logs.append("[OK] Repository ready for CRR configs")

        check_kit = await self.ssh_service.execute_command(host, username, password, f"test -d {kit_dir}")
        if not check_kit["success"]:
            return {"success": False, "logs": logs, "error": f"CRR installer kit not found: {kit_dir}"}

        schema_kw = crr_schema or {}
        aai_updates = aai_updates or {}
        file_specs = [
            ("OFS_CRR_SCHEMA_IN.xml", "schema_creator/conf/OFS_CRR_SCHEMA_IN.xml", "OFS_CRR_SCHEMA_IN.xml",
             lambda c: (self._patch_ofs_crr_schema_in_content(c, **schema_kw), [])),
            ("OFSAAI_InstallConfig.xml", "OFS_AAI/conf/OFSAAI_InstallConfig.xml", "CRR OFSAAI_InstallConfig.xml",
             lambda c: self._patch_ofsaai_install_config_content(c, updates=aai_updates)),
            ("default.properties_RRS", "OFS_RRS/conf/default.properties", "CRR default.properties (RR_UPLOAD_MODEL)",
             lambda c: (self._patch_ecm_default_properties_content(c, updates={"RR_UPLOAD_MODEL": rr_upload_model}), [])),
        ]
        changed_specs: list[str] = []
        summary: list[str] = []
        for repo_name, kit_rel, label, fn in file_specs:
            r = await self._patch_crr_repo_file(
                host, username, password, repo_dir=repo_dir, repo_name=repo_name,
                kit_rel=kit_rel, patch_fn=fn, label=label,
            )
            logs.extend(r.get("logs", []))
            if not r.get("success"):
                return {"success": False, "logs": logs, "error": r.get("error")}
            if r.get("changed"):
                changed_specs.append(f"{self.CRR_REPO_FOLDER}/{repo_name}")
            summary.append(f"{repo_name}={'UPDATED' if r.get('changed') else 'UNCHANGED'}")

            dest_path = r["kit_path"]
            await self.ssh_service.execute_command(
                host, username, password,
                f"if [ -f {dest_path} ]; then cp -f {dest_path} {dest_path}.backup.$(date +%Y%m%d_%H%M%S); fi",
                get_pty=True,
            )
            copy_result = await self.ssh_service.execute_command(
                host, username, password,
                f"mkdir -p $(dirname {dest_path}) && cp -f {r['repo_path']} {dest_path} && "
                f"chown oracle:oinstall {dest_path} && chmod 755 {dest_path}",
                get_pty=True,
            )
            if not copy_result["success"]:
                return {"success": False, "logs": logs,
                        "error": copy_result.get("stderr") or f"Failed to copy CRR {repo_name} to kit"}
            logs.append(f"[OK] Updated CRR kit file: {dest_path}")

        logs.append("[INFO] CRR UI sync summary: " + ", ".join(summary))
        await self.ssh_service.execute_command(
            host, username, password, f"chown -R oracle:oinstall {kit_dir} && chmod -R 755 {kit_dir}", get_pty=True
        )
        if changed_specs:
            push_result = await self._commit_and_push_repo_changes(
                host, username, password, repo_dir=repo_dir,
                commit_message="Update CRR installer configs from UI inputs",
                pathspecs=sorted(changed_specs),
            )
            logs.extend(push_result.get("logs", []))
        else:
            logs.append("[INFO] CRR config push skipped: no repo config files changed")
        return {"success": True, "logs": logs}

    async def run_crr_excel_mapping_backup(
        self,
        host: str,
        username: str,
        password: str,
        *,
        config_schema: str,
        schema_password: str,
        db_host: str,
        db_port: int,
        db_service: str,
    ) -> dict:
        """CRR step: in the CONFIG schema, CREATE TABLE EXCEL_MAPPING_MASTER_BKP AS SELECT * FROM EXCEL_MAPPING_MASTER."""
        for label, value in (("CONFIG schema", config_schema), ("schema password", schema_password),
                             ("DB host", db_host), ("DB service", db_service)):
            if not str(value or "").strip():
                return {"success": False, "logs": [], "error": f"{label} is required for the EXCEL_MAPPING_MASTER backup"}
        if '"' in schema_password:
            return {"success": False, "logs": [], "error": "Schema password must not contain a double quote"}
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]*", config_schema.strip()):
            return {"success": False, "logs": [], "error": f"CONFIG schema '{config_schema}' is not a valid Oracle name"}

        connect = f'{config_schema.strip()}/"{schema_password}"@//{db_host.strip()}:{int(db_port)}/{db_service.strip()}'
        sql_script = f"""#!/bin/bash
source /home/oracle/.profile >/dev/null 2>&1
sqlplus -s /nolog <<'EOSQL'
whenever sqlerror continue
set heading off feedback on define off sqlblanklines on
connect {connect}
select 'CRR_LOGIN_OK' from dual;
CREATE TABLE EXCEL_MAPPING_MASTER_BKP AS SELECT * FROM EXCEL_MAPPING_MASTER
/
COMMIT
/
select 'CRR_ROWS=' || count(*) from EXCEL_MAPPING_MASTER_BKP;
select 'CRR_STEP_DONE' from dual;
exit
EOSQL
"""
        path = "/tmp/ofsaa_crr_excel_mapping_bkp.sh"
        write_cmd = (
            f"umask 077; cat > {path} << 'EOFSCRIPT'\n{sql_script}EOFSCRIPT\n"
            f"chmod 700 {path}; id oracle >/dev/null 2>&1 && chown oracle {path}"
        )
        run_cmd = f"bash {path}" if username == "oracle" else f"su - oracle -c 'bash {path}'"
        try:
            await self.ssh_service.execute_command(host, username, password, write_cmd, timeout=60)
            result = await self.ssh_service.execute_command(host, username, password, run_cmd, timeout=600)
        except Exception as exc:
            return {"success": False, "logs": [], "error": f"EXCEL_MAPPING_MASTER backup failed: {type(exc).__name__}: {exc}"}
        finally:
            try:
                await self.ssh_service.execute_command(host, username, password, f"rm -f {path}", timeout=60)
            except Exception:
                pass

        out = (result.get("stdout") or "") + "\n" + (result.get("stderr") or "")
        ora = re.findall(r"ORA-\d+[^\n]*", out)
        if "CRR_LOGIN_OK" not in out:
            return {"success": False, "logs": [],
                    "error": f"Login as {config_schema} failed: {ora[0] if ora else out.strip()[-200:]}"}
        if "ORA-00955" in out:
            return {"success": True, "logs": [f"[WARN] EXCEL_MAPPING_MASTER_BKP already exists in {config_schema} - keeping it"]}
        if "ORA-00942" in out:
            return {"success": False, "logs": [], "error": f"EXCEL_MAPPING_MASTER not found in {config_schema} (ORA-00942)"}
        if "CRR_STEP_DONE" not in out or ora:
            return {"success": False, "logs": [],
                    "error": f"EXCEL_MAPPING_MASTER backup failed: {ora[0] if ora else out.strip()[-300:]}"}
        rows = re.search(r"CRR_ROWS=(\d+)", out)
        return {"success": True, "logs": [
            f"[OK] Created {config_schema}.EXCEL_MAPPING_MASTER_BKP ({rows.group(1) if rows else '?'} row(s)) and committed"
        ]}

    async def run_crr_osc_schema_creator(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Run CRR schema creator osc.sh."""
        osc_path = "/u01/Installation_Kit/CRR_PACK_INSTALLATION_KIT/OFS_CRR_PACK/schema_creator/bin/osc.sh"

        check = await self.ssh_service.execute_command(host, username, password, f"test -x {osc_path}")
        if not check.get("success"):
            return {"success": False, "logs": [], "error": "CRR osc.sh not found or not executable"}

        schema_creator_dir = os.path.dirname(os.path.dirname(osc_path))
        pack_root_dir = os.path.dirname(schema_creator_dir)

        verinfo_preflight_cmd = (
            f"pack_root={shell_escape(pack_root_dir)}; "
            "patched=0; "
            "found=0; "
            "while IFS= read -r vf; do "
            "  found=1; "
            "  if grep -Eq '^[[:space:]]*Linux_VERSION' \"$vf\"; then "
            "    sed -i -E 's/^[[:space:]]*Linux_VERSION.*$/Linux_VERSION=7,8,9/' \"$vf\"; "
            "  else "
            "    echo 'Linux_VERSION=7,8,9' >> \"$vf\"; "
            "  fi; "
            "  patched=$((patched+1)); "
            "  echo \"[INFO] VerInfo patched: $vf\"; "
            "done < <(find \"$pack_root\" -type f -name 'VerInfo.txt' 2>/dev/null); "
            "if [ \"$found\" -eq 0 ]; then "
            "  echo '[WARN] VerInfo.txt not found under OFS_CRR_PACK'; "
            "else "
            "  echo \"[INFO] VerInfo files patched count: $patched\"; "
            "fi"
        )

        osc_run_cmd = f"cd $(dirname {osc_path}) && (./osc.sh -s || ./osc.sh -S)"
        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"{verinfo_preflight_cmd}; "
            f"script -q -c {shell_escape(osc_run_cmd)} /dev/null"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}"

        captured_lines: list[str] = []
        pending = ""

        async def _crr_osc_output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return

            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending = parts[-1]

            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=_crr_osc_output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=3600,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        fatal_runtime_patterns = [
            re.compile(r"Exception in thread \"main\"", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
            re.compile(r"\bSP2-0306\b", re.IGNORECASE),
            re.compile(r"\bSP2-0157\b", re.IGNORECASE),
            re.compile(r"\bORA-01017\b", re.IGNORECASE),
            re.compile(r"\bFAIL\b", re.IGNORECASE),
            re.compile(r"ERROR while applying", re.IGNORECASE),
        ]
        runtime_fatal_lines = [
            line for line in captured_lines if any(p.search(line) for p in fatal_runtime_patterns)
        ]
        if runtime_fatal_lines:
            logs = ["[ERROR] CRR osc.sh runtime output contains fatal errors:"] + [
                f"[OSCOUT] {line}" for line in runtime_fatal_lines[:20]
            ]
            return {"success": False, "logs": logs, "error": "CRR osc.sh runtime output contains fatal errors"}

        logs_dir = f"{schema_creator_dir}/logs"
        latest_log_cmd = (
            f"log_file=$(ls -1t {logs_dir}/* 2>/dev/null | head -n 1); "
            "if [ -z \"$log_file\" ]; then echo 'LOG_NOT_FOUND'; exit 0; fi; "
            "echo $log_file"
        )
        latest_log_result = await self.ssh_service.execute_command(host, username, password, latest_log_cmd)
        latest_log = (latest_log_result.get("stdout") or "").splitlines()[0].strip() if latest_log_result.get("stdout") else ""

        if not latest_log or latest_log == "LOG_NOT_FOUND":
            return {
                "success": False,
                "logs": ["[ERROR] CRR osc.sh completed but schema_creator log file was not found"],
                "error": "CRR schema_creator log file not found",
            }

        grep_cmd = f"grep -Ein 'ERROR|FAIL' {shell_escape(latest_log)} || true"
        grep_result = await self.ssh_service.execute_command(host, username, password, grep_cmd)
        matches = [line.strip() for line in (grep_result.get("stdout") or "").splitlines() if line.strip()]

        schema_exists_pattern = re.compile(r"(already\s+exist|already\s+exists|ora-00955|name is already used)", re.IGNORECASE)
        schema_exists_lines = [line for line in matches if schema_exists_pattern.search(line)]
        fatal_lines = [line for line in matches if line not in schema_exists_lines]

        if schema_exists_lines:
            logs = [f"[INFO] Checked CRR log: {latest_log}"]
            logs.append("[WARN] CRR schema already exists. Skipping schema creation and moving to next step.")
            logs.extend([f"[OSCLOG] {line}" for line in schema_exists_lines])
            if fatal_lines:
                logs.extend([f"[OSCLOG] {line}" for line in fatal_lines])
                return {"success": False, "logs": logs, "error": "CRR osc.sh log contains non-skippable ERROR/FAIL"}
            return {"success": True, "logs": logs}

        if fatal_lines:
            logs = [
                f"[ERROR] CRR osc.sh log contains ERROR/FAIL in {latest_log}:"
            ] + [f"[OSCLOG] {line}" for line in fatal_lines]
            return {"success": False, "logs": logs, "error": "CRR osc.sh log contains ERROR/FAIL"}

        if not result.get("success"):
            return {
                "success": False,
                "logs": [f"[INFO] Checked CRR log: {latest_log}"],
                "error": "CRR osc.sh failed",
            }

        return {"success": True, "logs": [f"[INFO] Checked CRR log: {latest_log}", "[OK] No Error, CRR osc.sh SUCCESS"]}

    async def run_crr_setup_silent(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Run CRR setup.sh SILENT.

        This is the pack installer OFS_CRR_PACK/bin/setup.sh (same place as the BD/ECM/SANC kits).
        OFS_RRS/bin/setup.sh is an internal script the pack installer calls with "WP"; it exits 23
        immediately when given anything else, so it must not be run directly.
        """
        setup_path = "/u01/Installation_Kit/CRR_PACK_INSTALLATION_KIT/OFS_CRR_PACK/bin/setup.sh"

        check = await self.ssh_service.execute_command(host, username, password, f"test -x {setup_path}")
        if not check.get("success"):
            return {"success": False, "logs": [], "error": "CRR setup.sh not found or not executable"}

        inner_cmd = (
            "source /home/oracle/.profile >/dev/null 2>&1; "
            f"cd $(dirname {setup_path}) && "
            "./setup.sh SILENT"
        )
        if username == "oracle":
            command = f"bash -lc {shell_escape(inner_cmd)}"
        else:
            command = f"su - oracle -c {shell_escape('bash -lc ' + shell_escape(inner_cmd))}"

        captured_lines: list[str] = []
        pending_buf = ""

        async def _crr_setup_output_collector(text: str) -> None:
            nonlocal pending_buf
            if not text:
                return
            pending_buf += text.replace("\r", "\n")
            parts = pending_buf.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
            pending_buf = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            command,
            on_output_callback=_crr_setup_output_collector,
            on_prompt_callback=on_prompt_callback,
            timeout=36000,
        )
        tail = pending_buf.strip()
        if tail:
            captured_lines.append(tail)

        # The CRR pack installer writes Pack_Log.log; other packs write Pack_Install.log. Use whichever is newest.
        pack_log_dir = "/u01/Installation_Kit/CRR_PACK_INSTALLATION_KIT/OFS_CRR_PACK/logs"
        pack_log_path = f"{pack_log_dir}/Pack_Install.log or Pack_Log.log"
        summary_cmd = (
            f"log=$(ls -1t {pack_log_dir}/Pack_Install.log {pack_log_dir}/Pack_Log.log 2>/dev/null | head -n 1); "
            "if [ -n \"$log\" ] && [ -f \"$log\" ]; then "
            "tail -80 \"$log\"; "
            "else "
            "echo \"FILE_NOT_FOUND\"; "
            "fi"
        )
        summary_result = await self.ssh_service.execute_command(host, username, password, summary_cmd)
        summary_out = (summary_result.get("stdout") or "").strip()

        summary_logs: list[str] = []
        if not summary_out or summary_out == "FILE_NOT_FOUND":
            summary_logs.append(f"[WARN] CRR Pack_Install.log not found at: {pack_log_path}")
        else:
            summary_logs = ["", f"--- CRR Pack_Install.log ({pack_log_path}) ---"] + summary_out.splitlines()
        setup_fatal_patterns = [
            re.compile(r"Installation terminated", re.IGNORECASE),
            re.compile(r"Pre-?Check failed", re.IGNORECASE),
            re.compile(r"APP Pre-?Check failed", re.IGNORECASE),
            re.compile(r"Installation\s+failed", re.IGNORECASE),
            re.compile(r"Exception in thread", re.IGNORECASE),
            re.compile(r"NoClassDefFoundError", re.IGNORECASE),
            re.compile(r"ClassNotFoundException", re.IGNORECASE),
        ]
        fatal_output_lines = [
            line for line in captured_lines if any(p.search(line) for p in setup_fatal_patterns)
        ]
        if not result.get("success") or fatal_output_lines:
            error_detail = "CRR setup.sh SILENT failed"
            if fatal_output_lines:
                error_detail = f"CRR setup.sh SILENT application failure detected: {fatal_output_lines[0][:120]}"
            error_logs: list[str] = []
            if fatal_output_lines:
                error_logs = ["[ERROR] CRR setup.sh output contains fatal errors:"] + [
                    f"[SETUP] {line}" for line in fatal_output_lines[:10]
                ]
            return {"success": False, "logs": error_logs + summary_logs, "error": error_detail}

        logs = [f"[OK] CRR setup.sh SILENT completed from {setup_path}"] + summary_logs
        return {"success": True, "logs": logs}


    # ============== DATABASE PRIVILEGES ==============

    @staticmethod
    def _sys_sqlplus_login(
        db_sys_password: str,
        db_jdbc_host: str,
        db_jdbc_port: int,
        db_jdbc_service: str,
    ) -> str:
        """Build a SYS SYSDBA login string that works in the target environment.

        Verified working format:
            sys/"<password>"@//<host>:<port>/<service> as sysdba

        - Double quotes protect special characters in the password.
        - The leading // forces EZConnect instead of TNS alias resolution
          (avoids ORA-12154).
        """
        escaped_password = str(db_sys_password).replace("\\", "\\\\").replace('"', '\\"')
        clean_host = str(db_jdbc_host).strip()
        clean_service = str(db_jdbc_service).strip()
        return (
            f'sys/"{escaped_password}"@//{clean_host}:{db_jdbc_port}/{clean_service} as sysdba'
        )

    async def grant_database_privileges(
        self,
        host: str,
        username: str,
        password: str,
        db_sys_password: str,
        db_jdbc_host: str,
        db_jdbc_port: int,
        db_jdbc_service: str,
        config_schema_name: str,
        atomic_schema_name: str,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """
        Grant database privileges to ATOMIC and CONFIG schema users via SQL scripts from Git.
        
        Fetches SQL files from Git repo:
        - ofsaa_auto_installation/configuration/privileges_atomic_user.sql
        - ofsaa_auto_installation/configuration/privileges_config_user.sql
        
        Executes via: sqlplus "sys/<password>@<host>:<port>/<service> as sysdba"
        """
        logs: list[str] = []
        repo_dir = Config.REPO_DIR
        config_dir = f"{repo_dir}/configuration"

        # Normalize UI values: a trailing space in the host breaks EZConnect.
        db_jdbc_host = (db_jdbc_host or "").strip()
        db_jdbc_service = (db_jdbc_service or "").strip()

        connect_display = (
            f"sys/****@//{db_jdbc_host}:{db_jdbc_port}/{db_jdbc_service} as sysdba"
        )
        connect_msg = f"[FICHOME] DB connect: {connect_display}"
        logs.append(connect_msg)
        await self._call_output_callback(on_output_callback, connect_msg)

        # STEP 1-pre: Unlock Oracle accounts (ORA-28000 prevention)
        await self._call_subtask_callback(
            on_subtask_callback,
            "[FICHOME] : Unlocking Oracle schema accounts"
        )
        unlock_sql = (
            f"ALTER USER {atomic_schema_name} ACCOUNT UNLOCK;\n"
            f"ALTER USER {config_schema_name} ACCOUNT UNLOCK;\n"
            "EXIT;\n"
        )
        sqlplus_login_unlock = self._sys_sqlplus_login(
            db_sys_password, db_jdbc_host, db_jdbc_port, db_jdbc_service
        )
        unlock_cmd = (
            f"source /home/oracle/.profile >/dev/null 2>&1; "
            f"sqlplus {shell_escape(sqlplus_login_unlock)} <<'EOUNLOCK'\n{unlock_sql}EOUNLOCK"
        )
        unlock_result = await self.ssh_service.execute_command(
            host, username, password, unlock_cmd, timeout=120, get_pty=True
        )
        unlock_stdout = (unlock_result.get("stdout") or "").strip()
        for line in unlock_stdout.splitlines():
            cleaned = line.strip()
            if cleaned:
                log_line = f"[FICHOME] UNLOCK: {cleaned}"
                logs.append(log_line)
                await self._call_output_callback(on_output_callback, log_line)
        if unlock_result.get("success"):
            ok_msg = f"[OK] Oracle accounts unlocked: {atomic_schema_name}, {config_schema_name}"
            logs.append(ok_msg)
            await self._call_output_callback(on_output_callback, ok_msg)
        else:
            warn_msg = f"[WARN] Account unlock may have had issues (continuing): {(unlock_result.get('stderr') or '')[:120]}"
            logs.append(warn_msg)
            await self._call_output_callback(on_output_callback, warn_msg)

        # STEP 1a: Grant ATOMIC user privileges
        await self._call_subtask_callback(
            on_subtask_callback,
            "[FICHOME] : Granting ATOMIC schema user privileges"
        )
        
        atomic_sql_file = f"{config_dir}/privileges_atomic_user.sql"
        atomic_result = await self._grant_user_privileges(
            host, username, password,
            db_sys_password=db_sys_password,
            db_jdbc_host=db_jdbc_host,
            db_jdbc_port=db_jdbc_port,
            db_jdbc_service=db_jdbc_service,
            schema_name=atomic_schema_name,
            sql_file_path=atomic_sql_file,
            user_type="ATOMIC",
            on_output_callback=on_output_callback,
        )
        logs.extend(atomic_result.get("logs", []))
        
        # STEP 1b: Grant CONFIG user privileges
        await self._call_subtask_callback(
            on_subtask_callback,
            "[FICHOME] : Granting CONFIG schema user privileges"
        )
        
        config_sql_file = f"{config_dir}/privileges_config_user.sql"
        config_result = await self._grant_user_privileges(
            host, username, password,
            db_sys_password=db_sys_password,
            db_jdbc_host=db_jdbc_host,
            db_jdbc_port=db_jdbc_port,
            db_jdbc_service=db_jdbc_service,
            schema_name=config_schema_name,
            sql_file_path=config_sql_file,
            user_type="CONFIG",
            on_output_callback=on_output_callback,
        )
        logs.extend(config_result.get("logs", []))
        
        # Non-blocking: Log warnings but don't fail deployment
        return {"success": True, "logs": logs}

    async def _grant_user_privileges(
        self,
        host: str,
        username: str,
        password: str,
        db_sys_password: str,
        db_jdbc_host: str,
        db_jdbc_port: int,
        db_jdbc_service: str,
        schema_name: str,
        sql_file_path: str,
        user_type: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """
        Execute privilege grant SQL script for a specific schema user.
        
        Reads SQL file from Git, replaces {SCHEMA_NAME} placeholder, executes via sqlplus.
        """
        logs: list[str] = []
        
        # Check if SQL file exists
        check_cmd = f"test -f {sql_file_path}"
        check_result = await self.ssh_service.execute_command(host, username, password, check_cmd)
        
        if not check_result.get("success"):
            logs.append(f"[WARN] {user_type} privileges SQL file not found: {sql_file_path}")
            return {"success": True, "logs": logs}
        
        # Read SQL file content
        read_cmd = f"cat {sql_file_path}"
        read_result = await self.ssh_service.execute_command(host, username, password, read_cmd)
        sql_content = (read_result.get("stdout") or "").strip()
        
        if not sql_content:
            logs.append(f"[WARN] {user_type} privileges SQL file is empty: {sql_file_path}")
            return {"success": True, "logs": logs}
        
        # Replace schema name placeholders (multiple formats)
        # 1. Our custom placeholders
        sql_content = sql_content.replace("{SCHEMA_NAME}", schema_name)
        sql_content = sql_content.replace("${SCHEMA_NAME}", schema_name)
        # 2. SQL*Plus substitution variables: ACCEPT <var> / &<var>
        #    Remove ACCEPT lines (they prompt for input which doesn't work in heredoc)
        import re
        sql_content = re.sub(r'(?i)^ACCEPT\s+\w+\s+.*$', '', sql_content, flags=re.MULTILINE)
        #    Replace all common SQL*Plus variable patterns with actual schema name
        #    Handles: &database_username, &username, &schema_name (with optional & doubling and trailing dot)
        sql_content = re.sub(r'&&?database_username\.?', schema_name, sql_content, flags=re.IGNORECASE)
        sql_content = re.sub(r'&&?username\.?', schema_name, sql_content, flags=re.IGNORECASE)
        sql_content = re.sub(r'&&?schema_name\.?', schema_name, sql_content, flags=re.IGNORECASE)
        
        # Build sqlplus connection string
        sqlplus_login = self._sys_sqlplus_login(
            db_sys_password, db_jdbc_host, db_jdbc_port, db_jdbc_service
        )
        
        # Execute SQL via sqlplus heredoc (source oracle profile for sqlplus in PATH)
        sql_body = sql_content + "\nEXIT;\n"
        sqlplus_cmd = f"source /home/oracle/.profile >/dev/null 2>&1; sqlplus {shell_escape(sqlplus_login)} <<'EOGRANT'\n{sql_body}EOGRANT"
        
        msg = f"[FICHOME] Executing {user_type} privileges SQL for schema: {schema_name}"
        logs.append(msg)
        await self._call_output_callback(on_output_callback, msg)
        
        result = await self.ssh_service.execute_command(
            host, username, password, sqlplus_cmd, timeout=300, get_pty=True
        )
        
        stdout = (result.get("stdout") or "").strip()
        stderr = (result.get("stderr") or "").strip()
        
        # Stream full sqlplus output to UI
        if stdout:
            for line in stdout.splitlines():
                cleaned = line.strip()
                if cleaned:
                    log_line = f"[FICHOME] {user_type}: {cleaned}"
                    logs.append(log_line)
                    await self._call_output_callback(on_output_callback, log_line)
        
        if not result.get("success"):
            warn_msg = f"[WARN] {user_type} privileges grant had issues: {stderr}"
            logs.append(warn_msg)
            await self._call_output_callback(on_output_callback, warn_msg)
        else:
            ok_msg = f"[OK] {user_type} schema user privileges granted: {schema_name}"
            logs.append(ok_msg)
            await self._call_output_callback(on_output_callback, ok_msg)
        
        return {"success": True, "logs": logs}

    # ============== OFSAA SCRIPTS ==============

    # One FICServer only: startofsaa.sh starts a new JVM even when one is already running, and
    # the extra one cannot bind the port and just sits there (it also upsets the agent restart).
    # Use ps, not pgrep -f: the real FICServer command line is so long that pgrep never sees the class name.
    _FICSERVER_LIST = (
        "ps -eo pid=,args= | grep -E 'com[.]iflex[.]fic[.]ficserver[.][F]ICServer( |$)' | awk '{print $1}'"
    )  # [F] keeps grep off its own command line

    @classmethod
    def _single_ficserver_command(cls) -> str:
        lst = cls._FICSERVER_LIST
        return (
            'SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo -n"; '
            "for i in 1 2 3 4 5 6 7 8 9 10 11 12; do "
            f"all=$({lst}); n=$(echo $all | wc -w); "
            '[ "$n" -le 1 ] && { echo "count=$n"; exit 0; }; '
            'keep=""; for p in $all; do ss -ltnp 2>/dev/null | grep -q "pid=$p," && keep="$keep $p"; done; '
            'if [ -n "$keep" ]; then '
            'for p in $all; do case " $keep " in *" $p "*) ;; *) '
            '$SUDO kill -15 $p; sleep 3; kill -0 $p 2>/dev/null && $SUDO kill -9 $p; echo "stopped=$p";; esac; done; '
            f"echo \"count=$({lst} | wc -l) kept=$keep\"; exit 0; fi; "
            "sleep 5; done; echo no-listener"
        )

    async def ensure_single_ficserver(self, host: str, username: str, password: str) -> dict:
        """Stop duplicate FICServer JVMs that hold no port, keeping the one that is listening."""
        logs: list[str] = []
        try:
            result = await self.ssh_service.execute_command(
                host, username, password, self._single_ficserver_command()
            )
        except Exception as exc:
            logs.append(f"[WARN] FICServer duplicate check skipped: {exc}")
            return {"success": True, "logs": logs, "stopped": []}
        out = (result.get("stdout") or "").strip()
        stopped = [line.split("=", 1)[1] for line in out.splitlines() if line.startswith("stopped=")]
        if stopped:
            logs.append(f"[OK] Stopped duplicate FICServer process(es): {', '.join(stopped)}; one FICServer remains")
        elif "no-listener" in out:
            logs.append("[WARN] FICServer is not listening yet; duplicate check could not tell the processes apart")
        elif not result.get("success"):
            logs.append(f"[WARN] FICServer duplicate check failed: {result.get('stderr') or out}")
        else:
            logs.append("[OK] Exactly one FICServer is running")
        return {"success": True, "logs": logs, "stopped": stopped}

    async def run_startofsaa_script(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """
        Copy and execute startofsaa.sh from Git repo as oracle user.
        
        Fetches: ofsaa_auto_installation/configuration/startofsaa.sh
        Copies to: /u01/startofsaa.sh
        Executes as: oracle user
        Streams: Full output to WebSocket
        """
        logs: list[str] = []
        repo_dir = Config.REPO_DIR
        source_script = f"{repo_dir}/configuration/startofsaa.sh"
        dest_script = "/u01/startofsaa.sh"
        
        await self._call_subtask_callback(on_subtask_callback, "[FICHOME] Running startofsaa.sh")
        
        try:
            # Check if source script exists
            check_cmd = f"test -f {source_script}"
            check_result = await self.ssh_service.execute_command(host, username, password, check_cmd)
            
            if not check_result.get("success"):
                error_msg = f"startofsaa.sh not found in Git repo: {source_script}"
                logs.append(f"[ERROR] {error_msg}")
                return {"success": False, "logs": logs, "error": error_msg}
            
            # Copy script to /u01
            copy_cmd = f"cp {source_script} {dest_script} && chmod 755 {dest_script}"
            copy_result = await self.ssh_service.execute_command(host, username, password, copy_cmd)
            
            if not copy_result.get("success"):
                error_msg = f"Failed to copy startofsaa.sh to /u01"
                logs.append(f"[ERROR] {error_msg}")
                return {"success": False, "logs": logs, "error": error_msg}
            
            logs.append("[OK] startofsaa.sh copied to /u01")
            
            # Execute as oracle user (source profile first so $FIC_HOME is set)
            exec_cmd = f"sudo -u oracle bash -c 'source /home/oracle/.profile && bash {dest_script}'"
            
            def handle_output(line: str) -> None:
                logs.append(f"[FICHOME] {line}")
                if on_output_callback:
                    try:
                        result = on_output_callback(line)
                        if inspect.isawaitable(result):
                            asyncio.create_task(result)
                    except Exception:
                        pass
            
            exec_result = await self.ssh_service.execute_interactive_command(
                host, username, password, exec_cmd,
                on_output_callback=handle_output,
                timeout=600
            )
            
            if not exec_result.get("success"):
                error_msg = f"startofsaa.sh execution failed: {exec_result.get('stderr')}"
                logs.append(f"[ERROR] {error_msg}")
                return {"success": False, "logs": logs, "error": error_msg}
            
            logs.append("[OK] startofsaa.sh executed successfully")
            single = await self.ensure_single_ficserver(host, username, password)
            logs.extend(single.get("logs", []))
            return {"success": True, "logs": logs}
        
        except Exception as e:
            error_msg = f"startofsaa.sh execution failed: {str(e)}"
            logs.append(f"[ERROR] : {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}

    async def run_checkofsaa_script(
        self,
        host: str,
        username: str,
        password: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """
        Copy and execute checkofsaa.sh from Git repo as oracle user.
        
        Fetches: ofsaa_auto_installation/configuration/checkofsaa.sh
        Copies to: /u01/checkofsaa.sh
        Executes as: oracle user
        Streams: Full output to WebSocket
        """
        logs: list[str] = []
        repo_dir = Config.REPO_DIR
        source_script = f"{repo_dir}/configuration/checkofsaa.sh"
        dest_script = "/u01/checkofsaa.sh"
        
        await self._call_subtask_callback(on_subtask_callback, "[FICHOME] Running checkofsaa.sh")
        
        try:
            # Check if source script exists
            check_cmd = f"test -f {source_script}"
            check_result = await self.ssh_service.execute_command(host, username, password, check_cmd)
            
            if not check_result.get("success"):
                error_msg = f"checkofsaa.sh not found in Git repo: {source_script}"
                logs.append(f"[ERROR] {error_msg}")
                return {"success": False, "logs": logs, "error": error_msg}
            
            # Copy script to /u01
            copy_cmd = f"cp {source_script} {dest_script} && chmod 755 {dest_script}"
            copy_result = await self.ssh_service.execute_command(host, username, password, copy_cmd)
            
            if not copy_result.get("success"):
                error_msg = f"Failed to copy checkofsaa.sh to /u01"
                logs.append(f"[ERROR] {error_msg}")
                return {"success": False, "logs": logs, "error": error_msg}
            
            logs.append("[OK] checkofsaa.sh copied to /u01")
            
            # Execute as oracle user (source profile first so $FIC_HOME is set)
            exec_cmd = f"sudo -u oracle bash -c 'source /home/oracle/.profile && bash {dest_script}'"
            
            def handle_output(line: str) -> None:
                logs.append(f"[FICHOME] {line}")
                if on_output_callback:
                    try:
                        result = on_output_callback(line)
                        if inspect.isawaitable(result):
                            asyncio.create_task(result)
                    except Exception:
                        pass
            
            exec_result = await self.ssh_service.execute_interactive_command(
                host, username, password, exec_cmd,
                on_output_callback=handle_output,
                timeout=600
            )
            
            if not exec_result.get("success"):
                error_msg = f"checkofsaa.sh execution failed: {exec_result.get('stderr')}"
                logs.append(f"[ERROR] {error_msg}")
                return {"success": False, "logs": logs, "error": error_msg}
            
            logs.append("[OK] checkofsaa.sh executed successfully")
            return {"success": True, "logs": logs}
        
        except Exception as e:
            error_msg = f"checkofsaa.sh execution failed: {str(e)}"
            logs.append(f"[ERROR]  {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}

    # ============== EAR CREATION & EXPLODING ==============

    async def deploy_fichome(
        self,
        host: str,
        username: str,
        password: str,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        db_sys_password: Optional[str] = None,
        db_jdbc_host: Optional[str] = None,
        db_jdbc_port: int = 1521,
        db_jdbc_service: Optional[str] = None,
        config_schema_name: Optional[str] = None,
        atomic_schema_name: Optional[str] = None,
        weblogic_domain_home: Optional[str] = None,
        # STEP 5: WebLogic app deployment params
        deploy_app_enabled: bool = False,
        admin_url: Optional[str] = None,
        weblogic_username: Optional[str] = None,
        weblogic_password: Optional[str] = None,
        wl_home: Optional[str] = None,
        deploy_app_path: Optional[str] = None,
        deploy_app_target_server: Optional[str] = None,
    ) -> dict:
        """
        EAR Creation & Exploding: Build FICHOME.ear/war and create exploded deployment.
        
        Workflow:
        1. Grant database privileges to ATOMIC and CONFIG schema users
        2. Run single script (backup, ant.sh build, exploded EAR/WAR creation)
        3. Run startofsaa.sh from Git configuration
        4. Run checkofsaa.sh from Git configuration
        5. Deploy FICHOME.ear to WebLogic via WLST (optional)
        
        The script:
        - Takes timestamped backups of FICHOME.ear/war in ficweb
        - Builds with ant.sh
        - Deletes existing EAR_DIR in domain if present
        - Creates exploded EAR/WAR structure in domain applications
        """
        logs: list[str] = []
        
        if not weblogic_domain_home:
            return {"success": False, "logs": logs, "error": "weblogic_domain_home is required"}
        
        # Grant database privileges (non-blocking)
        if db_sys_password and config_schema_name and atomic_schema_name and db_jdbc_service:
            await self._call_subtask_callback(on_subtask_callback, "[FICHOME] Granting database privileges")
            
            privileges_result = await self.grant_database_privileges(
                host, username, password,
                db_sys_password=db_sys_password,
                db_jdbc_host=db_jdbc_host or host,
                db_jdbc_port=db_jdbc_port,
                db_jdbc_service=db_jdbc_service,
                config_schema_name=config_schema_name,
                atomic_schema_name=atomic_schema_name,
                on_subtask_callback=on_subtask_callback,
                on_output_callback=on_output_callback,
            )
            logs.extend(privileges_result.get("logs", []))
        else:
            logs.append("[INFO] Skipping database privileges (insufficient parameters)")
        
        # Run EAR creation & exploding script
        await self._call_subtask_callback(on_subtask_callback, "[FICHOME] Running EAR creation & exploding script")
        
        # Build the single deployment script that runs as oracle user
        deploy_script = f"""#!/bin/bash
set -e

FICWEB="/u01/OFSAA/FICHOME/ficweb"
DOMAIN="{weblogic_domain_home}"
APP_DIR="${{DOMAIN}}/applications"
EAR_DIR="${{APP_DIR}}/FICHOME.ear"
WAR_DIR="${{EAR_DIR}}/FICHOME.war"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

cd ${{FICWEB}}
[ -f FICHOME.ear ] && mv FICHOME.ear FICHOME.ear_bkp_${{TIMESTAMP}} && echo "Backed up FICHOME.ear -> FICHOME.ear_bkp_${{TIMESTAMP}}" || echo "No existing FICHOME.ear to backup"
[ -f FICHOME.war ] && mv FICHOME.war FICHOME.war_bkp_${{TIMESTAMP}} && echo "Backed up FICHOME.war -> FICHOME.war_bkp_${{TIMESTAMP}}" || echo "No existing FICHOME.war to backup"

echo "Building FICHOME with ant.sh"
source /home/oracle/.profile >/dev/null 2>&1 || true
./ant.sh
chmod -R 777 FICHOME.war FICHOME.ear

if [ -d "${{EAR_DIR}}" ]; then
    echo "Removing existing EAR directory: ${{EAR_DIR}}"
    rm -rf "${{EAR_DIR}}"
fi

mkdir -p ${{EAR_DIR}}
chmod -R 777 ${{APP_DIR}}

echo "Extracting EAR contents"
cp ${{FICWEB}}/FICHOME.ear ${{EAR_DIR}}/
cd ${{EAR_DIR}}
jar -xvf FICHOME.ear
rm -rf FICHOME.ear FICHOME.war

echo "Extracting WAR contents"
mkdir -p ${{WAR_DIR}}
cp ${{FICWEB}}/FICHOME.war ${{WAR_DIR}}/
cd ${{WAR_DIR}}
jar -xvf FICHOME.war
rm -f FICHOME.war

chmod -R 777 ${{EAR_DIR}}

echo "Exploded EAR/WAR deployment ready at: ${{EAR_DIR}}"
"""
        
        # Write script to remote, execute as oracle user
        script_path = "/tmp/fichome_deploy.sh"
        write_cmd = f"cat > {script_path} << 'EOFSCRIPT'\n{deploy_script}EOFSCRIPT\nchmod 755 {script_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            error_msg = f"Failed to write deployment script: {write_result.get('stderr')}"
            logs.append(f"[ERROR] {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}
        
        # Execute as oracle user with streaming output
        if username == "oracle":
            exec_cmd = f"bash {script_path}"
        else:
            exec_cmd = f"su - oracle -c 'bash {script_path}'"
        
        captured_lines: list[str] = []
        pending = ""
        
        async def deploy_output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
                    # Forward with STEP 2 prefix (matching steps 3/4 format)
                    prefixed = f"[FICHOME] {cleaned}"
                    logs.append(prefixed)
                    await self._call_output_callback(on_output_callback, prefixed)
            pending = parts[-1]
        
        deploy_result = await self.ssh_service.execute_interactive_command(
            host, username, password, exec_cmd,
            on_output_callback=deploy_output_collector,
            timeout=1200,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)
        
        # Cleanup script
        await self.ssh_service.execute_command(host, username, password, f"rm -f {script_path}")
        
        if not deploy_result.get("success"):
            error_detail = "EAR creation & exploding script failed"
            if captured_lines:
                error_detail = f"Deployment script failed: {captured_lines[-1][:120]}"
            logs.append(f"[ERROR] {error_detail}")
            return {"success": False, "logs": logs, "error": error_detail}
        
        logs.append("[OK] EAR creation & exploding completed successfully")

        # STEP 3: Run startofsaa.sh (BLOCKING)
        startofsaa_result = await self.run_startofsaa_script(
            host, username, password,
            on_output_callback=on_output_callback,
            on_subtask_callback=on_subtask_callback
        )
        logs.extend(startofsaa_result.get("logs", []))
        if not startofsaa_result.get("success"):
            return {
                "success": False,
                "logs": logs,
                "error": startofsaa_result.get("error") or "startofsaa.sh execution failed",
            }
        
        # STEP 4: Run checkofsaa.sh (BLOCKING)
        checkofsaa_result = await self.run_checkofsaa_script(
            host, username, password,
            on_output_callback=on_output_callback,
            on_subtask_callback=on_subtask_callback
        )
        logs.extend(checkofsaa_result.get("logs", []))
        if not checkofsaa_result.get("success"):
            return {
                "success": False,
                "logs": logs,
                "error": checkofsaa_result.get("error") or "checkofsaa.sh execution failed",
            }
        
        # Deploy FICHOME.ear to WebLogic via WLST (optional)
        if deploy_app_enabled and admin_url and weblogic_username and weblogic_password and deploy_app_path and deploy_app_target_server:
            app_deploy_result = await self.deploy_weblogic_application(
                host, username, password,
                admin_url=admin_url,
                weblogic_username=weblogic_username,
                weblogic_password=weblogic_password,
                wl_home=wl_home,
                app_path=deploy_app_path,
                target_server=deploy_app_target_server,
                on_output_callback=on_output_callback,
                on_subtask_callback=on_subtask_callback,
            )
            logs.extend(app_deploy_result.get("logs", []))
            if not app_deploy_result.get("success"):
                return {
                    "success": False,
                    "logs": logs,
                    "error": app_deploy_result.get("error") or "WebLogic application deployment failed",
                }
        logs.append("[OK] Deployment completed: All steps successful")
        return {"success": True, "logs": logs}

    # ============== WEBLOGIC APPLICATION DEPLOYMENT ==============

    async def deploy_weblogic_application(
        self,
        host: str,
        username: str,
        password: str,
        admin_url: str,
        weblogic_username: str,
        weblogic_password: str,
        app_path: str,
        target_server: str,
        wl_home: Optional[str] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """
        Deploy FICHOME.ear application to WebLogic server via WLST.
        
        Connects to WebLogic admin, undeploys existing app if present, then deploys new EAR.
        """
        logs: list[str] = []
        app_name = "FICHOME"

        await self._call_subtask_callback(on_subtask_callback, "[FICHOME] Deploying application to WebLogic")

        # Auto-discover WLST using find command: find /u01 -name wlst.sh | grep -i wlserver
        find_cmd = "find /u01 -name wlst.sh 2>/dev/null | grep -i wlserver | head -1"
        find_result = await self.ssh_service.execute_command(host, username, password, find_cmd, timeout=30)
        if not find_result.get("success"):
            error_msg = f"Failed to find WLST: {find_result.get('stderr')}"
            logs.append(f"[ERROR] {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}
        
        wlst_path = find_result.get("stdout", "").strip()
        if not wlst_path:
            error_msg = "WLST not found in /u01 (find /u01 -name wlst.sh returned no results)"
            logs.append(f"[ERROR] {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}
        
        logs.append(f"[INFO] WLST auto-discovered at: {wlst_path}")

        # Build WLST Python script
        wlst_script = f"""# WebLogic WLST Application Deployment Script
appName = '{app_name}'
appPath = '{app_path}'
targetServer = '{target_server}'

print('Connecting to WebLogic at {admin_url}...')
connect('{weblogic_username}', '{weblogic_password}', '{admin_url}')

edit()
startEdit()

# Check if the application is already deployed
apps = cmo.getAppDeployments()
appExists = False

for app in apps:
    if app.getName() == appName:
        appExists = True
        print('Existing deployment found: ' + appName)
        break

# Stop and undeploy if the application exists
if appExists:
    try:
        print('Stopping application: ' + appName)
        stopApplication(appName)
    except:
        print('Application may already be stopped.')

    print('Undeploying existing application: ' + appName)
    undeploy(appName, targets=targetServer)

# Deploy the new application
print('Deploying application: ' + appName)
deploy(
    appName=appName,
    path=appPath,
    targets=targetServer
)

save()
activate()

print('Application ' + appName + ' deployed successfully to ' + targetServer)

disconnect()
exit()
"""

        # Write WLST script to remote, then execute
        script_path = "/tmp/fichome_app_deploy.py"
        wrapper_script = f"""#!/bin/bash
set -e
cat > {script_path} << 'WLSTEOF'
{wlst_script}WLSTEOF

WLST="{wlst_path}"
echo "Executing WLST from: $WLST"
"$WLST" {script_path}
RET=$?
rm -f {script_path}
exit $RET
"""

        wrapper_path = "/tmp/fichome_app_deploy.sh"
        write_cmd = f"cat > {wrapper_path} << 'EOFSCRIPT'\n{wrapper_script}EOFSCRIPT\nchmod 755 {wrapper_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            error_msg = f"Failed to write WLST deployment script: {write_result.get('stderr')}"
            logs.append(f"[ERROR] {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}

        # Execute (as current SSH user, not oracle — WLST needs WebLogic env)
        exec_cmd = f"bash {wrapper_path}"

        captured_lines: list[str] = []
        pending = ""

        async def wlst_output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
                    prefixed = f"[FICHOME] {cleaned}"
                    logs.append(prefixed)
                    await self._call_output_callback(on_output_callback, prefixed)
            pending = parts[-1]

        deploy_result = await self.ssh_service.execute_interactive_command(
            host, username, password, exec_cmd,
            on_output_callback=wlst_output_collector,
            timeout=1800,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        # Cleanup
        await self.ssh_service.execute_command(host, username, password, f"rm -f {wrapper_path}")

        if not deploy_result.get("success"):
            error_detail = "WebLogic application deployment failed"
            if captured_lines:
                error_detail = f"WLST deployment failed: {captured_lines[-1][:120]}"
            logs.append(f"[ERROR] {error_detail}")
            return {"success": False, "logs": logs, "error": error_detail}

        logs.append("[OK] Application deployed to WebLogic successfully")
        return {"success": True, "logs": logs}

    # ============== BD PATCH UPGRADE ==============

    # WLST wait for redeploy/startApplication of the OFSAA app (FICHOME takes ~5.5 min;
    # WLST's default of 5 min is too short).
    _APP_DEPLOY_TIMEOUT_MS = 15 * 60 * 1000

    # Printed by every upgrade WLST script on success; absence means failure.
    _WLST_OK_MARKER = "UPGRADE_WLST_RESULT=OK"
    _WLST_FAIL_MARKER = "UPGRADE_WLST_RESULT=FAIL"

    @staticmethod
    def _wlst_str(value: Any) -> str:
        """Render a value as a safely quoted Jython string literal."""
        text = "" if value is None else str(value)
        return "'" + text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"

    @staticmethod
    def _parse_admin_url(admin_url: str) -> tuple[str, str, str]:
        """Split an admin URL into (scheme, host, port). Port must be explicit."""
        match = re.match(r"^\s*(t3s?|https?)://([^:/\s]+):(\d+)", admin_url or "")
        if not match:
            raise ValueError(
                f"Admin URL '{admin_url}' must look like t3://<host>:<admin_port> (port is required)"
            )
        return match.group(1), match.group(2), match.group(3)

    async def _find_wlst_path(
        self, host: str, username: str, password: str, weblogic_domain_home: str
    ) -> Optional[str]:
        """Locate wlst.sh from the domain's own setDomainEnv.sh (WL_HOME / MW_HOME)."""
        domain = shell_escape(weblogic_domain_home)
        find_cmd = (
            f"ENV={domain}/bin/setDomainEnv.sh; [ -f \"$ENV\" ] || exit 0; "
            "WLH=$(grep -E '^[[:space:]]*WL_HOME=' \"$ENV\" | head -1 | cut -d= -f2- | tr -d '\"'); "
            "MWH=$(grep -E '^[[:space:]]*MW_HOME=' \"$ENV\" | head -1 | cut -d= -f2- | tr -d '\"'); "
            "[ -z \"$MWH\" ] && [ -n \"$WLH\" ] && MWH=$(dirname \"$WLH\"); "
            "for c in \"$MWH/oracle_common/common/bin/wlst.sh\" \"$WLH/common/bin/wlst.sh\"; do "
            "  [ -n \"$c\" ] && [ -x \"$c\" ] && { echo \"$c\"; exit 0; }; done; "
            "[ -n \"$MWH\" ] && find \"$MWH\" -maxdepth 5 -name wlst.sh 2>/dev/null | head -1"
        )
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(find_cmd)}", timeout=60
        )
        lines = (result.get("stdout") or "").strip().splitlines()
        return lines[0].strip() if lines else None

    def _wlst_program(
        self,
        body: str,
        *,
        weblogic_username: str,
        weblogic_password: str,
        weblogic_admin_url: str,
        admin_server_name: str,
    ) -> str:
        """Wrap a WLST body: connect, verify it is the AdminServer, run, print a result marker.

        ``body`` is plain WLST code at column 0; it runs inside a function so it
        may ``return`` early. Any exception becomes a FAIL marker + exit code 1.
        """
        import textwrap

        s = self._wlst_str
        indented = textwrap.indent(textwrap.dedent(body).strip("\n"), "    ")
        return f"""
def _upg_fail(msg):
    print({s(self._WLST_FAIL_MARKER)} + ': ' + str(msg))
    try:
        disconnect()
    except:
        pass
    exit(exitcode=1)

_adminUrl = {s(weblogic_admin_url)}
_adminName = {s(admin_server_name)}
try:
    connect({s(weblogic_username)}, {s(weblogic_password)}, _adminUrl)
except Exception as e:
    _upg_fail('Cannot connect to ' + _adminUrl + ': ' + str(e))

if str(serverName) != _adminName:
    _upg_fail('Admin URL ' + _adminUrl + ' points at server "' + str(serverName)
              + '", not the AdminServer "' + _adminName + '". Use the AdminServer listen port.')

def _upg_main():
{indented}

try:
    _upg_main()
except Exception as e:
    _upg_fail(e)

print({s(self._WLST_OK_MARKER)})
disconnect()
"""

    async def _is_server_process_running(
        self, host: str, username: str, password: str, server_name: str
    ) -> bool:
        """True if a JVM started with -Dweblogic.Name=<server_name> is running."""
        # The [x] bracket trick keeps pgrep from matching this command itself.
        pattern = f"[w]eblogic.Name={re.escape(server_name)}( |$)"
        result = await self.ssh_service.execute_command(
            host, username, password, f"pgrep -f {shell_escape(pattern)} >/dev/null && echo RUNNING || echo STOPPED"
        )
        return "RUNNING" in (result.get("stdout") or "")

    async def _run_wlst_script(
        self,
        host: str,
        username: str,
        password: str,
        wlst_path: str,
        python_body: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        timeout: int = 1800,
    ) -> dict:
        """Write a WLST python script and execute it under the oracle profile."""
        logs: list[str] = []
        script_path = "/tmp/ofsaa_upgrade_wlst.py"
        wrapper_path = "/tmp/ofsaa_upgrade_wlst.sh"
        wrapper_script = f"""#!/bin/bash
set -e
cat > {script_path} << 'WLSTEOF'
{python_body}
WLSTEOF
source /home/oracle/.profile >/dev/null 2>&1 || true
{shell_escape(wlst_path)} {script_path}
RET=$?
rm -f {script_path}
exit $RET
"""
        write_cmd = f"cat > {wrapper_path} << 'EOFSCRIPT'\n{wrapper_script}EOFSCRIPT\nchmod 755 {wrapper_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            return {"success": False, "logs": logs, "error": write_result.get("stderr") or "Failed to write WLST wrapper"}

        captured: list[str] = []
        pending = ""

        async def collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured.append(cleaned)
                    logs.append(f"[WLST] {cleaned}")
            pending = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host, username, password, f"bash {wrapper_path}",
            on_output_callback=collector, timeout=timeout,
        )
        tail = pending.strip()
        if tail:
            captured.append(tail)
            logs.append(f"[WLST] {tail}")

        await self.ssh_service.execute_command(host, username, password, f"rm -f {wrapper_path}")

        fail_lines = [line for line in captured if self._WLST_FAIL_MARKER in line]
        ok = any(self._WLST_OK_MARKER in line for line in captured)
        if fail_lines or not ok or not result.get("success"):
            if fail_lines:
                detail = fail_lines[-1].split(self._WLST_FAIL_MARKER, 1)[1].lstrip(": ").strip() or "WLST reported failure"
            else:
                detail = captured[-1][:200] if captured else "WLST execution failed"
            return {"success": False, "logs": logs, "error": detail, "output": captured}
        return {"success": True, "logs": logs, "output": captured}

    async def stop_services_keep_ficserver(
        self,
        host: str,
        username: str,
        password: str,
        *,
        target_server: str,
        weblogic_admin_url: str,
        weblogic_username: str,
        weblogic_password: str,
        weblogic_domain_home: str,
        admin_server_name: str,
        admin_start_timeout_seconds: int,
        wlst_path: Optional[str] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """BD patch: stop the managed server and OFSAA services, keeping FICServer running.

        - Stops the managed server (see ``stop_target_server``).
        - Kills non-FICServer OFSAA processes (iccserver/messageserver/router/am).
        - Verifies the FICServer process is still alive.
        """
        logs: list[str] = [f"[INFO] Stopping {target_server} and OFSAA services; FICServer will be kept running"]
        stop_result = await self.stop_target_server(
            host, username, password,
            target_server=target_server,
            weblogic_admin_url=weblogic_admin_url,
            weblogic_username=weblogic_username,
            weblogic_password=weblogic_password,
            weblogic_domain_home=weblogic_domain_home,
            admin_server_name=admin_server_name,
            admin_start_timeout_seconds=admin_start_timeout_seconds,
            wlst_path=wlst_path,
            on_output_callback=on_output_callback,
        )
        logs.extend(stop_result.get("logs", []))
        if not stop_result.get("success"):
            return {"success": False, "logs": logs, "error": stop_result.get("error")}
        return await self._kill_non_ficserver_processes(host, username, password, logs)

    async def stop_target_server(
        self,
        host: str,
        username: str,
        password: str,
        *,
        target_server: str,
        weblogic_admin_url: str,
        weblogic_username: str,
        weblogic_password: str,
        weblogic_domain_home: str,
        admin_server_name: str,
        admin_start_timeout_seconds: int,
        wlst_path: Optional[str] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Stop the managed server via WLST; fail if it is still running afterwards.

        Ensures the AdminServer is up first (WLST needs it to control the managed server).
        """
        logs: list[str] = []

        admin_result = await self.start_weblogic_admin_server(
            host, username, password,
            weblogic_domain_home=weblogic_domain_home,
            weblogic_admin_url=weblogic_admin_url,
            admin_server_name=admin_server_name,
            wait_seconds=admin_start_timeout_seconds,
        )
        logs.extend(admin_result.get("logs", []))
        if not admin_result.get("success"):
            return {
                "success": False,
                "logs": logs,
                "error": f"AdminServer is required to stop {target_server}: {admin_result.get('error')}",
            }

        wlst = wlst_path or await self._find_wlst_path(host, username, password, weblogic_domain_home)
        if not wlst:
            return {"success": False, "logs": logs, "error": f"wlst.sh not found for domain {weblogic_domain_home}"}
        logs.append(f"[INFO] Using WLST: {wlst}")

        s = self._wlst_str
        stop_body = f"""
target = {s(target_server)}
domainRuntime()
names = [str(r.getName()) for r in cmo.getServerLifeCycleRuntimes()]
if target not in names:
    raise Exception('Target server ' + target + ' not found. Available servers: ' + ', '.join(names))
rt = cmo.lookupServerLifeCycleRuntime(target)
st = str(rt.getState())
print('Current state of ' + target + ': ' + st)
if st != 'SHUTDOWN':
    shutdown(target, 'Server', ignoreSessions='true', force='true', block='true')
    st = str(rt.getState())
    print('State of ' + target + ' after shutdown: ' + st)
    if st != 'SHUTDOWN':
        raise Exception(target + ' is still ' + st + ' after shutdown')
"""
        program = self._wlst_program(
            stop_body,
            weblogic_username=weblogic_username,
            weblogic_password=weblogic_password,
            weblogic_admin_url=weblogic_admin_url,
            admin_server_name=admin_server_name,
        )
        stop_result = await self._run_wlst_script(
            host, username, password, wlst, program,
            on_output_callback=on_output_callback, timeout=900,
        )
        logs.extend(stop_result.get("logs", []))
        if not stop_result.get("success"):
            return {
                "success": False,
                "logs": logs,
                "error": f"Could not stop {target_server}: {stop_result.get('error')}",
            }

        # WLST says SHUTDOWN; confirm the JVM process has actually exited.
        for _ in range(30):
            if not await self._is_server_process_running(host, username, password, target_server):
                break
            await asyncio.sleep(2)
        else:
            return {
                "success": False,
                "logs": logs,
                "error": f"{target_server} JVM process is still running after shutdown",
            }
        logs.append(f"[OK] {target_server} stopped (no JVM process left)")
        return {"success": True, "logs": logs}

    async def _kill_non_ficserver_processes(
        self, host: str, username: str, password: str, logs: list[str]
    ) -> dict:
        """BD patch: kill ICC/message/router/AM/agent processes and confirm FICServer is still up."""
        kill_script = """#!/bin/bash
echo '--- stopping non-FICServer OFSAA processes ---'
for pid in $(ps -eo pid,args | grep -E 'iccserver|messageserver|router|/am |agentstartup' | grep -v grep | grep -v '[f]icserver' | awk '{print $1}'); do
    if [ -n "$pid" ]; then
        kill -9 "$pid" 2>/dev/null && echo "Killed $pid"
    fi
done
sleep 2
echo '--- remaining non-FICServer OFSAA processes ---'
ps -eo pid,args | grep -E 'iccserver|messageserver|router|/am |agentstartup' | grep -v grep | grep -v '[f]icserver' || echo 'All stopped'
echo '--- FICServer status ---'
pgrep -af '[f]icserver' || true
"""
        script_path = "/tmp/ofsaa_upgrade_stop_services.sh"
        write_cmd = f"cat > {script_path} << 'EOFSCRIPT'\n{kill_script}EOFSCRIPT\nchmod 755 {script_path}"
        await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        kill_result = await self.ssh_service.execute_command(
            host, username, password, f"bash {script_path}", timeout=120, get_pty=True
        )
        await self.ssh_service.execute_command(host, username, password, f"rm -f {script_path}")

        stdout = kill_result.get("stdout") or ""
        for line in stdout.splitlines():
            if line.strip():
                logs.append(f"[UPGRADE] {line.strip()}")

        # Only lines emitted by `pgrep -af` (PID + command) prove FICServer is alive.
        ficserver_lines = [
            line.strip()
            for line in stdout.splitlines()
            if re.match(r"^\d+\s", line.strip()) and "ficserver" in line.lower()
        ]
        if not ficserver_lines:
            logs.append("[ERROR] FICServer is not running after service stop")
            return {"success": False, "logs": logs, "error": "FICServer is not running after service stop"}

        logs.append("[OK] Services stopped; FICServer is running")
        return {"success": True, "logs": logs}

    async def _locate_patch_zip(
        self,
        host: str,
        username: str,
        password: str,
        *,
        kit_root: str,
        patch_zip_name: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Pull the Git repo, then find the patch zip — the freshly pulled repo copy wins.

        The pull must succeed: otherwise an older zip on disk could be used instead
        of the one just published to GitLab. A copy in the kit root is only used
        when the repo has no zip with that name.
        """
        logs: list[str] = []

        repo_update = await self._ensure_repo_updated(
            host, username, password, on_output_callback=on_output_callback
        )
        logs.extend(repo_update.get("logs", []))
        if not repo_update.get("success"):
            return {
                "success": False,
                "logs": logs,
                "error": (
                    f"Could not pull the latest patch files from GitLab ({repo_update.get('error')}). "
                    "Stopping so an older zip is not used by mistake."
                ),
            }

        search_roots = []
        if Config.REPO_DIR:
            search_roots.append(Config.REPO_DIR)
        if kit_root not in search_roots:
            search_roots.append(kit_root)

        find_parts = []
        for root in search_roots:
            find_parts.append(
                f"hit=$(find {shell_escape(root)} -maxdepth 6 -type f -name "
                f"{shell_escape(patch_zip_name)} 2>/dev/null | head -1); "
                "if [ -n \"$hit\" ]; then echo \"$hit\"; exit 0; fi"
            )
        find_cmd = "bash -lc " + shell_escape("; ".join(find_parts))

        find_result = await self.ssh_service.execute_command(host, username, password, find_cmd, timeout=300)
        lines = (find_result.get("stdout") or "").strip().splitlines()
        zip_path = lines[0].strip() if lines else ""
        if not zip_path:
            return {
                "success": False,
                "logs": logs,
                "error": (
                    f"Patch zip {patch_zip_name} not found. Searched: {', '.join(search_roots)}. "
                    f"Upload it to the Git repo PATCH/ folder (or {kit_root}) and retry."
                ),
            }
        logs.append(f"[INFO] Patch zip: {zip_path}")

        # Show exactly which zip is used: repo commit + file date/size/checksum.
        info_cmd = (
            f"Z={shell_escape(zip_path)}; "
            f"R={shell_escape(Config.REPO_DIR or '')}; "
            "case \"$Z\" in \"$R\"/*) [ -n \"$R\" ] && "
            "echo \"REPO_COMMIT=$(git -c safe.directory=\"$R\" -C \"$R\" log -1 --format='%h %ci %s' -- \"$Z\" 2>/dev/null)\";; esac; "
            "echo \"ZIP_FILE=$(ls -l --time-style=+'%Y-%m-%d %H:%M' \"$Z\" | awk '{print $5\" bytes, \"$6\" \"$7}')\"; "
            "echo \"ZIP_MD5=$(md5sum \"$Z\" | cut -d' ' -f1)\""
        )
        info = await self.ssh_service.execute_command(host, username, password, f"bash -c {shell_escape(info_cmd)}", timeout=300)
        for line in (info.get("stdout") or "").splitlines():
            if line.strip():
                logs.append(f"[INFO] {line.strip()}")
        return {"success": True, "logs": logs, "zip_path": zip_path}

    # PatchConfig.xml variable -> form field (config_values key)
    _PATCH_CONFIG_FIELDS = [
        ("SCHEMA_OUT_XML_PATH", "schema_output_path"),
        ("EXECUTE_PRE_AND_POST_SCRIPTS", "execute_pre_post_scripts"),
        ("FSDF_UPLOAD_MODEL", "fsdf_upload_model"),
        ("DATA_CM_TBSP", "data_cm_tbsp"),
        ("IDX_CM_TBSP", "idx_cm_tbsp"),
        ("BIG_DATA_ENABLE", "big_data_enable"),
        ("SCORING_URL", "scoring_url"),
    ]
    # CRR patches: filled only when the patch's own template has the variable, never appended.
    _PATCH_CONFIG_TEMPLATE_FIELDS = [
        ("RR_UPLOAD_MODEL", "rr_upload_model"),
        ("DATA_TABLE_SPACE", "rrs_data_tbsp"),
        ("INDEX_TABLE_SPACE", "rrs_index_tbsp"),
    ]

    # 8.1.2.12 templates keep a "##PLACEHOLDER##" as a variable's value; fill it by placeholder
    # name when the variable's own name is not one we know. placeholder -> config_values key.
    _PATCH_CONFIG_TOKEN_FIELDS = {
        "SCHEMA_OUT_XML_PATH": "schema_output_path",
        "EXECUTE_PRE_AND_POST_SCRIPTS": "execute_pre_post_scripts",
        "FSDF_UPLOAD_MODEL": "fsdf_upload_model",
        "BIG_DATA_ENABLE": "big_data_enable",
        "SCORING_PROTOCOL_SERVER_PORT": "scoring_url",
        "COMM_LOG_PATH": "comm_log_path",
        "OFS_ECM_DATA_CM_TBSP": "data_cm_tbsp",
        "OFS_ECM_IDX_CM_TBSP": "idx_cm_tbsp",
        "RR_UPLOAD_MODEL": "rr_upload_model",
        "OFS_RRS_DATA_TBSP": "rrs_data_tbsp",
        "OFS_RRS_INDEX_TBSP": "rrs_index_tbsp",
    }

    @classmethod
    def _build_patch_config_xml(cls, template: str, config_values: dict) -> dict:
        """Fill the patch's own PatchConfig.xml template with the form values.

        - Every variable in the patch's template is kept, in its order. A form value
          (when given) replaces the template value; otherwise the template value stays.
        - Form values for variables the template does not have are appended
          (e.g. DATA_CM_TBSP / IDX_CM_TBSP are always kept), unless
          ``config_values["template_only"]`` is set: then exactly the template's
          variables are written (used for patches like ECM 37013828).
        - Any value still holding an "##...##" placeholder is an error, so the
          installer never runs with an unfilled value.
        """
        logs: list[str] = []
        form = {
            name: str(config_values.get(key) or "").strip()
            for name, key in cls._PATCH_CONFIG_FIELDS + cls._PATCH_CONFIG_TEMPLATE_FIELDS
        }
        pattern = re.compile(r'<Variable\s+name="([^"]+)"\s*>(.*?)</Variable>', re.S)
        template_vars = [(m.group(1), m.group(2).strip()) for m in pattern.finditer(template or "")]
        if template_vars:
            logs.append(f"[INFO] PatchConfig.xml template variables: {', '.join(n for n, _ in template_vars)}")
        else:
            logs.append("[WARN] Patch has no PatchConfig.xml template; writing the form values only")
        template_only = bool(config_values.get("template_only"))
        if template_only and not template_vars:
            return {"logs": logs, "error": "Template-only PatchConfig.xml requested, but the patch has no PatchConfig.xml template"}

        final: list[tuple[str, str]] = []
        seen: set[str] = set()
        for name, template_value in template_vars:
            value = form.get(name)
            if not value:
                token = re.fullmatch(r"##(\w+)##", template_value)
                key = cls._PATCH_CONFIG_TOKEN_FIELDS.get(token.group(1)) if token else None
                value = str(config_values.get(key) or "").strip() if key else ""
            value = value or template_value
            final.append((name, value))
            seen.add(name)
        if template_only:
            logs.append("[INFO] PatchConfig.xml: template variables only (no extra form values added)")
        else:
            for name, _key in cls._PATCH_CONFIG_FIELDS:
                if name not in seen and form.get(name):
                    final.append((name, form[name]))

        unfilled = [name for name, value in final if "##" in value or value == ""]
        if unfilled:
            return {
                "logs": logs,
                "error": "PatchConfig.xml values missing (fill them on the Upgrade form): " + ", ".join(unfilled),
            }

        lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<UserInteractions>"]
        lines += [f'    <Variable name="{name}">{xml_escape(value)}</Variable>' for name, value in final]
        lines.append("</UserInteractions>")
        for name, value in final:
            logs.append(f"[INFO] PatchConfig {name}={value}")
        return {"logs": logs, "xml": "\n".join(lines) + "\n"}

    async def check_patch_config(
        self,
        host: str,
        username: str,
        password: str,
        *,
        kit_root: str,
        patch_zip_name: str,
        config_values: dict,
    ) -> dict:
        """Fill the PatchConfig.xml template straight from the zip, before anything is stopped."""
        located = await self._locate_patch_zip(
            host, username, password, kit_root=kit_root, patch_zip_name=patch_zip_name,
        )
        if not located.get("success"):
            return {"success": False, "logs": located.get("logs", []), "error": located.get("error")}
        result = await self.ssh_service.execute_command(
            host, username, password,
            f"unzip -p {shell_escape(located['zip_path'])} '*conf/PatchConfig.xml'", timeout=600,
        )
        template = result.get("stdout") or ""
        if "<Variable" not in template:
            return {"success": True, "logs": ["[INFO] PatchConfig.xml will be checked after extraction"]}
        built = self._build_patch_config_xml(template, config_values)
        if built.get("error"):
            return {"success": False, "logs": built.get("logs", []), "error": built["error"]}
        return {"success": True, "logs": ["[OK] PatchConfig.xml values are complete"]}

    async def prepare_upgrade_patch(
        self,
        host: str,
        username: str,
        password: str,
        *,
        kit_root: str,
        patch_id: str,
        patch_zip_name: str,
        config_values: dict,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Locate/extract the patch, set permissions, and write PatchConfig.xml."""
        located = await self._locate_patch_zip(
            host, username, password,
            kit_root=kit_root, patch_zip_name=patch_zip_name,
            on_output_callback=on_output_callback,
        )
        logs: list[str] = located.get("logs", [])
        if not located.get("success"):
            return {"success": False, "logs": logs, "error": located.get("error")}
        zip_path = located["zip_path"]

        patch_dir = f"{kit_root}/{patch_id}"
        # Layout-agnostic extraction: unzip to a temp dir, find the real patch root
        # (dir containing install.sh or bin/install.sh), then merge into patch_dir.
        extract_script = f"""#!/bin/bash
ZIP="{zip_path}"
PATCH_DIR="{patch_dir}"
if [ -f "$PATCH_DIR/bin/install.sh" ] || [ -f "$PATCH_DIR/install.sh" ]; then
    echo "PATCH_ALREADY_EXTRACTED"
    exit 0
fi
TMP="/tmp/ofsaa_patch_extract_$$"
rm -rf "$TMP"
mkdir -p "$TMP"
echo "ZIP_LISTING_BEGIN"
unzip -l "$ZIP" 2>/dev/null | head -40 || true
echo "ZIP_LISTING_END"
if unzip -oq "$ZIP" -d "$TMP" 2>/dev/null; then
    :
elif command -v bsdtar >/dev/null 2>&1; then
    bsdtar -xf "$ZIP" -C "$TMP"
else
    echo "EXTRACT_FAILED"
    rm -rf "$TMP"
    exit 3
fi
ROOT=""
for cand in "$TMP/{patch_id}" "$TMP"; do
    if [ -f "$cand/bin/install.sh" ] || [ -f "$cand/install.sh" ]; then
        ROOT="$cand"
        break
    fi
done
if [ -z "$ROOT" ]; then
    INST=$(find "$TMP" -maxdepth 4 -type f -name 'install*.sh' 2>/dev/null | head -1)
    if [ -n "$INST" ]; then
        D=$(dirname "$INST")
        if [ "$(basename "$D")" = "bin" ]; then
            ROOT=$(dirname "$D")
        else
            ROOT="$D"
        fi
    fi
fi
if [ -z "$ROOT" ]; then
    echo "EXTRACT_ROOT_NOT_FOUND"
    rm -rf "$TMP"
    exit 4
fi
echo "EXTRACTED_ROOT=$ROOT"
mkdir -p "$PATCH_DIR"
cp -a "$ROOT"/. "$PATCH_DIR"/ 2>/dev/null || cp -r "$ROOT"/. "$PATCH_DIR"/
rm -rf "$TMP"
if [ -f "$PATCH_DIR/bin/install.sh" ] || [ -f "$PATCH_DIR/install.sh" ]; then
    echo "PATCH_READY"
else
    echo "PATCH_READY_BUT_NO_INSTALLER"
fi
"""
        script_path = "/tmp/ofsaa_extract_patch.sh"
        write_cmd = f"cat > {script_path} << 'EOFSCRIPT'\n{extract_script}EOFSCRIPT\nchmod 755 {script_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            return {"success": False, "logs": logs, "error": write_result.get("stderr") or "Failed to write extract script"}

        extract_result = await self.ssh_service.execute_command(
            host, username, password, f"bash {script_path}", timeout=1800, get_pty=True
        )
        await self.ssh_service.execute_command(host, username, password, f"rm -f {script_path}")
        extract_stdout = (extract_result.get("stdout") or "").strip()
        for line in extract_stdout.splitlines():
            if line.strip():
                logs.append(f"[EXTRACT] {line.strip()}")

        if not extract_result.get("success"):
            return {"success": False, "logs": logs, "error": extract_result.get("stderr") or "Failed to extract patch"}
        if "PATCH_READY" not in extract_stdout and "PATCH_ALREADY_EXTRACTED" not in extract_stdout:
            return {
                "success": False,
                "logs": logs,
                "error": "Patch extracted but installer script still not found (see [EXTRACT] logs)",
            }
        logs.append("[OK] Patch extracted and installer located")

        verify_cmd = (
            f"ls -la {shell_escape(patch_dir)}; "
            f"ls -la {shell_escape(patch_dir)}/bin 2>/dev/null || true"
        )
        verify = await self.ssh_service.execute_command(host, username, password, f"bash -lc {shell_escape(verify_cmd)}")
        for line in (verify.get("stdout") or "").splitlines():
            if line.strip():
                logs.append(f"[PATCHDIR] {line.strip()}")

        chmod_cmd = (
            f"chmod 755 {shell_escape(patch_dir)}/bin/* 2>/dev/null || true; "
            f"chmod 755 {shell_escape(patch_dir)}/install.sh 2>/dev/null || true"
        )
        await self.ssh_service.execute_command(host, username, password, f"bash -lc {shell_escape(chmod_cmd)}", get_pty=True)
        logs.append("[OK] Permissions set on patch bin and install.sh")

        config_path = f"{patch_dir}/conf/PatchConfig.xml"
        template = await self._read_remote_file(host, username, password, shell_escape(config_path))
        built = self._build_patch_config_xml(
            template.get("content", "") if template.get("success") else "", config_values
        )
        for line in built["logs"]:
            logs.append(line)
        if built.get("error"):
            return {"success": False, "logs": logs, "error": built["error"]}
        config_xml = built["xml"]

        write_result = await self._write_remote_file(host, username, password, config_path, config_xml)
        if not write_result.get("success"):
            return {"success": False, "logs": logs, "error": write_result.get("error") or "Failed to write PatchConfig.xml"}

        # The installer runs as oracle, so it must own/write the whole patch dir
        # (conf/, logs/, bin/). Extraction often runs as root, leaving root-owned dirs.
        fix_owner = (
            f"if [ \"$(id -un)\" != \"oracle\" ]; then "
            f"(chown -R oracle:oinstall {shell_escape(patch_dir)} 2>/dev/null || true); "
            "fi; "
            f"chmod -R u+rwX {shell_escape(patch_dir)} 2>/dev/null || true"
        )
        owner_result = await self.ssh_service.execute_command(host, username, password, f"bash -lc {shell_escape(fix_owner)}")
        if not owner_result.get("success"):
            logs.append("[WARN] Could not set patch dir ownership/permissions")
        logs.append(f"[OK] PatchConfig.xml written: {config_path}")
        return {"success": True, "logs": logs}

    async def run_patch_installer(
        self,
        host: str,
        username: str,
        password: str,
        *,
        kit_root: str,
        patch_id: str,
        java_home: str = "",
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
        timeout: int = 7200,
    ) -> dict:
        """Run the patch installer as the oracle user with streamed output."""
        logs: list[str] = []
        patch_dir = f"{kit_root}/{patch_id}"
        try:
            java_export = self._java_env_export(java_home)
        except ValueError as exc:
            return {"success": False, "logs": logs, "error": str(exc)}
        java_report = self._java_report_line(java_home)

        # Write a runner script and execute it as oracle (avoids nested quoting).
        runner_script = f"""#!/bin/bash
{java_export}
source /home/oracle/.profile >/dev/null 2>&1 || true
{java_report}
PATCH_DIR="{patch_dir}"
if [ ! -d "$PATCH_DIR" ]; then echo "PATCH_DIR_MISSING: $PATCH_DIR"; exit 126; fi
cd "$PATCH_DIR" || {{ echo "PATCH_DIR_CD_FAILED: $PATCH_DIR"; exit 126; }}
echo "PATCH_DIR=$PATCH_DIR"
ls -la "$PATCH_DIR"
ls -la "$PATCH_DIR/bin" 2>/dev/null || true
if [ -f "$PATCH_DIR/bin/install.sh" ]; then
    INSTALLER="$PATCH_DIR/bin/install.sh"
elif [ -f "$PATCH_DIR/install.sh" ]; then
    INSTALLER="$PATCH_DIR/install.sh"
else
    echo "INSTALLER_NOT_FOUND"
    exit 127
fi
echo "INSTALLER_PATH=$INSTALLER"
cd "$(dirname "$INSTALLER")" || exit 126
chmod +x "$(basename "$INSTALLER")" 2>/dev/null || true
bash "$(basename "$INSTALLER")"
"""
        runner_path = "/tmp/ofsaa_run_patch.sh"
        write_cmd = f"cat > {runner_path} << 'EOFSCRIPT'\n{runner_script}EOFSCRIPT\nchmod 755 {runner_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            logs.append("[ERROR] Failed to write patch runner script")
            return {"success": False, "logs": logs, "error": write_result.get("stderr") or "Failed to write patch runner"}

        if username == "oracle":
            command = f"bash {runner_path}"
        else:
            command = f"su - oracle -c 'bash {runner_path}'"

        captured: list[str] = []
        pending = ""

        async def collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured.append(cleaned)
                    logs.append(f"[PATCH] {cleaned}")
            pending = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = None
        last_exc: Optional[Exception] = None
        # Give the server a moment to release the previous SSH session.
        await asyncio.sleep(2)
        for attempt in range(1, 4):
            try:
                result = await self.ssh_service.execute_interactive_command(
                    host, username, password, command,
                    on_output_callback=collector,
                    on_prompt_callback=on_prompt_callback,
                    timeout=timeout,
                )
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                msg = f"[WARN] Patch installer SSH attempt {attempt}/3 failed: {type(exc).__name__}: {exc}"
                logs.append(msg)
                if on_output_callback is not None:
                    forwarded = on_output_callback(msg)
                    if inspect.isawaitable(forwarded):
                        await forwarded
                if attempt < 3:
                    wait_s = 15 * attempt
                    wait_msg = f"[INFO] Retrying patch installer in {wait_s}s..."
                    logs.append(wait_msg)
                    if on_output_callback is not None:
                        forwarded = on_output_callback(wait_msg)
                        if inspect.isawaitable(forwarded):
                            await forwarded
                    await asyncio.sleep(wait_s)
        if result is None:
            return {
                "success": False,
                "logs": logs,
                "error": f"SSH connection failed: {type(last_exc).__name__ if last_exc else 'unknown'}: {last_exc}",
            }
        tail = pending.strip()
        if tail:
            captured.append(tail)
            logs.append(f"[PATCH] {tail}")

        await self.ssh_service.execute_command(host, username, password, f"rm -f {runner_path}")

        # Prefer the module log (OFS_<PACK>_LOG.log: has the [ERROR]/[FATAL] entries and the
        # INSTALLATION SUMMARY); InstallLOG.log only lists copied files.
        log_check_cmd = (
            f"logdir={shell_escape(patch_dir)}/logs; "
            "latest=$(ls -1t $logdir/OFS_*_LOG.log 2>/dev/null | head -1); "
            "[ -z \"$latest\" ] && latest=$(ls -1t $logdir/* 2>/dev/null | head -1); "
            "if [ -n \"$latest\" ]; then echo \"LATEST_LOG=$latest\"; "
            "grep -En '\\[(ERROR|FATAL)\\]|ORA-[0-9]+|^.*(FATAL|ERROR):[[:space:]]+[0-9]+' \"$latest\" | tail -20 || true; "
            "else echo 'NO_PATCH_LOGS'; fi"
        )
        log_check = await self.ssh_service.execute_command(host, username, password, f"bash -lc {shell_escape(log_check_cmd)}")
        log_lines = [line.strip() for line in (log_check.get("stdout") or "").splitlines() if line.strip()]
        for line in log_lines:
            logs.append(f"[PATCHLOG] {line}")

        if not result.get("success"):
            detail = captured[-1][:200] if captured else "install.sh failed"
            # Show the installer's real error (ORA-/FATAL) rather than its last output line.
            real = [l for l in log_lines if re.search(r"ORA-\d+|\[FATAL\]|Error\d+", l)]
            if real:
                detail = re.sub(r"^\d+:\s*", "", real[0])[:300]
            # "Error91: Invalid Patch Request / already applied" is rejected up front: nothing changed.
            if any(re.search(r"Error91|Invalid Patch Request|is already applied", line, re.I) for line in captured):
                return {
                    "success": False,
                    "no_changes": True,
                    "logs": logs,
                    "error": f"Patch rejected by the installer (nothing was changed): {detail}",
                }
            return {"success": False, "logs": logs, "error": detail}
        logs.append("[OK] Patch installer completed")
        return {"success": True, "logs": logs}

    async def rebuild_and_explode_ear(
        self,
        host: str,
        username: str,
        password: str,
        *,
        ficweb_dir: str,
        weblogic_domain_home: str,
        app_name: str,
        ant_script: str,
        run_build: bool = True,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        timeout: int = 3600,
    ) -> dict:
        """Rebuild the EAR/WAR with the ant script and refresh the exploded deployment.

        With ``run_build=False`` the existing EAR/WAR in ficweb is only re-exploded
        (used after restoring a pre-upgrade backup).
        """
        logs: list[str] = []
        build_block = ""
        if run_build:
            build_block = f"""
[ -f "${{APP}}.ear" ] && cp -p "${{APP}}.ear" "${{APP}}.ear_bkp_${{TIMESTAMP}}" && echo "Backed up ${{APP}}.ear"
[ -f "${{APP}}.war" ] && cp -p "${{APP}}.war" "${{APP}}.war_bkp_${{TIMESTAMP}}" && echo "Backed up ${{APP}}.war"

echo "Building ${{APP}} with {ant_script}"
{ant_script}
"""
        script = f"""#!/bin/bash
set -e
# Always load the oracle profile: ant and jar come from its JAVA_HOME / PATH.
. "$HOME/.profile" >/dev/null 2>&1 || true
command -v jar >/dev/null 2>&1 || {{ echo "ERROR: jar not found on PATH after loading .profile"; exit 1; }}
FICWEB={shell_escape(ficweb_dir)}
DOMAIN={shell_escape(weblogic_domain_home)}
APP={shell_escape(app_name)}
EAR_DIR="${{DOMAIN}}/applications/${{APP}}.ear"
NEW_DIR="${{DOMAIN}}/applications/.${{APP}}.ear.new"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)

cd "${{FICWEB}}"
{build_block}
[ -f "${{APP}}.ear" ] || {{ echo "ERROR: ${{FICWEB}}/${{APP}}.ear not found"; exit 1; }}
[ -f "${{APP}}.war" ] || {{ echo "ERROR: ${{FICWEB}}/${{APP}}.war not found"; exit 1; }}
chmod -R 777 "${{APP}}.war" "${{APP}}.ear" 2>/dev/null || true

# Unpack into a temporary folder first. The deployed folder is replaced only
# after unpacking succeeded, so a failure never leaves WebLogic without the app.
rm -rf "${{NEW_DIR}}"
mkdir -p "${{NEW_DIR}}"
cp "${{FICWEB}}/${{APP}}.ear" "${{NEW_DIR}}/"
( cd "${{NEW_DIR}}" && jar -xf "${{APP}}.ear" && rm -f "${{APP}}.ear" "${{APP}}.war" )
mkdir -p "${{NEW_DIR}}/${{APP}}.war"
cp "${{FICWEB}}/${{APP}}.war" "${{NEW_DIR}}/${{APP}}.war/"
( cd "${{NEW_DIR}}/${{APP}}.war" && jar -xf "${{APP}}.war" && rm -f "${{APP}}.war" )
[ -f "${{NEW_DIR}}/META-INF/application.xml" ] || {{ echo "ERROR: unpacked EAR has no META-INF/application.xml"; exit 1; }}
[ -d "${{NEW_DIR}}/${{APP}}.war/WEB-INF" ] || {{ echo "ERROR: unpacked WAR has no WEB-INF"; exit 1; }}
echo "Unpacked $(ls "${{NEW_DIR}}/${{APP}}.war" | wc -l) entries into the new WAR"

rm -rf "${{EAR_DIR}}"
mv "${{NEW_DIR}}" "${{EAR_DIR}}"
chmod -R 775 "${{EAR_DIR}}"
echo "Exploded deployment ready at ${{EAR_DIR}}"
"""
        script_path = "/tmp/fichome_upgrade_ear.sh"
        write_cmd = f"cat > {script_path} << 'EOFSCRIPT'\n{script}EOFSCRIPT\nchmod 755 {script_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            return {"success": False, "logs": logs, "error": write_result.get("stderr") or "Failed to write EAR script"}

        if username == "oracle":
            exec_cmd = f"bash {script_path}"
        else:
            exec_cmd = f"su - oracle -c 'bash {script_path}'"

        captured: list[str] = []
        pending = ""

        async def collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured.append(cleaned)
                    logs.append(f"[EAR] {cleaned}")
            pending = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host, username, password, exec_cmd,
            on_output_callback=collector, timeout=timeout,
        )
        tail = pending.strip()
        if tail:
            captured.append(tail)
            logs.append(f"[EAR] {tail}")
        await self.ssh_service.execute_command(host, username, password, f"rm -f {script_path}")

        if not result.get("success"):
            detail = captured[-1][:200] if captured else "EAR rebuild failed"
            return {"success": False, "logs": logs, "error": detail}
        logs.append("[OK] EAR rebuilt and exploded" if run_build else "[OK] Existing EAR re-exploded")
        return {"success": True, "logs": logs}

    async def _run_as_oracle_streamed(
        self,
        host: str,
        username: str,
        password: str,
        script: str,
        script_path: str,
        log_prefix: str,
        *,
        as_root: bool = False,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
        timeout: int = 7200,
    ) -> dict:
        """Write a bash script to the host and run it (as oracle unless as_root), streaming output.

        ``on_prompt_callback`` lets interactive scripts ask the user (answered from the log page).
        """
        logs: list[str] = []
        write_cmd = f"cat > {script_path} << 'EOFSCRIPT'\n{script}EOFSCRIPT\nchmod 755 {script_path}"
        write_result = await self.ssh_service.execute_command(host, username, password, write_cmd, get_pty=True)
        if not write_result.get("success"):
            return {"success": False, "logs": logs, "error": write_result.get("stderr") or f"Failed to write {script_path}"}

        if as_root or username == "oracle":
            exec_cmd = f"bash {script_path}"
        else:
            exec_cmd = f"su - oracle -c 'bash {script_path}'"

        captured: list[str] = []
        pending = ""

        async def collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured.append(cleaned)
                    logs.append(f"[{log_prefix}] {cleaned}")
            pending = parts[-1]
            if on_output_callback is not None:
                forwarded = on_output_callback(text)
                if inspect.isawaitable(forwarded):
                    await forwarded

        result = await self.ssh_service.execute_interactive_command(
            host, username, password, exec_cmd,
            on_output_callback=collector,
            on_prompt_callback=on_prompt_callback,
            timeout=timeout,
        )
        if pending.strip():
            captured.append(pending.strip())
            logs.append(f"[{log_prefix}] {pending.strip()}")
        await self.ssh_service.execute_command(host, username, password, f"rm -f {script_path}")
        if not result.get("success"):
            return {"success": False, "logs": logs, "error": captured[-1][:200] if captured else f"{log_prefix} failed", "output": captured}
        return {"success": True, "logs": logs, "output": captured}

    async def backup_upgrade_application(
        self,
        host: str,
        username: str,
        password: str,
        *,
        source_dir: str,
        backup_dir: str,
        backup_tag: str,
        patch_id: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Archive ``source_dir`` (normally the OFSAA root) to ``backup_dir`` before patching."""
        source_dir = source_dir.rstrip("/")
        parent = os.path.dirname(source_dir)
        base = os.path.basename(source_dir)
        if not parent or not base:
            return {"success": False, "logs": [], "error": f"Invalid backup source directory: {source_dir}"}
        safe_tag = re.sub(r"[^A-Za-z0-9_.-]", "_", backup_tag)
        safe_patch = re.sub(r"[^A-Za-z0-9_.-]", "_", patch_id)
        script = f"""#!/bin/bash
SRC_PARENT={shell_escape(parent)}
SRC_BASE={shell_escape(base)}
DEST_DIR={shell_escape(backup_dir.rstrip('/'))}
[ -d "$SRC_PARENT/$SRC_BASE" ] || {{ echo "ERROR: $SRC_PARENT/$SRC_BASE not found"; exit 2; }}
mkdir -p "$DEST_DIR" || exit 3
ARCHIVE="$DEST_DIR/${{SRC_BASE}}_BKP_{safe_tag}_{safe_patch}_$(date +%Y%m%d_%H%M%S).tar.gz"
echo "Archiving $SRC_PARENT/$SRC_BASE -> $ARCHIVE"
cd "$SRC_PARENT" || exit 3
tar -czf "$ARCHIVE" "$SRC_BASE"
RC=$?
# GNU tar exit code 1 = some files changed while being read (live log files); archive is still usable.
if [ $RC -gt 1 ]; then echo "ERROR: tar failed with exit code $RC"; rm -f "$ARCHIVE"; exit $RC; fi
[ $RC -eq 1 ] && echo "WARN: some files changed while archiving (normal for live log files)"
echo "BACKUP_ARCHIVE=$ARCHIVE"
ls -lh "$ARCHIVE"
"""
        result = await self._run_as_oracle_streamed(
            host, username, password, script, "/tmp/ofsaa_upgrade_app_backup.sh", "BACKUP",
            on_output_callback=on_output_callback,
        )
        archive = next(
            (line.split("BACKUP_ARCHIVE=", 1)[1].strip() for line in result.get("output", []) if "BACKUP_ARCHIVE=" in line),
            "",
        )
        if not result.get("success") or not archive:
            return {"success": False, "logs": result.get("logs", []), "error": result.get("error") or "Application backup failed"}
        result["logs"].append(f"[OK] Application backup created: {archive}")
        return {"success": True, "logs": result["logs"], "archive": archive}

    async def check_upgrade_disk_space(
        self,
        host: str,
        username: str,
        password: str,
        *,
        source_dir: str,
        backup_dir: str,
        include_backup: bool,
        installer_copy_dirs: tuple[str, ...] = (),
    ) -> dict:
        """Fail before anything is stopped when a patch run would fill the disk.

        Needed = the app backup archive (about 60% of ``source_dir``) + the
        directories the patch installer copies itself (AAI) + working space for
        the EAR/WAR copies and the exploded deployment.
        """
        copies = " ".join(shell_escape(path) for path in installer_copy_dirs)
        script = (
            f"S={shell_escape(source_dir)}; B={shell_escape(backup_dir)}; "
            'while [ ! -d "$B" ]; do B=$(dirname "$B"); done; '
            'echo "SRC_FREE=$(df -Pk "$S" | awk \'NR==2{print $4}\')"; '
            'echo "BKP_FREE=$(df -Pk "$B" | awk \'NR==2{print $4}\')"; '
            'echo "SAME_FS=$([ "$(stat -c %d "$S")" = "$(stat -c %d "$B")" ] && echo 1 || echo 0)"'
        )
        if include_backup:
            script += '; echo "SRC_USED=$(du -sk "$S" 2>/dev/null | awk \'{print $1}\')"'
        if copies:
            script += f'; echo "COPY_USED=$(du -skc {copies} 2>/dev/null | awk \'END{{print $1}}\')"'
        result = await self.ssh_service.execute_command(
            host, username, password, "bash -c " + shell_escape(script), timeout=900
        )
        values: dict[str, int] = {}
        for line in (result.get("stdout") or "").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and value.strip().isdigit():
                values[key] = int(value)
        required = {"SRC_FREE", "BKP_FREE", "SAME_FS"}
        if include_backup:
            required.add("SRC_USED")
        if copies:
            required.add("COPY_USED")
        if not required <= values.keys():
            detail = result.get("stderr") or "could not read disk usage"
            return {"success": False, "logs": [], "error": f"Disk space check failed: {detail}"}

        gb = 1024 * 1024
        work = UPGRADE_WORKING_SPACE_GB * gb + values.get("COPY_USED", 0)
        archive = int(values.get("SRC_USED", 0) * 0.6)
        if values["SAME_FS"]:
            checks = [(source_dir, work + archive, values["SRC_FREE"])]
        else:
            checks = [(source_dir, work, values["SRC_FREE"])]
            if include_backup:
                checks.append((backup_dir, archive, values["BKP_FREE"]))
        logs = []
        for path, need, free in checks:
            summary = f"{path}: {free / gb:.1f} GB free, about {need / gb:.1f} GB needed"
            if free < need:
                return {
                    "success": False,
                    "logs": logs,
                    "error": f"Not enough disk space on {summary}. Remove or move old backups, "
                             "or enlarge the disk, then run the patch again.",
                }
            logs.append(f"[OK] Disk space check passed for {summary}")
        return {"success": True, "logs": logs}

    async def restore_upgrade_application(
        self,
        host: str,
        username: str,
        password: str,
        *,
        source_dir: str,
        archive: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Replace ``source_dir`` with the contents of a pre-upgrade archive."""
        source_dir = source_dir.rstrip("/")
        parent = os.path.dirname(source_dir)
        base = os.path.basename(source_dir)
        script = f"""#!/bin/bash
SRC_PARENT={shell_escape(parent)}
SRC_BASE={shell_escape(base)}
ARCHIVE={shell_escape(archive)}
[ -f "$ARCHIVE" ] || {{ echo "ERROR: archive $ARCHIVE not found"; exit 2; }}
DIR="$SRC_PARENT/$SRC_BASE"
# Stop ONLY processes whose working directory or open files are inside $DIR
# (e.g. a leftover FICServer). Never use "fuser -km": -m means the whole
# filesystem (/u01) and would kill WebLogic and everything else on it.
find_users() {{
    for p in /proc/[0-9]*; do
        pid="${{p#/proc/}}"
        [ "$pid" = "$$" ] && continue
        if readlink "$p/cwd" 2>/dev/null | grep -q "^$DIR\\(/\\|$\\)"; then echo "$pid"; continue; fi
        if ls -l "$p/fd" 2>/dev/null | grep -q " -> $DIR/"; then echo "$pid"; fi
    done
}}
PIDS=$(find_users | sort -u | tr '\\n' ' ')
if [ -n "$PIDS" ]; then
    for pid in $PIDS; do echo "Stopping pid $pid using $DIR: $(tr '\\0' ' ' < /proc/$pid/cmdline 2>/dev/null | cut -c1-120)"; done
    kill -TERM $PIDS 2>/dev/null
    for i in $(seq 1 30); do
        LEFT=""; for pid in $PIDS; do kill -0 $pid 2>/dev/null && LEFT="$LEFT $pid"; done
        [ -z "$LEFT" ] && break; sleep 1
    done
    [ -n "$LEFT" ] && {{ echo "Force killing:$LEFT"; kill -KILL $LEFT 2>/dev/null; sleep 2; }}
else
    echo "No processes are using $DIR"
fi
rm -rf "$SRC_PARENT/$SRC_BASE" || {{ echo "ERROR: could not remove $SRC_PARENT/$SRC_BASE"; exit 3; }}
cd "$SRC_PARENT" || exit 3
tar -xzpf "$ARCHIVE" || {{ echo "ERROR: extract failed"; exit 4; }}
[ -d "$SRC_PARENT/$SRC_BASE" ] && echo "RESTORE_APP_OK" || {{ echo "ERROR: $SRC_BASE missing after extract"; exit 5; }}
"""
        # Runs as the SSH user (root) so it can kill processes and fix ownership.
        result = await self._run_as_oracle_streamed(
            host, username, password, script, "/tmp/ofsaa_upgrade_app_restore.sh", "RESTORE",
            as_root=True, on_output_callback=on_output_callback,
        )
        if not result.get("success") or not any("RESTORE_APP_OK" in line for line in result.get("output", [])):
            return {"success": False, "logs": result.get("logs", []), "error": result.get("error") or "Application restore failed"}
        result["logs"].append(f"[OK] {source_dir} restored from {archive}")
        return {"success": True, "logs": result["logs"]}

    # ============== AAI ML PATCH (OFSAAIUpdate.sh) ==============

    def _as_oracle_cmd(self, username: str, inner: str) -> str:
        """Command that runs ``inner`` in bash as the oracle user."""
        if username == "oracle":
            return f"bash -c {shell_escape(inner)}"
        return f"su - oracle -c {shell_escape('bash -c ' + shell_escape(inner))}"

    async def read_ofsaa_env(self, host: str, username: str, password: str) -> dict:
        """Read FIC_* variables from the oracle user's .profile."""
        names = ["FIC_HOME", "FIC_APP_HOME", "FIC_DB_HOME", "FIC_WEB_HOME"]
        inner = (
            ". \"$HOME/.profile\" >/dev/null 2>&1; "
            + " ".join(f"echo \"{n}=${n}\";" for n in names)
        )
        result = await self.ssh_service.execute_command(
            host, username, password, self._as_oracle_cmd(username, inner), timeout=60
        )
        env: dict[str, str] = {}
        for line in (result.get("stdout") or "").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key in names:
                env[key] = value.strip()
        return env

    @staticmethod
    def _bracket_pattern(pattern: str) -> str:
        """'abc' -> '[a]bc' so pgrep/grep never matches the command that searches for it."""
        if not pattern:
            return pattern
        first = pattern[0]
        return f"[{first}]{pattern[1:]}" if first.isalnum() else pattern

    async def ofsaa_service_status(
        self, host: str, username: str, password: str, patterns: dict[str, Optional[str]]
    ) -> dict[str, Optional[list[str]]]:
        """PIDs per service, matched on the process command line. None = no pattern configured.

        All services are checked in ONE SSH command (opening a connection per service
        made the server's sshd drop some of them).
        """
        status: dict[str, Optional[list[str]]] = {name: None for name in patterns}
        configured = [(name, pattern) for name, pattern in patterns.items() if pattern]
        if not configured:
            return status
        parts = [
            f"echo \"SVC{i}=$(pgrep -f -- {shell_escape(self._bracket_pattern(pattern))} | tr '\\n' ' ')\""
            for i, (_name, pattern) in enumerate(configured)
        ]
        cmd = "bash -c " + shell_escape("; ".join(parts))
        result = await self.ssh_service.execute_command(host, username, password, cmd, timeout=60)
        if not result.get("success") and not (result.get("stdout") or "").strip():
            raise RuntimeError(result.get("stderr") or "service status check failed")
        found: dict[int, list[str]] = {}
        for line in (result.get("stdout") or "").splitlines():
            m = re.match(r"^SVC(\d+)=(.*)$", line.strip())
            if m:
                found[int(m.group(1))] = [p for p in m.group(2).split() if p.isdigit()]
        for i, (name, _pattern) in enumerate(configured):
            if i not in found:
                raise RuntimeError(f"no status returned for {name}")
            status[name] = found[i]
        return status

    async def wait_for_ofsaa_services(
        self,
        host: str,
        username: str,
        password: str,
        *,
        patterns: dict[str, Optional[str]],
        want_running: bool,
        wait_seconds: int,
    ) -> dict:
        """Poll until every configured service is running (or stopped). Unconfigured ones are skipped."""
        logs: list[str] = []
        deadline = time.monotonic() + wait_seconds
        status: Optional[dict[str, Optional[list[str]]]] = None
        pending: list[str] = []
        last_error = ""
        while True:
            try:
                status = await self.ofsaa_service_status(host, username, password, patterns)
                pending = [
                    name for name, pids in status.items()
                    if pids is not None and (bool(pids) != want_running)
                ]
                if not pending:
                    break
            except Exception as exc:  # SSH hiccup (timeout / banner error): retry until the deadline
                last_error = f"{type(exc).__name__}: {exc}"
                logs.append(f"[WARN] Service status check failed ({last_error}); retrying")
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(10)

        if status is None:
            return {
                "success": False,
                "logs": logs,
                "error": f"Could not check OFSAA service status within {wait_seconds}s ({last_error})",
            }

        for name, pids in status.items():
            if pids is None:
                logs.append(f"[INFO] {name}: no process marker configured; not checked")
            elif pids:
                logs.append(f"[INFO] {name}: running (pid {', '.join(pids)})")
            else:
                logs.append(f"[INFO] {name}: not running")
        if pending:
            state = "start" if want_running else "stop"
            return {
                "success": False,
                "logs": logs,
                "error": f"{', '.join(pending)} did not {state} within {wait_seconds}s",
                "status": status,
                "pending": pending,
            }
        return {"success": True, "logs": logs, "status": status}

    # OFSAA agent processes (started by agentstartup.sh from $FIC_DB_HOME/bin as ./<name>).
    _AGENT_PROCESSES = {"ROUTER": "router", "AM": "am", "MESSAGE": "messageserver"}

    async def _agent_status(self, host: str, username: str, password: str) -> dict[str, bool]:
        """Which agent processes (ROUTER / AM / MESSAGE) are running, in one SSH call."""
        parts = [
            f"echo \"AG_{label}=$(pgrep -f '^\\./{name}$' | tr '\\n' ' ')\""
            for label, name in self._AGENT_PROCESSES.items()
        ]
        result = await self.ssh_service.execute_command(
            host, username, password, "bash -c " + shell_escape("; ".join(parts)), timeout=60
        )
        found = {label: False for label in self._AGENT_PROCESSES}
        for line in (result.get("stdout") or "").splitlines():
            m = re.match(r"^AG_(\w+)=(.*)$", line.strip())
            if m and m.group(1) in found:
                found[m.group(1)] = any(p.isdigit() for p in m.group(2).split())
        return found

    async def ensure_agent_services(
        self,
        host: str,
        username: str,
        password: str,
        *,
        settle_seconds: int = 120,
        port_release_seconds: int = 60,
        attempts: int = 2,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Make sure the agent (ROUTER, AM, MESSAGE server) is running after startofsaa.sh.

        startofsaa.sh does not report an agent failure (e.g. AM crashing on start, or the
        router port still held by the previous process). If any agent process is down:
        agentshutdown.sh, wait ``port_release_seconds`` so the old ports are released
        (restarting after ~10 s fails with "Can't bind"), then agentstartup.sh again.
        """
        logs: list[str] = []

        async def emit(line: str) -> None:
            logs.append(line)
            if on_output_callback:
                res = on_output_callback(line)
                if asyncio.iscoroutine(res):
                    await res

        async def wait_all_up(seconds: int) -> dict[str, bool]:
            deadline = time.monotonic() + seconds
            while True:
                try:
                    status = await self._agent_status(host, username, password)
                except Exception as exc:  # SSH hiccup: keep polling until the deadline
                    status = {label: False for label in self._AGENT_PROCESSES}
                    await emit(f"[WARN] Agent status check failed ({type(exc).__name__}); retrying")
                if all(status.values()) or time.monotonic() >= deadline:
                    return status
                await asyncio.sleep(10)

        status = await wait_all_up(settle_seconds)
        if all(status.values()):
            await emit("[OK] Agent running: ROUTER, AM, MESSAGE")
            return {"success": True, "logs": logs}

        out_file = "agentstartup_retry.out"
        for attempt in range(1, attempts + 1):
            down = [label for label, up in status.items() if not up]
            await emit(
                f"[WARN] Agent not fully running ({', '.join(down)} down); restart attempt {attempt}/{attempts}: "
                f"agentshutdown.sh, wait {port_release_seconds}s for the ports to be released, agentstartup.sh"
            )
            await self.ssh_service.execute_command(
                host, username, password,
                self._as_oracle_cmd(username, ". \"$HOME/.profile\" >/dev/null 2>&1; "
                                    "cd \"$FIC_DB_HOME/bin\" && ./agentshutdown.sh >/dev/null 2>&1; true"),
                timeout=180,
            )
            await asyncio.sleep(port_release_seconds)
            await self.ssh_service.execute_command(
                host, username, password,
                self._as_oracle_cmd(username, ". \"$HOME/.profile\" >/dev/null 2>&1; cd \"$FIC_DB_HOME/bin\" && "
                                    f"(setsid nohup ./agentstartup.sh > {out_file} 2>&1 < /dev/null &); true"),
                timeout=60,
            )
            status = await wait_all_up(settle_seconds)
            if all(status.values()):
                await emit(f"[OK] Agent running after restart attempt {attempt}: ROUTER, AM, MESSAGE")
                return {"success": True, "logs": logs}

        # Still down: show what agentstartup.sh said.
        tail = await self.ssh_service.execute_command(
            host, username, password,
            self._as_oracle_cmd(username, ". \"$HOME/.profile\" >/dev/null 2>&1; "
                                f"grep -vE '^\\.:|^SHELL' \"$FIC_DB_HOME/bin/{out_file}\" 2>/dev/null | tail -8"),
            timeout=60,
        )
        for line in (tail.get("stdout") or "").splitlines():
            if line.strip():
                await emit(f"[AGENT] {line.strip()}")
        down = [label for label, up in status.items() if not up]
        return {
            "success": False,
            "logs": logs,
            "error": f"Agent service(s) {', '.join(down)} not running after {attempts} restart attempt(s)",
        }

    async def _force_stop_processes(
        self,
        host: str,
        username: str,
        password: str,
        *,
        pids_by_service: dict[str, list[str]],
        grace_seconds: int,
    ) -> list[str]:
        """kill -TERM the given PIDs, wait up to ``grace_seconds``, then kill -KILL what is left."""
        logs: list[str] = []
        pids = sorted({p for plist in pids_by_service.values() for p in plist if p.isdigit()})
        if not pids:
            return logs
        for name, plist in pids_by_service.items():
            if plist:
                logs.append(f"[WARN] {name} still running after its stop script; force-stopping pid {', '.join(plist)}")
        pid_list = " ".join(pids)
        cmd = (
            f"PIDS='{pid_list}'; kill -TERM $PIDS 2>/dev/null; "
            f"for i in $(seq 1 {int(grace_seconds)}); do "
            "  ALIVE=''; for p in $PIDS; do kill -0 $p 2>/dev/null && ALIVE=\"$ALIVE $p\"; done; "
            "  [ -z \"$ALIVE\" ] && break; sleep 1; "
            "done; "
            "ALIVE=''; for p in $PIDS; do kill -0 $p 2>/dev/null && ALIVE=\"$ALIVE $p\"; done; "
            "if [ -n \"$ALIVE\" ]; then echo \"KILL9:$ALIVE\"; kill -KILL $ALIVE 2>/dev/null; sleep 2; fi; "
            "echo FORCE_STOP_DONE"
        )
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(cmd)}", timeout=int(grace_seconds) + 60
        )
        out = result.get("stdout") or ""
        killed9 = re.search(r"KILL9:(.*)", out)
        if killed9:
            logs.append(f"[WARN] Did not exit after TERM; sent KILL to pid {killed9.group(1).strip()}")
        else:
            logs.append("[OK] Processes exited after TERM")
        return logs

    async def stop_ofsaa_services(
        self,
        host: str,
        username: str,
        password: str,
        *,
        fic_app_home: str,
        fic_db_home: str,
        patterns: dict[str, Optional[str]],
        wait_seconds: int,
        force_stop: bool = True,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """AAI patch: run stopofsaai.sh, iccservershutdown.sh, agentshutdown.sh; confirm all stopped.

        With ``force_stop``, services still running after ``wait_seconds`` are killed
        (TERM, then KILL after 30s) — only processes matching that service's marker.
        """
        from core.config import OfsaaScripts as S

        app = fic_app_home.rstrip("/")
        db = fic_db_home.rstrip("/")
        script = f"""#!/bin/bash
. "$HOME/.profile" >/dev/null 2>&1 || true
run_stop() {{
    DIR="$1"; SCRIPT="$2"
    if [ ! -f "$DIR/$SCRIPT" ]; then echo "MISSING_SCRIPT=$DIR/$SCRIPT"; return 2; fi
    echo ">>> $DIR/$SCRIPT"
    ( cd "$DIR" && chmod u+x "./$SCRIPT" 2>/dev/null; "./$SCRIPT" < /dev/null )
    echo "<<< $SCRIPT exit code $?"
}}
run_stop {shell_escape(f"{app}/{S.FICSERVER_SUBDIR}")} {shell_escape(S.FICSERVER_STOP)} || exit 2
run_stop {shell_escape(f"{app}/{S.ICC_SUBDIR}")} {shell_escape(S.ICC_STOP)} || exit 2
run_stop {shell_escape(f"{db}/{S.AGENT_SUBDIR}")} {shell_escape(S.AGENT_STOP)} || exit 2
exit 0
"""
        result = await self._run_as_oracle_streamed(
            host, username, password, script, "/tmp/ofsaa_aai_stop_services.sh", "STOP",
            on_output_callback=on_output_callback, timeout=900,
        )
        logs = result.get("logs", [])
        missing = [line.split("=", 1)[1] for line in result.get("output", []) if line.startswith("MISSING_SCRIPT=")]
        if missing:
            return {"success": False, "logs": logs, "error": f"Stop script not found: {missing[0]}"}
        if not result.get("success"):
            return {"success": False, "logs": logs, "error": result.get("error") or "Stopping OFSAA services failed"}

        wait = await self.wait_for_ofsaa_services(
            host, username, password, patterns=patterns, want_running=False, wait_seconds=wait_seconds,
        )
        logs.extend(wait.get("logs", []))
        if not wait.get("success"):
            still_running = {
                name: pids for name, pids in (wait.get("status") or {}).items()
                if name in (wait.get("pending") or []) and pids
            }
            if not force_stop or not still_running:
                hint = "" if force_stop else " (force_stop_services is off)"
                return {"success": False, "logs": logs, "error": f"{wait.get('error')}{hint}"}

            # A stop script did not take effect (e.g. stopofsaai.sh: "Error in sending the
            # shutdown signal"). Kill only the processes that match that service's marker.
            logs.extend(await self._force_stop_processes(
                host, username, password, pids_by_service=still_running, grace_seconds=30,
            ))
            recheck = await self.wait_for_ofsaa_services(
                host, username, password, patterns=patterns, want_running=False, wait_seconds=60,
            )
            logs.extend(recheck.get("logs", []))
            if not recheck.get("success"):
                return {"success": False, "logs": logs, "error": f"Still running after force stop: {recheck.get('error')}"}
        logs.append("[OK] FICServer, ICC and agent stopped")
        return {"success": True, "logs": logs}

    async def set_ofsaa_permissions(
        self, host: str, username: str, password: str, *, directories: list[str]
    ) -> dict:
        """chmod -R 775 on the given OFSAA directories (ficapp, ficweb, ficdb)."""
        logs: list[str] = []
        for directory in directories:
            path = directory.rstrip("/")
            cmd = (
                f"if [ -d {shell_escape(path)} ]; then chmod -R 775 {shell_escape(path)} && echo CHMOD_OK; "
                "else echo CHMOD_MISSING; fi"
            )
            result = await self.ssh_service.execute_command(host, username, password, cmd, timeout=1800)
            out = result.get("stdout") or ""
            if "CHMOD_MISSING" in out:
                return {"success": False, "logs": logs, "error": f"Directory not found: {path}"}
            if "CHMOD_OK" not in out:
                return {"success": False, "logs": logs, "error": f"chmod failed on {path}: {result.get('stderr')}"}
            logs.append(f"[OK] chmod -R 775 {path}")
        return {"success": True, "logs": logs}

    async def list_repo_patches(self, host: str, username: str, password: str) -> dict:
        """Pull the repo and list the patch zips in its PATCH/ folder (read-only).

        For each zip: name, patch id (from pNNNN_ in the name), size, and the patch
        type detected from its contents (OFSAAIUpdate.sh -> aai_ml_patch,
        bin/install.sh -> bd_patch).
        """
        if not Config.REPO_DIR:
            return {"success": False, "patches": [], "error": "OFSAA_REPO_DIR is not configured on the backend"}
        repo_update = await self._ensure_repo_updated(host, username, password)
        patch_dir = f"{Config.REPO_DIR.rstrip('/')}/PATCH"
        list_cmd = (
            f"D={shell_escape(patch_dir)}; [ -d \"$D\" ] || {{ echo NO_PATCH_DIR; exit 0; }}; "
            "for z in \"$D\"/*.zip; do [ -f \"$z\" ] || continue; "
            "  T=unknown; L=$(unzip -Z1 \"$z\" 2>/dev/null); "
            "  echo \"$L\" | grep -Eq '(^|/)OFSAAIUpdate\\.sh$' && T=aai_ml_patch; "
            "  [ \"$T\" = unknown ] && echo \"$L\" | grep -Eq '(^|/)bin/install\\.sh$' && T=bd_patch; "
            "  echo \"PATCH|$(basename \"$z\")|$(stat -c %s \"$z\")|$T\"; "
            "done; "
            f"echo \"COMMIT|$(git -c safe.directory={shell_escape(Config.REPO_DIR)} -C {shell_escape(Config.REPO_DIR)} "
            "log -1 --format='%h %ci' 2>/dev/null)\""
        )
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(list_cmd)}", timeout=300
        )
        out = result.get("stdout") or ""
        if "NO_PATCH_DIR" in out:
            return {"success": False, "patches": [], "error": f"{patch_dir} not found on {host}"}
        patches = []
        commit = ""
        for line in out.splitlines():
            parts = line.strip().split("|")
            if parts[0] == "PATCH" and len(parts) == 4:
                name, size, ptype = parts[1], parts[2], parts[3]
                m = re.match(r"^p(\d+)_", name, re.I)
                patches.append({
                    "zip_name": name,
                    "patch_id": m.group(1) if m else re.sub(r"\.zip$", "", name, flags=re.I),
                    "size_bytes": int(size) if size.isdigit() else None,
                    "patch_type": ptype if ptype in ("bd_patch", "aai_ml_patch") else None,
                })
            elif parts[0] == "COMMIT" and len(parts) >= 2:
                commit = parts[1].strip()
        return {
            "success": True,
            "patches": patches,
            "repo_commit": commit,
            "repo_updated": bool(repo_update.get("success")),
        }

    async def inspect_aai_patch_zip(
        self,
        host: str,
        username: str,
        password: str,
        *,
        kit_root: str,
        patch_zip_name: str,
        installer_script: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Pull the repo, find the patch zip and confirm it contains the installer. Changes nothing."""
        located = await self._locate_patch_zip(
            host, username, password,
            kit_root=kit_root, patch_zip_name=patch_zip_name,
            on_output_callback=on_output_callback,
        )
        logs: list[str] = located.get("logs", [])
        if not located.get("success"):
            return {"success": False, "logs": logs, "error": located.get("error")}
        zip_path = located["zip_path"]

        # Locate the installer inside the zip so we use the patch's copy, not an older
        # script of the same name that may already exist in the kit.
        list_cmd = f"unzip -Z1 {shell_escape(zip_path)} 2>/dev/null"
        listing = await self.ssh_service.execute_command(host, username, password, list_cmd, timeout=300)
        entries = [e.strip() for e in (listing.get("stdout") or "").splitlines() if e.strip()]
        if not entries:
            return {"success": False, "logs": logs, "error": f"Could not list {zip_path} (is unzip installed?)"}
        matches = sorted(
            (e for e in entries if e.rstrip("/").split("/")[-1] == installer_script),
            key=lambda e: e.count("/"),
        )
        if not matches:
            return {
                "success": False,
                "logs": logs,
                "error": f"{installer_script} not found inside {zip_path} — check the Patch ZIP name",
            }
        installer_rel = matches[0]
        top_dirs = sorted({e.split("/", 1)[0] for e in entries if e.split("/", 1)[0]})
        logs.append(f"[OK] {installer_script} found in zip: {installer_rel}")
        return {
            "success": True,
            "logs": logs,
            "zip_path": zip_path,
            "installer_rel": installer_rel,
            "top_dirs": top_dirs,
        }

    # SYS-owned object grants the OFSAA schemas need. The schema creator (osc.sh) gives
    # some of them at install time, but a schema drop/restore (Data Pump) loses them, and
    # CTX_DDL is a DBA prerequisite osc.sh never gives. Patch installers fail without them:
    #   V_$PARAMETER -> patch backend input IS_RAC / AAI environment check
    #   CTX_DDL      -> ECM SEARCHCASE_CLOB_TEXT_INDEXES.sql (Oracle Text case search)
    # (schema role, privilege, object)
    _PATCH_DB_GRANTS = [
        ("config", "select", "sys.v_$parameter"),
        ("atomic", "select", "sys.v_$parameter"),
        ("atomic", "execute", "sys.dbms_redact"),
        ("atomic", "execute", "ctxsys.ctx_ddl"),
    ]

    async def ensure_aai_db_prerequisites(
        self,
        *,
        db_ssh_host: str,
        db_ssh_username: str,
        db_ssh_password: str,
        db_sys_password: str,
        db_oracle_sid: str,
        db_pdb: str,
        config_schema: str,
        atomic_schema: Optional[str] = None,
    ) -> dict:
        """Log in to the DB server as SYS and give the schemas the grants patches need.

        Proves the DB SSH login and the SYS password are right, then applies
        ``_PATCH_DB_GRANTS`` (CONFIG grants always; ATOMIC grants when ``atomic_schema``
        is given). Each grant is checked separately. Safe to repeat (GRANT is idempotent).
        Used by the AAI ML patch and the BD/ECM (install.sh) patch flows.
        """
        logs: list[str] = []
        for label, value in (("SYS password", db_sys_password), ("Oracle SID", db_oracle_sid),
                             ("PDB", db_pdb), ("CONFIG schema", config_schema)):
            if not (value or "").strip():
                return {"success": False, "logs": logs, "error": f"{label} is required"}
        if '"' in db_sys_password:
            return {"success": False, "logs": logs, "error": "SYS password must not contain a double quote"}
        names = [("Oracle SID", db_oracle_sid), ("PDB", db_pdb), ("CONFIG schema", config_schema)]
        if (atomic_schema or "").strip():
            names.append(("ATOMIC schema", atomic_schema))
        for label, value in names:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]*", value.strip()):
                return {"success": False, "logs": logs, "error": f"{label} '{value}' is not a valid Oracle name"}
        sid, pdb, schema = db_oracle_sid.strip(), db_pdb.strip(), config_schema.strip().upper()
        schemas = {"config": schema, "atomic": (atomic_schema or "").strip().upper()}
        grants = [
            (f"{priv.upper()} ON {obj.upper()} TO {schemas[role]}", f"grant {priv} on {obj} to {schemas[role]};")
            for role, priv, obj in self._PATCH_DB_GRANTS
            if schemas[role]
        ]
        grant_sql = "\n".join(f"{sql}\nselect 'GRANT_OK_{i}' from dual;" for i, (_, sql) in enumerate(grants))

        # 1. DB server SSH login
        try:
            probe = await self.ssh_service.execute_command(
                db_ssh_host, db_ssh_username, db_ssh_password, "echo DB_SSH_OK", timeout=60
            )
        except Exception as exc:
            return {
                "success": False,
                "logs": logs,
                "error": f"DB server login failed ({db_ssh_username}@{db_ssh_host}): {type(exc).__name__}: {exc}",
            }
        if "DB_SSH_OK" not in (probe.get("stdout") or ""):
            return {
                "success": False,
                "logs": logs,
                "error": f"DB server login failed ({db_ssh_username}@{db_ssh_host}): {probe.get('stderr')}",
            }
        logs.append(f"[OK] DB server login works ({db_ssh_username}@{db_ssh_host})")

        # 2. SYS login + grant, run as oracle on the DB host (ORACLE_HOME from /etc/oratab).
        sql_script = f"""#!/bin/bash
OH=$(grep -E "^{sid}:" /etc/oratab 2>/dev/null | head -1 | cut -d: -f2)
[ -z "$OH" ] && OH=$(grep -E '^[A-Za-z]' /etc/oratab 2>/dev/null | head -1 | cut -d: -f2)
[ -n "$OH" ] || {{ echo "ERROR: ORACLE_HOME not found in /etc/oratab"; exit 2; }}
export ORACLE_HOME="$OH" ORACLE_SID={shell_escape(sid)} PATH="$OH/bin:$PATH"
sqlplus -s /nolog <<'EOSQL'
whenever sqlerror exit 1
set heading off feedback off
connect sys/"{db_sys_password}" as sysdba
select 'SYS_LOGIN_OK' from dual;
alter session set container = {pdb};
{grant_sql}
exit
EOSQL
"""
        path = "/tmp/ofsaa_aai_db_prereq.sh"
        write_cmd = (
            f"umask 077; cat > {path} << 'EOFSCRIPT'\n{sql_script}EOFSCRIPT\n"
            f"chmod 700 {path}; id oracle >/dev/null 2>&1 && chown oracle {path}"
        )
        run_cmd = f"bash {path}" if db_ssh_username == "oracle" else f"su - oracle -c 'bash {path}'"
        try:
            await self.ssh_service.execute_command(db_ssh_host, db_ssh_username, db_ssh_password, write_cmd, timeout=60)
            result = await self.ssh_service.execute_command(
                db_ssh_host, db_ssh_username, db_ssh_password, run_cmd, timeout=180
            )
        finally:
            try:
                await self.ssh_service.execute_command(
                    db_ssh_host, db_ssh_username, db_ssh_password, f"rm -f {path}", timeout=60
                )
            except Exception:
                pass
        out = result.get("stdout") or ""
        if "SYS_LOGIN_OK" not in out:
            ora = re.findall(r"ORA-\d+[^\n]*", out + (result.get("stderr") or ""))
            return {
                "success": False,
                "logs": logs,
                "error": f"SYS login failed on {db_ssh_host} (SID {sid}): {ora[0] if ora else out.strip()[-200:]}",
            }
        logs.append("[OK] SYS login works")
        for i, (label, _sql) in enumerate(grants):
            if f"GRANT_OK_{i}" not in out:
                ora = re.findall(r"ORA-\d+[^\n]*", out + (result.get("stderr") or ""))
                return {
                    "success": False,
                    "logs": logs,
                    "error": f"GRANT {label} in {pdb} failed: {ora[0] if ora else out.strip()[-200:]}",
                }
            logs.append(f"[OK] GRANT {label} ({pdb})")
        return {"success": True, "logs": logs}

    async def scan_patch_log_errors(
        self, host: str, username: str, password: str, *, kit_root: str, patch_id: str,
    ) -> dict:
        """Read the patch's module log (OFS_<PACK>_LOG.log) and list its errors.

        Returns ``fatal`` / ``error`` from the INSTALLATION SUMMARY and ``errors``: one
        entry per [ERROR] with the failed SQL text (``query``, None if not a SQL error) and
        the Oracle message (``ora``). Read-only.
        """
        logdir = f"{kit_root.rstrip('/')}/{patch_id}/logs"
        cmd = (f"f=$(ls -1t {shell_escape(logdir)}/OFS_*_LOG.log 2>/dev/null | head -1); "
               "[ -n \"$f\" ] || { echo NO_MODULE_LOG; exit 0; }; echo \"MODULE_LOG=$f\"; cat \"$f\"")
        res = await self.ssh_service.execute_command(host, username, password, cmd, timeout=120)
        out = res.get("stdout") or ""
        if "MODULE_LOG=" not in out:
            return {"success": False, "error": f"No OFS_*_LOG.log in {logdir}"}
        lines = out.splitlines()
        log_path = lines[0].split("=", 1)[1].strip() if lines and lines[0].startswith("MODULE_LOG=") else logdir
        fatal = error = None
        for line in lines:
            m = re.search(r"\b(FATAL|ERROR):\s*(\d+)\s*$", line)
            if m:
                if m.group(1) == "FATAL":
                    fatal = int(m.group(2))
                else:
                    error = int(m.group(2))
        errors: list[dict] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            if "[ERROR]" in line:
                m = re.search(r"\[ERROR\]\s*-\s*Query:'(.*)$", line)
                if m:
                    body = [m.group(1)] if m.group(1).strip() else []
                    i += 1
                    while i < len(lines) and lines[i].strip() != "'":
                        body.append(lines[i])
                        i += 1
                    ora = ""
                    j = i + 1
                    while j < len(lines) and j <= i + 4:
                        if "ORA-" in lines[j] or "Error:" in lines[j]:
                            ora = lines[j].strip().removeprefix("Error:").strip()
                            break
                        j += 1
                    errors.append({"query": "\n".join(body).strip().rstrip(";"), "ora": ora})
                else:
                    errors.append({"query": None, "ora": line.strip()})
            i += 1
        return {"success": True, "log": log_path, "fatal": fatal, "error": error, "errors": errors}

    @staticmethod
    def only_tf_bus_dmn_errors(scan: dict) -> bool:
        """True when the installer's only errors are SQL that failed because
        KDD_BUS_DMN.TF_BUS_DMN_NM did not exist yet (SANC readme case)."""
        errs = scan.get("errors") or []
        return bool(
            scan.get("success") and scan.get("fatal") == 0 and errs
            and all(e.get("query") and re.search(r'ORA-00904:\s*"?TF_BUS_DMN_NM"?', e.get("ora") or "", re.I)
                    for e in errs)
        )

    # BD data model patches that drop KDD_BUS_DMN.TF_BUS_DMN_NM.
    TF_BUS_DMN_MODEL_PATCHES = {"37515870", "37025880", "39073828"}

    # CRR 8.1.2.12 pre-installation step 6: keep commons-logging-1.1.3.jar, remove 1.3.1.
    COMMONS_LOGGING_PATCHES = {"39694032"}

    # 8.1.2.12 installers read WEBSERVER_TYPE / WEBSERVER_VERSION from the patch's own
    # params.conf and stop when they are blank. These four refuse to run without them;
    # the CRR patch ships the same file, so it is filled only when the lines are there.
    WEBSERVER_PARAMS_REQUIRED = {"38681161", "39073828", "39025972", "39107415"}
    WEBSERVER_TYPES = ("WEBLOGIC", "TOMCAT", "WEBSPHERE")

    @classmethod
    def _params_conf_script(cls, path: str, web_type: str, web_version: str, *, required: bool) -> str:
        """Bash that sets exactly WEBSERVER_TYPE / WEBSERVER_VERSION in params.conf (in place,
        keeping owner and permissions) and prints each final line. Raises ValueError on a bad value."""
        wtype = (web_type or "").strip().upper()
        wver = (web_version or "").strip()
        if wtype not in cls.WEBSERVER_TYPES:
            raise ValueError(f"WEBSERVER_TYPE must be one of {', '.join(cls.WEBSERVER_TYPES)} (got {web_type!r})")
        if not re.fullmatch(r"[0-9]+(\.[0-9]+){1,4}", wver):
            raise ValueError(f"WEBSERVER_VERSION must look like 14.1.2 (got {web_version!r})")
        lines = [
            "set -u",
            f"F={shell_escape(path)}",
            '[ -f "$F" ] || { echo "NO_FILE"; exit 0; }',
            'T=$(grep -cE "^[[:space:]]*WEBSERVER_TYPE[[:space:]]*=" "$F")',
            'V=$(grep -cE "^[[:space:]]*WEBSERVER_VERSION[[:space:]]*=" "$F")',
            'if [ "$T" != 1 ] || [ "$V" != 1 ]; then echo "LINES_NOT_FOUND type=$T version=$V"; exit 0; fi',
            f'sed -i -E "s|^[[:space:]]*WEBSERVER_TYPE[[:space:]]*=.*|WEBSERVER_TYPE={wtype}|" "$F" || {{ echo "SED_FAILED"; exit 3; }}',
            f'sed -i -E "s|^[[:space:]]*WEBSERVER_VERSION[[:space:]]*=.*|WEBSERVER_VERSION={wver}|" "$F" || {{ echo "SED_FAILED"; exit 3; }}',
            'grep -E "^WEBSERVER_(TYPE|VERSION)=" "$F" | sed "s/^/SET|/"',
        ]
        return "\n".join(lines)

    async def apply_params_conf(
        self,
        host: str,
        username: str,
        password: str,
        *,
        path: str,
        patch_id: str,
        web_type: str,
        web_version: str,
    ) -> dict:
        """Fill WEBSERVER_TYPE / WEBSERVER_VERSION in a patch's params.conf before its installer runs."""
        logs: list[str] = []
        required = patch_id in self.WEBSERVER_PARAMS_REQUIRED
        try:
            script = self._params_conf_script(path, web_type, web_version, required=required)
        except ValueError as exc:
            return {"success": False, "logs": logs, "error": str(exc)}
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(script)}", timeout=60
        )
        out = (result.get("stdout") or "").strip()
        if not result.get("success") or "SED_FAILED" in out:
            return {"success": False, "logs": logs, "error": f"Could not update {path}: {(result.get('stderr') or out)[-200:]}"}
        if "NO_FILE" in out or "LINES_NOT_FOUND" in out:
            reason = "file not found" if "NO_FILE" in out else "WEBSERVER_TYPE/WEBSERVER_VERSION lines not found"
            if required:
                return {"success": False, "logs": logs, "error": f"{path}: {reason}; the installer cannot run without them"}
            logs.append(f"[INFO] {path}: {reason}; nothing to set for patch {patch_id}")
            return {"success": True, "logs": logs}
        set_lines = [l.split("|", 1)[1] for l in out.splitlines() if l.startswith("SET|")]
        if len(set_lines) != 2:
            return {"success": False, "logs": logs, "error": f"{path}: could not confirm the web server values ({out[-200:]})"}
        logs.append(f"[OK] params.conf updated ({path}): " + ", ".join(set_lines))
        return {"success": True, "logs": logs}

    # The 8.1.2.12 installers accept WebLogic 14.1.2 only with Java 17 (scripts/lib/server_profile.sh)
    # and read Java from JAVA_BIN, which ~/.profile sets to Java 11 and which the installer
    # re-sources itself. So a plain "export JAVA_BIN" before the installer is overwritten.
    # The fix is a guarded block at the END of the profile that switches Java only when
    # OFSAA_INSTALLER_JAVA_HOME is set. Every other login (FICServer, agents, ICC) is unaffected.
    JAVA_OVERRIDE_MARK = "# OFSAA_INSTALLER_JAVA_OVERRIDE"
    JAVA_HOME_PATTERN = r"/[A-Za-z0-9_./-]+"

    @classmethod
    def _java_override_profile_block(cls) -> str:
        return "\n".join([
            f"{cls.JAVA_OVERRIDE_MARK} (added by the OFSAA installer app; inert unless OFSAA_INSTALLER_JAVA_HOME is set)",
            'if [ -n "${OFSAA_INSTALLER_JAVA_HOME:-}" ] && [ -x "${OFSAA_INSTALLER_JAVA_HOME}/bin/java" ]; then',
            '  JAVA_HOME="${OFSAA_INSTALLER_JAVA_HOME}"; export JAVA_HOME',
            '  JAVA_BIN="${OFSAA_INSTALLER_JAVA_HOME}/bin"; export JAVA_BIN',
            '  PATH="${JAVA_BIN}:${PATH}"; export PATH',
            "fi",
        ])

    @classmethod
    def _java_env_export(cls, java_home: str) -> str:
        """Shell line placed before the profile is sourced; empty when no override is wanted."""
        jh = (java_home or "").strip()
        if not jh:
            return ""
        if not re.fullmatch(cls.JAVA_HOME_PATTERN, jh) or ".." in jh:
            raise ValueError(f"Installer Java home must be an absolute path (got {java_home!r})")
        return f"export OFSAA_INSTALLER_JAVA_HOME={shell_escape(jh)}"

    @classmethod
    def _java_report_line(cls, java_home: str) -> str:
        """Shell line printed after the profile is sourced, so the log shows the Java the installer got."""
        if not (java_home or "").strip():
            return ""
        return 'echo "Installer Java: JAVA_HOME=$JAVA_HOME ($("$JAVA_BIN/java" -version 2>&1 | head -1))"'

    async def ensure_java_override(
        self, host: str, username: str, password: str, *, java_home: str, profile_path: str = "/home/oracle/.profile",
    ) -> dict:
        """Check the Java exists and add the guarded override block to the oracle profile once (profile backed up first)."""
        logs: list[str] = []
        try:
            self._java_env_export(java_home)
        except ValueError as exc:
            return {"success": False, "logs": logs, "error": str(exc)}
        jh = java_home.strip()
        block = self._java_override_profile_block()
        script = "\n".join([
            "set -u",
            f"J={shell_escape(jh)}",
            f"P={shell_escape(profile_path)}",
            '[ -x "$J/bin/java" ] || { echo "NO_JAVA"; exit 0; }',
            '[ -f "$P" ] || { echo "NO_PROFILE"; exit 0; }',
            f'if grep -q {shell_escape(self.JAVA_OVERRIDE_MARK)} "$P"; then echo "BLOCK_PRESENT"; else',
            '  cp -p "$P" "$P.bak_before_java_override_$(date +%Y%m%d_%H%M%S)" || { echo "BACKUP_FAILED"; exit 3; }',
            f"  printf '\\n%s\\n' {shell_escape(block)} >> \"$P\" || {{ echo \"APPEND_FAILED\"; exit 3; }}",
            '  echo "BLOCK_ADDED"; fi',
            'echo "JAVA|$("$J/bin/java" -version 2>&1 | head -1)"',
        ])
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(script)}", timeout=60
        )
        out = (result.get("stdout") or "").strip()
        if not result.get("success") or any(k in out for k in ("BACKUP_FAILED", "APPEND_FAILED")):
            return {"success": False, "logs": logs, "error": f"Could not prepare the installer Java: {(result.get('stderr') or out)[-200:]}"}
        if "NO_JAVA" in out:
            return {"success": False, "logs": logs, "error": f"Installer Java not found: {jh}/bin/java"}
        if "NO_PROFILE" in out:
            return {"success": False, "logs": logs, "error": f"Oracle profile not found: {profile_path}"}
        version = next((l.split("|", 1)[1] for l in out.splitlines() if l.startswith("JAVA|")), "")
        added = "BLOCK_ADDED" in out
        logs.append(
            f"[OK] Installer Java ready: {jh} ({version}); profile override "
            + ("added to " if added else "already in ") + profile_path
        )
        return {"success": True, "logs": logs}

    async def fix_commons_logging(
        self, host: str, username: str, password: str, *, lib_dir: str, apply: bool, label: str = "lib",
    ) -> dict:
        """Inspect (apply=False) or fix (apply=True) the commons-logging jars in ``lib_dir``.

        Both jars: remove 1.3.1 and keep 1.1.3. Only 1.1.3: nothing to do (the document's note).
        Only 1.3.1: fail, because removing it would leave no commons-logging jar.
        """
        script = "\n".join([
            f"D={shell_escape(lib_dir)}",
            '[ -d "$D" ] || { echo "MISSING_DIR"; exit 2; }',
            '[ -f "$D/commons-logging-1.1.3.jar" ] && A=1 || A=0',
            '[ -f "$D/commons-logging-1.3.1.jar" ] && B=1 || B=0',
            'echo "STATE|$A|$B"',
            *(['if [ "$A" = 1 ] && [ "$B" = 1 ]; then rm -f "$D/commons-logging-1.3.1.jar" && echo REMOVED; fi'] if apply else []),
        ])
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(script)}", timeout=120
        )
        out = result.get("stdout") or ""
        if "MISSING_DIR" in out:
            return {"success": False, "logs": [], "error": f"commons-logging check: folder not found: {lib_dir}"}
        state = next((l.split("|")[1:] for l in out.splitlines() if l.startswith("STATE|")), None)
        if state is None:
            return {"success": False, "logs": [], "error": f"commons-logging check failed: {(result.get('stderr') or out).strip()}"}
        has_113, has_131 = state[0] == "1", state[1] == "1"
        if has_131 and not has_113:
            return {
                "success": False, "logs": [],
                "error": (f"{label}: only commons-logging-1.3.1.jar is present (no 1.1.3). The CRR 8.1.2.12 "
                          "document says to keep 1.1.3; add that jar first. Nothing was changed."),
            }
        if has_113 and has_131:
            msg = (f"[OK] {label}: removed commons-logging-1.3.1.jar, kept 1.1.3" if apply
                   else f"[INFO] {label}: both commons-logging jars present; 1.3.1 will be removed before the patch")
        elif has_113:
            msg = f"[OK] {label}: only commons-logging-1.1.3.jar present; nothing to do"
        else:
            msg = f"[WARN] {label}: no commons-logging jar found; nothing to do"
        return {"success": True, "logs": [msg]}

    async def save_tf_bus_dmn_nm(
        self,
        *,
        db_ssh_host: str,
        db_ssh_username: str,
        db_ssh_password: str,
        db_sys_password: str,
        db_oracle_sid: str,
        db_pdb: str,
        atomic_schema: str,
    ) -> dict:
        """BD 8.1.2.9 pre-install step on Sanctions (BD Installation Guide, "How to Apply").

        The model upload cannot drop TF_BUS_DMN_NM while it holds data, so copy
        KDD_BUS_DMN to KDD_BUS_DMN_SANC and set the column to NULL. No column or no
        values (no Sanctions) -> nothing is changed.
        """
        logs: list[str] = []
        fields = (db_ssh_host, db_ssh_username, db_ssh_password, db_sys_password,
                  db_oracle_sid, db_pdb, atomic_schema)
        if not all((v or "").strip() for v in fields):
            logs.append(
                "[WARN] DB fields not filled in: KDD_BUS_DMN.TF_BUS_DMN_NM not checked. With Sanctions "
                "installed, the data model upload fails while this column holds data."
            )
            return {"success": True, "logs": logs}
        if '"' in db_sys_password:
            return {"success": False, "logs": logs, "error": "SYS password must not contain a double quote"}
        for label, value in (("Oracle SID", db_oracle_sid), ("PDB", db_pdb), ("ATOMIC schema", atomic_schema)):
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]*", value.strip()):
                return {"success": False, "logs": logs, "error": f"{label} '{value}' is not a valid Oracle name"}
        sid, pdb, atomic = db_oracle_sid.strip(), db_pdb.strip(), atomic_schema.strip().upper()

        sql_script = f"""#!/bin/bash
OH=$(grep -E "^{sid}:" /etc/oratab 2>/dev/null | head -1 | cut -d: -f2)
[ -z "$OH" ] && OH=$(grep -E '^[A-Za-z]' /etc/oratab 2>/dev/null | head -1 | cut -d: -f2)
[ -n "$OH" ] || {{ echo "ERROR: ORACLE_HOME not found in /etc/oratab"; exit 2; }}
export ORACLE_HOME="$OH" ORACLE_SID={shell_escape(sid)} PATH="$OH/bin:$PATH"
sqlplus -s /nolog <<'EOSQL'
whenever sqlerror exit 1 rollback
set heading off feedback off define off sqlblanklines on
connect sys/"{db_sys_password}" as sysdba
select 'SYS_LOGIN_OK' from dual;
alter session set container = {pdb};
set serveroutput on
declare
  n_col  number;
  n_val  number := 0;
  n_tab  number;
  n_diff number;
begin
  select count(*) into n_col from all_tab_columns
   where owner = '{atomic}' and table_name = 'KDD_BUS_DMN' and column_name = 'TF_BUS_DMN_NM';
  if n_col > 0 then
    execute immediate 'select count(TF_BUS_DMN_NM) from {atomic}.KDD_BUS_DMN' into n_val;
  end if;
  if n_val = 0 then
    dbms_output.put_line('NOTHING_TO_SAVE');
    return;
  end if;
  select count(*) into n_tab from all_tables where owner = '{atomic}' and table_name = 'KDD_BUS_DMN_SANC';
  if n_tab = 0 then
    execute immediate 'create table {atomic}.KDD_BUS_DMN_SANC as select * from {atomic}.KDD_BUS_DMN';
  end if;
  -- never clear a value that is not in the copy (e.g. an old KDD_BUS_DMN_SANC)
  execute immediate 'select count(*) from (
      select BUS_DMN_CD, TF_BUS_DMN_NM from {atomic}.KDD_BUS_DMN where TF_BUS_DMN_NM is not null
      minus select BUS_DMN_CD, TF_BUS_DMN_NM from {atomic}.KDD_BUS_DMN_SANC)' into n_diff;
  if n_diff > 0 then
    raise_application_error(-20001, 'KDD_BUS_DMN_SANC exists but does not hold the current values');
  end if;
  execute immediate 'update {atomic}.KDD_BUS_DMN set TF_BUS_DMN_NM = null';
  commit;
  dbms_output.put_line('SAVED=' || n_val);
end;
/
select 'TF_SAVE_DONE' from dual;
exit
EOSQL
"""
        result = await self._run_db_oracle_script(
            db_ssh_host, db_ssh_username, db_ssh_password, sql_script, "/tmp/ofsaa_save_tf_bus_dmn.sh"
        )
        if result.get("error"):
            return {"success": False, "logs": logs, "error": result["error"]}
        out = result.get("stdout") or ""
        if "TF_SAVE_DONE" not in out:
            ora = re.findall(r"ORA-\d+[^\n]*", out + (result.get("stderr") or ""))
            return {"success": False, "logs": logs,
                    "error": f"Saving TF_BUS_DMN_NM failed: {ora[0] if ora else out.strip()[-300:]}"}
        saved = re.search(r"SAVED=(\d+)", out)
        if saved:
            logs.append(f"[OK] Saved {saved.group(1)} TF_BUS_DMN_NM value(s) to {atomic}.KDD_BUS_DMN_SANC and cleared the column")
        else:
            logs.append("[OK] KDD_BUS_DMN.TF_BUS_DMN_NM holds no data; nothing to save")
        return {"success": True, "logs": logs}

    async def _run_db_oracle_script(self, host: str, username: str, password: str, script: str, path: str) -> dict:
        """Run a script holding the SYS password on the DB host as oracle, then delete it."""
        write_cmd = (
            f"umask 077; cat > {path} << 'EOFSCRIPT'\n{script}EOFSCRIPT\n"
            f"chmod 700 {path}; id oracle >/dev/null 2>&1 && chown oracle {path}"
        )
        run_cmd = f"bash {path}" if username == "oracle" else f"su - oracle -c 'bash {path}'"
        try:
            await self.ssh_service.execute_command(host, username, password, write_cmd, timeout=60)
            return await self.ssh_service.execute_command(host, username, password, run_cmd, timeout=300)
        except Exception as exc:
            return {"error": f"DB server step failed ({username}@{host}): {type(exc).__name__}: {exc}"}
        finally:
            try:
                await self.ssh_service.execute_command(host, username, password, f"rm -f {path}", timeout=60)
            except Exception:
                pass

    async def restore_tf_bus_dmn_nm(
        self,
        *,
        db_ssh_host: str,
        db_ssh_username: str,
        db_ssh_password: str,
        db_sys_password: str,
        db_oracle_sid: str,
        db_pdb: str,
        atomic_schema: str,
        retry_sql: Optional[list[str]] = None,
    ) -> dict:
        """SANC patch post-install step (Oracle readme): put KDD_BUS_DMN.TF_BUS_DMN_NM back.

        The BD/ECM 8.1.2.9 data model drops TF_BUS_DMN_NM; its values were saved in
        KDD_BUS_DMN_SANC (or KDD_BUS_DMN_TEMP) before that model upload. Sanctions (Transaction Filtering) needs
        the column, so after the SANC install.sh: add the column if missing, copy the
        values from that table (matched on BUS_DMN_CD) and verify every value landed.
        Idempotent. Neither table -> column is still added, copy skipped with a warning.

        ``retry_sql``: the installer's own statements that failed with ORA-00904 on this
        column (text taken from its log); re-run in the ATOMIC schema once the column exists.
        """
        retry_sql = [q.strip().rstrip(";").strip() for q in (retry_sql or []) if q and q.strip()]
        retry_block = ""
        if retry_sql:
            retry_block = f"alter session set current_schema = {(atomic_schema or '').strip().upper()};\n" + "".join(
                f"{q}\n;\nselect 'RETRY_OK_{i}' from dual;\n" for i, q in enumerate(retry_sql)
            ) + "commit;\n"
        logs: list[str] = []
        for label, value in (("SYS password", db_sys_password), ("Oracle SID", db_oracle_sid),
                             ("PDB", db_pdb), ("ATOMIC schema", atomic_schema)):
            if not (value or "").strip():
                return {"success": False, "logs": logs, "error": f"{label} is required"}
        if '"' in db_sys_password:
            return {"success": False, "logs": logs, "error": "SYS password must not contain a double quote"}
        for label, value in (("Oracle SID", db_oracle_sid), ("PDB", db_pdb), ("ATOMIC schema", atomic_schema)):
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_$#]*", value.strip()):
                return {"success": False, "logs": logs, "error": f"{label} '{value}' is not a valid Oracle name"}
        sid, pdb, atomic = db_oracle_sid.strip(), db_pdb.strip(), atomic_schema.strip().upper()

        sql_script = f"""#!/bin/bash
OH=$(grep -E "^{sid}:" /etc/oratab 2>/dev/null | head -1 | cut -d: -f2)
[ -z "$OH" ] && OH=$(grep -E '^[A-Za-z]' /etc/oratab 2>/dev/null | head -1 | cut -d: -f2)
[ -n "$OH" ] || {{ echo "ERROR: ORACLE_HOME not found in /etc/oratab"; exit 2; }}
export ORACLE_HOME="$OH" ORACLE_SID={shell_escape(sid)} PATH="$OH/bin:$PATH"
sqlplus -s /nolog <<'EOSQL'
whenever sqlerror exit 1
set heading off feedback off define off sqlblanklines on
connect sys/"{db_sys_password}" as sysdba
select 'SYS_LOGIN_OK' from dual;
alter session set container = {pdb};
-- after the container switch: serveroutput does not carry over into the PDB
set serveroutput on
declare
  n_col  number;
  n_tmp  number;
  n_rows number;
  n_bad  number;
  src    varchar2(30);
begin
  select count(*) into n_col from all_tab_columns
   where owner = '{atomic}' and table_name = 'KDD_BUS_DMN' and column_name = 'TF_BUS_DMN_NM';
  if n_col = 0 then
    execute immediate 'alter table {atomic}.KDD_BUS_DMN add TF_BUS_DMN_NM varchar2(20 CHAR)';
    dbms_output.put_line('COLUMN_ADDED');
  else
    dbms_output.put_line('COLUMN_PRESENT');
  end if;
  select count(*), min(table_name) into n_tmp, src from all_tables
   where owner = '{atomic}' and table_name in ('KDD_BUS_DMN_SANC', 'KDD_BUS_DMN_TEMP');
  if n_tmp = 0 then
    dbms_output.put_line('TEMP_MISSING');
    return;
  end if;
  execute immediate 'merge into {atomic}.KDD_BUS_DMN d
      using (select BUS_DMN_CD, TF_BUS_DMN_NM from {atomic}.' || src || ' where TF_BUS_DMN_NM is not null) t
      on (d.BUS_DMN_CD = t.BUS_DMN_CD)
      when matched then update set d.TF_BUS_DMN_NM = t.TF_BUS_DMN_NM';
  n_rows := sql%rowcount;
  commit;
  execute immediate 'select count(*) from {atomic}.' || src || ' t
      where t.TF_BUS_DMN_NM is not null
        and not exists (select 1 from {atomic}.KDD_BUS_DMN d
                         where d.BUS_DMN_CD = t.BUS_DMN_CD and d.TF_BUS_DMN_NM = t.TF_BUS_DMN_NM)'
    into n_bad;
  dbms_output.put_line('SOURCE=' || src);
  dbms_output.put_line('ROWS_COPIED=' || n_rows);
  dbms_output.put_line('MISSING_VALUES=' || n_bad);
end;
/
{retry_block}select 'TF_STEP_DONE' from dual;
set pages 0 lines 200
select 'VALUE ' || BUS_DMN_CD || ' = ' || TF_BUS_DMN_NM from {atomic}.KDD_BUS_DMN where TF_BUS_DMN_NM is not null;
exit
EOSQL
"""
        path = "/tmp/ofsaa_sanc_tf_bus_dmn.sh"
        write_cmd = (
            f"umask 077; cat > {path} << 'EOFSCRIPT'\n{sql_script}EOFSCRIPT\n"
            f"chmod 700 {path}; id oracle >/dev/null 2>&1 && chown oracle {path}"
        )
        run_cmd = f"bash {path}" if db_ssh_username == "oracle" else f"su - oracle -c 'bash {path}'"
        try:
            await self.ssh_service.execute_command(db_ssh_host, db_ssh_username, db_ssh_password, write_cmd, timeout=60)
            result = await self.ssh_service.execute_command(
                db_ssh_host, db_ssh_username, db_ssh_password, run_cmd, timeout=300
            )
        except Exception as exc:
            return {"success": False, "logs": logs,
                    "error": f"DB server step failed ({db_ssh_username}@{db_ssh_host}): {type(exc).__name__}: {exc}"}
        finally:
            try:
                await self.ssh_service.execute_command(
                    db_ssh_host, db_ssh_username, db_ssh_password, f"rm -f {path}", timeout=60
                )
            except Exception:
                pass

        out = result.get("stdout") or ""
        ora = re.findall(r"ORA-\d+[^\n]*", out + (result.get("stderr") or ""))
        if "SYS_LOGIN_OK" not in out:
            return {"success": False, "logs": logs,
                    "error": f"SYS login failed on {db_ssh_host} (SID {sid}): {ora[0] if ora else out.strip()[-200:]}"}
        if "TF_STEP_DONE" not in out:
            failed_retry = next((i for i in range(len(retry_sql)) if f"RETRY_OK_{i}" not in out), None)
            where = (f"re-running installer statement {failed_retry + 1}/{len(retry_sql)}"
                     if failed_retry is not None and ("COLUMN_ADDED" in out or "COLUMN_PRESENT" in out) else "TF_BUS_DMN_NM restore")
            return {"success": False, "logs": logs,
                    "error": f"{where} failed in {pdb}: {ora[0] if ora else out.strip()[-300:]}"}
        for i, q in enumerate(retry_sql):
            first = " ".join(q.split())[:120]
            logs.append(f"[OK] Re-ran installer statement {i + 1}/{len(retry_sql)}: {first}...")
        if "COLUMN_ADDED" in out:
            logs.append(f"[OK] Added {atomic}.KDD_BUS_DMN.TF_BUS_DMN_NM varchar2(20 CHAR)")
        else:
            logs.append(f"[OK] {atomic}.KDD_BUS_DMN.TF_BUS_DMN_NM already present")
        if "TEMP_MISSING" in out:
            logs.append(f"[WARN] {atomic}.KDD_BUS_DMN_SANC / KDD_BUS_DMN_TEMP not found - no values to copy back")
            return {"success": True, "logs": logs}
        copied = re.search(r"ROWS_COPIED=(\d+)", out)
        source = re.search(r"SOURCE=(\w+)", out)
        source_name = source.group(1) if source else "the backup table"
        missing = re.search(r"MISSING_VALUES=(\d+)", out)
        logs.append(f"[OK] Copied TF_BUS_DMN_NM from {source_name} ({copied.group(1) if copied else '?'} row(s))")
        for line in re.findall(r"^VALUE .*$", out, flags=re.M):
            logs.append(f"       {line.strip()}")
        if not missing or missing.group(1) != "0":
            return {"success": False, "logs": logs,
                    "error": f"TF_BUS_DMN_NM verify failed: {missing.group(1) if missing else '?'} value(s) from "
                             f"{source_name} not found in KDD_BUS_DMN (BUS_DMN_CD missing?)"}
        logs.append(f"[OK] Every TF_BUS_DMN_NM value from {source_name} is in KDD_BUS_DMN")
        return {"success": True, "logs": logs}

    async def prepare_aai_patch(
        self,
        host: str,
        username: str,
        password: str,
        *,
        kit_root: str,
        patch_zip_name: str,
        installer_script: str,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Unzip the (already inspected) AAI patch into the kit root and locate its installer."""
        inspected = await self.inspect_aai_patch_zip(
            host, username, password,
            kit_root=kit_root, patch_zip_name=patch_zip_name, installer_script=installer_script,
            on_output_callback=on_output_callback,
        )
        logs: list[str] = inspected.get("logs", [])
        if not inspected.get("success"):
            return {"success": False, "logs": logs, "error": inspected.get("error")}
        zip_path = inspected["zip_path"]
        installer_rel = inspected["installer_rel"]
        top_dirs = inspected["top_dirs"]
        kit = kit_root.rstrip("/")

        script = f"""#!/bin/bash
KIT={shell_escape(kit)}
ZIP={shell_escape(zip_path)}
[ -d "$KIT" ] || {{ echo "ERROR: kit root $KIT not found"; exit 2; }}
echo "Unzipping $ZIP into $KIT"
unzip -oq "$ZIP" -d "$KIT" || {{ echo "ERROR: unzip failed"; exit 3; }}
# Give the extracted files the same owner as the kit root (the installer runs as that user).
for d in {" ".join(shell_escape(d) for d in top_dirs)}; do
    [ -e "$KIT/$d" ] && chown -R --reference="$KIT" "$KIT/$d"
done
INST="$KIT"/{shell_escape(installer_rel)}
[ -f "$INST" ] || {{ echo "ERROR: $INST missing after unzip"; exit 4; }}
chmod 755 "$INST"
echo "INSTALLER_PATH=$INST"
ls -l "$INST"
"""
        result = await self._run_as_oracle_streamed(
            host, username, password, script, "/tmp/ofsaa_aai_extract.sh", "EXTRACT",
            as_root=True, on_output_callback=on_output_callback, timeout=1800,
        )
        logs.extend(result.get("logs", []))
        installer_path = next(
            (line.split("=", 1)[1].strip() for line in result.get("output", []) if line.startswith("INSTALLER_PATH=")),
            "",
        )
        if not result.get("success") or not installer_path:
            return {"success": False, "logs": logs, "error": result.get("error") or "Patch extraction failed"}
        logs.append(f"[OK] Patch extracted; installer ready: {installer_path}")
        return {"success": True, "logs": logs, "installer_path": installer_path}

    async def find_compat_jars(
        self,
        host: str,
        username: str,
        password: str,
        *,
        jar_names: list[str],
    ) -> dict:
        """Find each compatibility jar in the (already pulled) Git repo. Changes nothing.

        AAI 8.1.2.5.0 removes log4j 1.x, but FICHOME components (RealTimeFraud.jar)
        still need it; the jar is kept in Git and put back after the patch.
        """
        logs: list[str] = []
        if not jar_names:
            return {"success": True, "logs": logs, "jars": {}}
        if not Config.REPO_DIR:
            return {"success": False, "logs": logs, "error": "OFSAA_REPO_DIR is not set; cannot find compatibility jars"}
        for name in jar_names:
            if "/" in name or not name.endswith(".jar"):
                return {"success": False, "logs": logs, "error": f"Invalid compatibility jar name: {name!r}"}
        script = "; ".join(
            f"f=$(find {shell_escape(Config.REPO_DIR)} -maxdepth 6 -type f -name {shell_escape(n)} "
            f"! -path '*/.git/*' 2>/dev/null | head -1); "
            f"if [ -n \"$f\" ]; then echo \"JAR|{n}|$f|$(md5sum \"$f\" | cut -d' ' -f1)\"; "
            f"else echo \"MISSING|{n}\"; fi"
            for n in jar_names
        )
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(script)}", timeout=120
        )
        jars: dict[str, dict] = {}
        missing: list[str] = []
        for line in (result.get("stdout") or "").splitlines():
            parts = line.strip().split("|")
            if parts[0] == "JAR" and len(parts) == 4:
                jars[parts[1]] = {"path": parts[2], "md5": parts[3]}
                logs.append(f"[OK] Compatibility jar in Git: {parts[2]} (md5 {parts[3]})")
            elif parts[0] == "MISSING" and len(parts) == 2:
                missing.append(parts[1])
        if missing or len(jars) != len(jar_names):
            missing = missing or [n for n in jar_names if n not in jars]
            return {
                "success": False,
                "logs": logs,
                "error": f"Compatibility jar(s) not found in Git repo {Config.REPO_DIR}: {', '.join(missing)}",
            }
        return {"success": True, "logs": logs, "jars": jars}

    async def install_compat_jars(
        self,
        host: str,
        username: str,
        password: str,
        *,
        jars: dict[str, dict],
        target_dir: str,
        label: str,
    ) -> dict:
        """Copy the compatibility jars into ``target_dir`` (owner/permissions like the
        directory's other jars) and verify each copy by checksum."""
        logs: list[str] = []
        if not jars:
            return {"success": True, "logs": logs}
        lines = [
            "set -u",
            f"D={shell_escape(target_dir)}",
            '[ -d "$D" ] || { echo "ERROR: directory not found: $D"; exit 2; }',
        ]
        for name, info in jars.items():
            lines += [
                f"S={shell_escape(info['path'])}; N={shell_escape(name)}; M={shell_escape(info['md5'])}",
                'if [ -f "$D/$N" ] && [ "$(md5sum "$D/$N" | cut -d" " -f1)" = "$M" ]; then echo "PRESENT|$N"; '
                'else cp -f "$S" "$D/$N" && chown --reference="$D" "$D/$N" && chmod 775 "$D/$N" '
                '&& [ "$(md5sum "$D/$N" | cut -d" " -f1)" = "$M" ] && echo "COPIED|$N" || { echo "ERROR: copy failed: $N"; exit 3; }; fi',
            ]
        result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(chr(10).join(lines))}", timeout=120
        )
        out = result.get("stdout") or ""
        done = 0
        for line in out.splitlines():
            if line.startswith("COPIED|"):
                logs.append(f"[OK] {line[7:]} copied into {label} ({target_dir})")
                done += 1
            elif line.startswith("PRESENT|"):
                logs.append(f"[OK] {line[8:]} already in {label} ({target_dir})")
                done += 1
        if done != len(jars):
            err = next((l for l in out.splitlines() if l.startswith("ERROR")), "") or (result.get("stderr") or "").strip()
            return {"success": False, "logs": logs, "error": f"Could not place compatibility jars in {label}: {err}"}
        return {"success": True, "logs": logs}

    async def run_aai_patch_installer(
        self,
        host: str,
        username: str,
        password: str,
        *,
        installer_path: str,
        fic_home: str,
        java_home: str = "",
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_prompt_callback: Optional[Callable[[str], Any]] = None,
        timeout: int = 7200,
    ) -> dict:
        """Run the AAI patch installer (e.g. OFSAAIUpdate.sh) as oracle, then scan new logs for errors.

        ``java_home`` (optional): run the installer with this Java; needs ensure_java_override first."""
        inst_dir = os.path.dirname(installer_path)
        inst_name = os.path.basename(installer_path)
        marker = "/tmp/ofsaa_aai_patch_start.marker"
        try:
            java_export = self._java_env_export(java_home)
        except ValueError as exc:
            return {"success": False, "logs": [], "error": str(exc)}
        java_report = self._java_report_line(java_home)
        script = f"""#!/bin/bash
{java_export}
. "$HOME/.profile" >/dev/null 2>&1 || true
{java_report}
cd {shell_escape(inst_dir)} || {{ echo "ERROR: cannot cd to {inst_dir}"; exit 126; }}
chmod 755 {shell_escape(inst_name)}
touch {marker}
echo "Running ./{inst_name} in $(pwd)"
./{shell_escape(inst_name)}
RC=$?
echo "INSTALLER_EXIT_CODE=$RC"
exit $RC
"""
        result = await self._run_as_oracle_streamed(
            host, username, password, script, "/tmp/ofsaa_aai_run_patch.sh", "PATCH",
            on_output_callback=on_output_callback, on_prompt_callback=on_prompt_callback,
            timeout=timeout,
        )
        logs = result.get("logs", [])

        # Report errors from log files written during the run (patch folder + FIC_HOME).
        search_dirs = [os.path.dirname(inst_dir.rstrip("/")) or inst_dir, fic_home]
        log_cmd = (
            f"for d in {' '.join(shell_escape(d) for d in search_dirs)}; do "
            f"find \"$d\" -maxdepth 4 -type f \\( -name '*.log' -o -name '*.txt' \\) -newer {marker} 2>/dev/null; "
            "done | sort -u | while read -r f; do "
            "echo \"LOGFILE=$f\"; grep -Ein 'ORA-[0-9]+|fail|error' \"$f\" | tail -10; "
            f"done; rm -f {marker}"
        )
        log_check = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(log_cmd)}", timeout=300
        )
        for line in (log_check.get("stdout") or "").splitlines():
            if line.strip():
                logs.append(f"[PATCHLOG] {line.strip()}")

        if not result.get("success"):
            output = result.get("output", [])
            # The installer's own environment check runs before it changes anything.
            # When that check fails, nothing was patched -> no restore needed.
            if any(re.search(r"Environment check utility Status\s*:\s*FAIL", line, re.I) for line in output):
                failed_checks = [
                    line.strip() for line in output
                    if re.search(r"Status\s*:\s*FAIL", line, re.I)
                    and not re.search(r"(Validation Completed|utility Status)", line, re.I)
                ]
                return {
                    "success": False,
                    "no_changes": True,
                    "logs": logs,
                    "error": (
                        f"{inst_name} environment check failed (nothing was changed): "
                        + ("; ".join(failed_checks) or "see the log above")
                    ),
                }
            return {"success": False, "logs": logs, "error": result.get("error") or f"{inst_name} failed"}
        logs.append(f"[OK] {inst_name} completed (exit code 0)")
        return {"success": True, "logs": logs}

    async def clear_server_cache(
        self,
        host: str,
        username: str,
        password: str,
        *,
        weblogic_domain_home: str,
        server_name: str,
    ) -> dict:
        """Delete servers/<server_name>/tmp and cache. The server must be stopped."""
        logs: list[str] = []
        if await self._is_server_process_running(host, username, password, server_name):
            return {"success": False, "logs": logs, "error": f"{server_name} is running; stop it before clearing its cache"}
        server_dir = f"{weblogic_domain_home.rstrip('/')}/servers/{server_name}"
        cmd = (
            f"D={shell_escape(server_dir)}; "
            "[ -d \"$D\" ] || { echo SERVER_DIR_MISSING; exit 0; }; "
            "rm -rf \"$D/tmp\" \"$D/cache\" && echo CACHE_CLEARED"
        )
        result = await self.ssh_service.execute_command(host, username, password, cmd, timeout=600)
        out = result.get("stdout") or ""
        if "SERVER_DIR_MISSING" in out:
            return {"success": False, "logs": logs, "error": f"Server directory not found: {server_dir}"}
        if "CACHE_CLEARED" not in out:
            return {"success": False, "logs": logs, "error": f"Could not clear cache: {result.get('stderr')}"}
        logs.append(f"[OK] Deleted {server_dir}/tmp and {server_dir}/cache")
        return {"success": True, "logs": logs}

    async def _launch_detached_as_oracle(
        self,
        host: str,
        username: str,
        password: str,
        *,
        workdir: str,
        command_line: str,
        log_file: str,
    ) -> None:
        """Start a long-running server as oracle, fully detached (setsid + nohup).

        ``su`` can keep the SSH channel open after the background launch, so the
        launch is capped with ``timeout``; the detached server keeps running. The
        caller must poll for readiness — this method never raises.
        """
        inner = (
            ". \"$HOME/.profile\" >/dev/null 2>&1; "
            f"cd {shell_escape(workdir)} && "
            f"setsid nohup {command_line} > {shell_escape(log_file)} 2>&1 < /dev/null & "
            "echo LAUNCHED"
        )
        command = f"timeout 30 {self._as_oracle_cmd(username, inner)}"
        try:
            await self.ssh_service.execute_command(host, username, password, command, timeout=90)
        except Exception as exc:  # launch-only; readiness is verified by polling
            logger.warning("Detached launch of %s returned: %s", command_line, exc)

    async def start_weblogic_admin_server(
        self,
        host: str,
        username: str,
        password: str,
        *,
        weblogic_domain_home: str,
        weblogic_admin_url: str,
        admin_server_name: str,
        wait_seconds: int,
    ) -> dict:
        """Make sure the AdminServer is running and its port answers.

        The AdminServer counts as up only when its own JVM process
        (-Dweblogic.Name=<admin_server_name>) is running AND the admin port
        answers. A port answered by some other process (e.g. a managed server,
        when the Admin URL is wrong) is reported as an error.
        """
        logs: list[str] = []
        try:
            _scheme, admin_host, port = self._parse_admin_url(weblogic_admin_url)
        except ValueError as exc:
            return {"success": False, "logs": logs, "error": str(exc)}

        probe_cmd = f"timeout 2 bash -c 'cat < /dev/null > /dev/tcp/{admin_host}/{port}' 2>/dev/null"

        async def port_open() -> bool:
            res = await self.ssh_service.execute_command(
                host, username, password, f"{probe_cmd} && echo OPEN || echo CLOSED"
            )
            return "OPEN" in (res.get("stdout") or "")

        running = await self._is_server_process_running(host, username, password, admin_server_name)
        listening = await port_open()

        if running and listening:
            logs.append(f"[OK] {admin_server_name} is running and answering on {admin_host}:{port}")
            return {"success": True, "logs": logs, "started": False}

        if listening and not running:
            return {
                "success": False,
                "logs": logs,
                "error": (
                    f"{admin_host}:{port} is answering but no {admin_server_name} process is running. "
                    f"The Admin URL probably points at another server (e.g. a managed server); "
                    f"use the {admin_server_name} listen port."
                ),
            }

        started = False
        if not running:
            await self._launch_detached_as_oracle(
                host, username, password,
                workdir=weblogic_domain_home,
                command_line="bin/startWebLogic.sh",
                log_file="/tmp/ofsaa_adminserver_upgrade.log",
            )
            logs.append(f"[INFO] {admin_server_name} start launched (log: /tmp/ofsaa_adminserver_upgrade.log)")
            started = True
        else:
            logs.append(f"[INFO] {admin_server_name} process is running; waiting for {admin_host}:{port}")

        poll_cmd = (
            f"for i in $(seq 1 {int(wait_seconds)}); do "
            f"  if {probe_cmd}; then echo ADMIN_READY; exit 0; fi; "
            "  sleep 1; "
            "done; echo ADMIN_NOT_READY; exit 1"
        )
        poll = await self.ssh_service.execute_command(host, username, password, poll_cmd, timeout=int(wait_seconds) + 30)
        if "ADMIN_READY" not in (poll.get("stdout") or ""):
            return {"success": False, "logs": logs, "error": f"{admin_server_name} did not become ready on {admin_host}:{port}"}
        if not await self._is_server_process_running(host, username, password, admin_server_name):
            return {"success": False, "logs": logs, "error": f"{admin_host}:{port} answers but {admin_server_name} process is not running"}
        logs.append(f"[OK] {admin_server_name} ready on {admin_host}:{port}")
        return {"success": True, "logs": logs, "started": started}

    async def _ensure_nodemanager_running(
        self,
        host: str,
        username: str,
        password: str,
        *,
        weblogic_domain_home: str,
        wait_seconds: int = 120,
    ) -> dict:
        """Check Node Manager and start it if needed (needed to start a managed server)."""
        logs: list[str] = []
        props = f"{weblogic_domain_home}/nodemanager/nodemanager.properties"

        config_xml = f"{weblogic_domain_home}/config/config.xml"
        # Port from nodemanager.properties, else from the machine's <node-manager> block in config.xml.
        port_cmd = (
            f"P=$(grep -E '^[[:space:]]*ListenPort=' {shell_escape(props)} 2>/dev/null | tail -1 | cut -d'=' -f2 | tr -d ' \\r'); "
            "if [ -z \"$P\" ]; then "
            f"P=$(sed -n '/<node-manager>/,/<\\/node-manager>/p' {shell_escape(config_xml)} 2>/dev/null "
            "| grep -o '<listen-port>[0-9]*</listen-port>' | head -1 | tr -dc '0-9'); "
            "fi; echo \"$P\""
        )
        port_result = await self.ssh_service.execute_command(host, username, password, port_cmd)
        nm_port = (port_result.get("stdout") or "").strip().splitlines()
        nm_port = nm_port[0].strip() if nm_port else ""
        if not nm_port.isdigit():
            logs.append("[WARN] Node Manager port not found in nodemanager.properties or config.xml")
            return {"success": False, "logs": logs, "error": "Node Manager port not configured"}

        port_check = f"ss -ltn 2>/dev/null | awk '{{print $4}}' | grep -q ':{nm_port}$'"
        listening = await self.ssh_service.execute_command(host, username, password, port_check)
        if listening.get("success"):
            logs.append(f"[OK] Node Manager already listening on {nm_port}")
            return {"success": True, "logs": logs}

        logs.append(f"[INFO] Node Manager not listening on {nm_port}; starting it")
        await self._launch_detached_as_oracle(
            host, username, password,
            workdir=weblogic_domain_home,
            command_line="bin/startNodeManager.sh",
            log_file="/tmp/ofsaa_nodemanager.log",
        )

        poll_cmd = (
            f"for i in $(seq 1 {wait_seconds}); do "
            f"  if ss -ltn 2>/dev/null | awk '{{print $4}}' | grep -q ':{nm_port}$'; then "
            "      echo NM_READY; exit 0; fi; "
            "  sleep 1; "
            "done; echo NM_NOT_READY; exit 1"
        )
        poll = await self.ssh_service.execute_command(host, username, password, poll_cmd, timeout=wait_seconds + 30)
        if "NM_READY" in (poll.get("stdout") or ""):
            logs.append(f"[OK] Node Manager started on {nm_port}")
            return {"success": True, "logs": logs}

        logs.append(f"[WARN] Node Manager did not become ready on {nm_port}")
        return {"success": False, "logs": logs, "error": f"Node Manager not reachable on {nm_port}"}

    async def start_server_and_activate_app(
        self,
        host: str,
        username: str,
        password: str,
        *,
        weblogic_admin_url: str,
        weblogic_username: str,
        weblogic_password: str,
        weblogic_domain_home: str,
        admin_server_name: str,
        app_name: str,
        target_server: str,
        wlst_path: Optional[str] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        timeout: int = 3600,
    ) -> dict:
        """Bring the rebuilt application online on the target managed server.

        1. Start the target managed server if it is SHUTDOWN (it must end up RUNNING).
        2. ``redeploy`` the application so it runs the updated, re-exploded EAR
           (same deployment + source path, so no undeploy/deploy is needed).
        3. The application must reach STATE_ACTIVE on the target, otherwise
        ``startApplication`` is tried once and the step fails if it is still not active.

        Returns the target's listen settings so the caller can probe the app URL.
        """
        logs: list[str] = []
        wlst = wlst_path or await self._find_wlst_path(host, username, password, weblogic_domain_home)
        if not wlst:
            return {"success": False, "logs": logs, "error": f"wlst.sh not found for domain {weblogic_domain_home}"}

        nm_result = await self._ensure_nodemanager_running(
            host, username, password, weblogic_domain_home=weblogic_domain_home,
        )
        logs.extend(nm_result.get("logs", []))
        if not nm_result.get("success"):
            logs.append(f"[WARN] Node Manager not reachable; starting {target_server} may fail")

        s = self._wlst_str
        body = f"""
appName = {s(app_name)}
target = {s(target_server)}

domainConfig()
servers = [str(x.getName()) for x in cmo.getServers()]
if target not in servers:
    raise Exception('Target server ' + target + ' not found. Available servers: ' + ', '.join(servers))
app = cmo.lookupAppDeployment(appName)
if app is None:
    raise Exception('Application ' + appName + ' is not deployed in this domain')
appTargets = [str(t.getName()) for t in app.getTargets()]
if target not in appTargets:
    raise Exception(appName + ' is not targeted to ' + target + ' (targets: ' + ', '.join(appTargets) + ')')
srv = cmo.lookupServer(target)
print('APP_SOURCE_PATH=' + str(app.getSourcePath()))
print('TARGET_LISTEN_ADDRESS=' + str(srv.getListenAddress() or ''))
print('TARGET_LISTEN_PORT=' + str(srv.getListenPort()))
print('TARGET_LISTEN_PORT_ENABLED=' + str(srv.isListenPortEnabled()))
print('TARGET_SSL_PORT=' + str(srv.getSSL().getListenPort()))
print('TARGET_SSL_ENABLED=' + str(srv.getSSL().isEnabled()))

domainRuntime()
lifecycle = cmo.lookupServerLifeCycleRuntime(target)
st = str(lifecycle.getState())
print('State of ' + target + ': ' + st)
if st == 'SHUTDOWN':
    print('Starting ' + target)
    start(target, 'Server', block='true')
    st = str(lifecycle.getState())
    print('State of ' + target + ' after start: ' + st)
if st != 'RUNNING':
    raise Exception(target + ' is in state ' + st + '; expected RUNNING')

# Server is up: redeploy the application so it runs the updated (re-exploded) EAR.
# redeploy() keeps the same deployment and source path, so no undeploy/deploy is needed.
# FICHOME is large: a redeploy takes ~5.5 min, longer than WLST's default 5 min wait.
deployWaitMs = {self._APP_DEPLOY_TIMEOUT_MS}
print('Redeploying ' + appName + ' on ' + target + ' with the updated EAR (wait up to ' + str(deployWaitMs / 60000) + ' min)')
redeploy(appName, block='true', timeout=deployWaitMs)
print('Redeploy of ' + appName + ' completed')

def appState():
    domainRuntime()
    cd('/AppRuntimeStateRuntime/AppRuntimeStateRuntime')
    return str(cmo.getCurrentState(appName, target))

state = appState()
print('Application state of ' + appName + ' on ' + target + ': ' + state)
if state != 'STATE_ACTIVE':
    print('Application not active; calling startApplication')
    startApplication(appName, block='true', timeout=deployWaitMs)
    state = appState()
    print('Application state after startApplication: ' + state)
if state != 'STATE_ACTIVE':
    raise Exception(appName + ' is ' + state + ' on ' + target + ' (expected STATE_ACTIVE)')
print('APP_ACTIVE=' + appName)
"""
        program = self._wlst_program(
            body,
            weblogic_username=weblogic_username,
            weblogic_password=weblogic_password,
            weblogic_admin_url=weblogic_admin_url,
            admin_server_name=admin_server_name,
        )
        result = await self._run_wlst_script(
            host, username, password, wlst, program,
            on_output_callback=on_output_callback, timeout=timeout,
        )
        logs.extend(result.get("logs", []))
        if not result.get("success"):
            return {"success": False, "logs": logs, "error": result.get("error") or f"Could not activate {app_name}"}

        markers: dict[str, str] = {}
        for line in result.get("output", []):
            for key in (
                "APP_SOURCE_PATH", "TARGET_LISTEN_ADDRESS", "TARGET_LISTEN_PORT",
                "TARGET_LISTEN_PORT_ENABLED", "TARGET_SSL_PORT", "TARGET_SSL_ENABLED",
            ):
                if line.startswith(key + "="):
                    markers[key] = line.split("=", 1)[1].strip()
        logs.append(f"[OK] {app_name} is STATE_ACTIVE on {target_server}")
        return {"success": True, "logs": logs, "server_info": markers}

    async def verify_application_url(
        self,
        host: str,
        username: str,
        password: str,
        *,
        server_info: dict,
        weblogic_domain_home: str,
        app_name: str,
        timeout_seconds: int,
        on_output_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """Probe the application's context root over HTTP until it answers.

        URL parts come from the domain itself: the target server's listen
        address/port (from WLST) and the context root from the deployed
        application.xml / weblogic.xml. Success = HTTP 2xx/3xx/401/403.
        """
        logs: list[str] = []

        def info_true(key: str) -> bool:
            return str(server_info.get(key, "")).strip().lower() in ("1", "true")

        if info_true("TARGET_LISTEN_PORT_ENABLED"):
            scheme, port = "http", server_info.get("TARGET_LISTEN_PORT", "")
        elif info_true("TARGET_SSL_ENABLED"):
            scheme, port = "https", server_info.get("TARGET_SSL_PORT", "")
        else:
            return {"success": False, "logs": logs, "error": "Target server has no enabled listen port"}
        if not str(port).isdigit():
            return {"success": False, "logs": logs, "error": f"Could not read the target listen port ({port!r})"}
        url_host = (server_info.get("TARGET_LISTEN_ADDRESS") or "").strip() or host

        source = (server_info.get("APP_SOURCE_PATH") or "").strip()
        if not source:
            return {"success": False, "logs": logs, "error": "Could not read the application source path"}
        if not source.startswith("/"):
            source = f"{weblogic_domain_home.rstrip('/')}/{source}"
        ctx_cmd = (
            f"SRC={shell_escape(source)}; "
            "C=$(grep -ho '<context-root>[^<]*' \"$SRC/META-INF/application.xml\" 2>/dev/null | head -1 | sed 's/<context-root>//'); "
            "[ -z \"$C\" ] && C=$(grep -ho '<context-root>[^<]*' \"$SRC/WEB-INF/weblogic.xml\" 2>/dev/null | head -1 | sed 's/<context-root>//'); "
            "echo \"CTX=$C\""
        )
        ctx_result = await self.ssh_service.execute_command(
            host, username, password, f"bash -c {shell_escape(ctx_cmd)}"
        )
        ctx = ""
        for line in (ctx_result.get("stdout") or "").splitlines():
            if line.startswith("CTX="):
                ctx = line[4:].strip()
        ctx = (ctx or app_name).strip().strip("/")
        url = f"{scheme}://{url_host}:{port}/{ctx}/"
        logs.append(f"[INFO] Checking application URL: {url}")
        if on_output_callback is not None:
            forwarded = on_output_callback(f"[INFO] Checking application URL: {url}")
            if inspect.isawaitable(forwarded):
                await forwarded

        probe = (
            f"END=$(( $(date +%s) + {int(timeout_seconds)} )); "
            "while :; do "
            f"  CODE=$(curl -k -s -o /dev/null -m 20 -w '%{{http_code}}' {shell_escape(url)}); "
            "  case \"$CODE\" in 2??|3??|401|403) echo \"HTTP_OK=$CODE\"; exit 0;; esac; "
            "  if [ $(date +%s) -ge $END ]; then echo \"HTTP_FAIL=$CODE\"; exit 1; fi; "
            "  sleep 10; "
            "done"
        )
        result = await self.ssh_service.execute_command(
            host, username, password, probe, timeout=int(timeout_seconds) + 60
        )
        out = result.get("stdout") or ""
        ok = re.search(r"HTTP_OK=(\d+)", out)
        if ok:
            logs.append(f"[OK] {url} answered HTTP {ok.group(1)}")
            return {"success": True, "logs": logs, "url": url}
        bad = re.search(r"HTTP_FAIL=(\d*)", out)
        code = bad.group(1) if bad and bad.group(1) else "no response"
        return {
            "success": False,
            "logs": logs,
            "error": f"{url} did not answer correctly within {timeout_seconds}s (last HTTP status: {code})",
        }

    # ============== COMBINED DATASOURCE + APP DEPLOYMENT (SINGLE WLST SESSION) ==============

    async def create_datasources_and_deploy_app(
        self,
        host: str,
        username: str,
        password: str,
        admin_url: str,
        weblogic_username: str,
        weblogic_password: str,
        datasources: list[dict] | None = None,
        deploy_app_enabled: bool = False,
        deploy_app_path: str | None = None,
        deploy_app_target_server: str | None = None,
        wl_home: str | None = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:
        """
        Create all datasources AND deploy FICHOME.ear in a SINGLE WLST session.
        
        - Connects to WebLogic once
        - Deletes + recreates each datasource (idempotent)
        - Tests all datasource connection pools
        - Undeploys + deploys FICHOME.ear (if enabled)
        - Disconnects once
        
        Much faster than running separate WLST sessions per datasource.
        """
        logs: list[str] = []
        ds_list = datasources or []

        await self._call_subtask_callback(
            on_subtask_callback,
            f"[WLST] Creating {len(ds_list)} datasource(s)"
            + (" + deploying FICHOME" if deploy_app_enabled else "")
            + " in single WLST session"
        )

        # ── Build datasource definitions block for WLST Python ──
        ds_defs = "datasources = [\n"
        for ds in ds_list:
            targets = ds.get("targets", [])
            if isinstance(targets, str):
                targets = [t.strip() for t in targets.split(",") if t.strip()]
            targets_str = ", ".join(f"'{t}'" for t in targets)
            ds_defs += f"""    {{
        'dsName': '{ds["ds_name"]}',
        'jndiName': '{ds["jndi_name"]}',
        'dbUrl': '{ds["db_url"]}',
        'dbUser': '{ds["db_user"]}',
        'dbPassword': '{ds["db_password"]}',
        'targets': [{targets_str}]
    }},
"""
        ds_defs += "]\n"

        # ── Build app deployment block ──
        deploy_block = ""
        if deploy_app_enabled and deploy_app_path and deploy_app_target_server:
            deploy_block = f"""
# ================================================================
# APPLICATION DEPLOYMENT: FICHOME
# ================================================================
print('')
print('===== APPLICATION DEPLOYMENT =====')

appName = 'FICHOME'
appPath = '{deploy_app_path}'
targetServer = '{deploy_app_target_server}'

# ---- STEP 1: Force remove any existing FICHOME deployment ----
print('Checking for existing ' + appName + ' deployment...')
try:
    domainConfig()
    cd('/AppDeployments')
    existingApps = ls(returnMap='true')
    if appName in existingApps:
        print('Found existing ' + appName + '. Removing it...')
except:
    print('Could not list deployments, will try force undeploy anyway.')

# Always try to stop + undeploy regardless of detection
try:
    stopApplication(appName, block='true')
    print('Stopped ' + appName + '.')
except:
    pass

try:
    undeploy(appName, block='true')
    print('Undeployed ' + appName + ' successfully.')
except:
    print('No existing ' + appName + ' to undeploy (clean state).')

# ---- STEP 2: Deploy (same as manual working script) ----
print('Deploying: ' + appName + ' -> ' + targetServer)
print('Path: ' + appPath)

deployFailed = False
try:
    edit()
    startEdit()
    deploy(appName=appName, path=appPath, targets=targetServer)
    save()
    activate()
    print('Application ' + appName + ' deployed successfully to ' + targetServer)
except Exception, e:
    errMsg = str(e)
    try:
        cancelEdit('y')
    except:
        pass
    print('WARNING: Deployment issue: ' + errMsg)
    print('Check WebLogic Console -> Deployments for actual status.')

# ---- STEP 3: Start application (move from Installed -> Active) ----
try:
    startApplication(appName, block='true')
    print('Application ' + appName + ' started successfully - now servicing all requests.')
except Exception, e:
    print('WARNING: Could not start application: ' + str(e))
    print('You may need to start it manually from WebLogic Console.')
"""

        # ── Build complete WLST Python script ──
        # Two-phase approach: Phase 1 deletes all existing DS + activates (cleans ghost refs),
        # Phase 2 creates fresh DS + activates (clean config.xml, no orphans)
        wlst_script = f"""from java.lang import String
import jarray
from java.lang import Thread
from javax.management import ObjectName
import traceback

adminUrl  = '{admin_url}'
username  = '{weblogic_username}'
password  = '{weblogic_password}'

{ds_defs}

dsNames = [ds['dsName'] for ds in datasources]

# ================================================================
# CONNECT
# ================================================================
print('Connecting to WebLogic at ' + adminUrl + '...')
connect(username, password, adminUrl)

# ================================================================
# CANCEL ANY STALE EDIT SESSION
# ================================================================
try:
    edit()
    cancelEdit('y')
    print('Cancelled stale edit session.')
except:
    print('No stale edit session to cancel.')

# ================================================================
# PHASE 1: DELETE ALL EXISTING DATASOURCES
# ================================================================
if len(datasources) > 0:
    print('')
    print('===== PHASE 1: DELETE EXISTING DATASOURCES =====')
    edit()
    startEdit()

    cd('/JDBCSystemResources')
    existing = ls(returnMap='true')
    deleteCount = 0

    for dsName in dsNames:
        if dsName in existing:
            print('Deleting datasource: ' + dsName)
            delete(dsName, 'JDBCSystemResource')
            cd('/JDBCSystemResources')
            deleteCount += 1
        else:
            print('Datasource ' + dsName + ' does not exist, skip delete.')

    if deleteCount > 0:
        save()
        activate()
        print('Phase 1 complete: Deleted ' + str(deleteCount) + ' datasource(s) and activated.')
    else:
        print('No existing datasources to delete.')
        cancelEdit('y')

    # ================================================================
    # PHASE 2: CREATE FRESH DATASOURCES
    # ================================================================
    print('')
    print('===== PHASE 2: CREATE FRESH DATASOURCES =====')
    edit()
    startEdit()

    for ds in datasources:
        dsName   = ds['dsName']
        jndiName = ds['jndiName']
        dbUrl    = ds['dbUrl']
        dbUser   = ds['dbUser']
        dbPassword = ds['dbPassword']
        targets  = ds['targets']

        print('')
        print('--- Creating datasource: ' + dsName + ' ---')
        cd('/')
        cmo.createJDBCSystemResource(dsName)

        cd('/JDBCSystemResources/' + dsName + '/JDBCResource/' + dsName)
        cmo.setName(dsName)

        # JNDI
        cd('/JDBCSystemResources/' + dsName + '/JDBCResource/' + dsName + '/JDBCDataSourceParams/' + dsName)
        set('JNDINames', jarray.array([String(jndiName)], String))

        # Driver params
        cd('/JDBCSystemResources/' + dsName +
           '/JDBCResource/' + dsName +
           '/JDBCDriverParams/' + dsName)
        set('Url', dbUrl)
        set('DriverName', 'oracle.jdbc.OracleDriver')
        cmo.setPassword(dbPassword)

        # Username property
        cd('/JDBCSystemResources/' + dsName +
           '/JDBCResource/' + dsName +
           '/JDBCDriverParams/' + dsName + '/Properties/' + dsName)
        try:
            cmo.createProperty('user')
        except:
            pass
        cd('Properties/user')
        set('Value', dbUser)

        # Connection pool
        cd('/JDBCSystemResources/' + dsName +
           '/JDBCResource/' + dsName +
           '/JDBCConnectionPoolParams/' + dsName)
        set('InitialCapacity', 0)
        set('MaxCapacity', 10)
        set('TestTableName', 'SQL ISVALID')

        # Target assignment
        cd('/JDBCSystemResources/' + dsName)
        targetList = []
        for t in targets:
            t = t.strip()
            if not t:
                continue
            print('  Targeting: ' + t)
            serverMBean = getMBean('/Servers/' + t)
            if serverMBean is not None:
                targetList.append(serverMBean.getObjectName())
            else:
                print('  WARNING: Server ' + t + ' not found, skipping')
        if len(targetList) > 0:
            set('Targets', jarray.array(targetList, ObjectName))
        else:
            print('  WARNING: No valid targets found for ' + dsName)

        print('Datasource ' + dsName + ' configured.')

    save()
    activate()
    print('')
    print('Phase 2 complete: All datasources created and activated.')

    # ================================================================
    # TEST DATASOURCE POOLS
    # ================================================================
    print('')
    print('Waiting 10 seconds for MBean registration...')
    Thread.sleep(10000)

    print('')
    print('===== TESTING DATASOURCE CONNECTIONS =====')
    serverConfig()
    domainRuntime()

    runningSrv = []
    try:
        cd('/ServerRuntimes')
        rawList = ls(returnMap='true')
        for item in rawList:
            runningSrv.append(str(item))
        print('Running servers: ' + str(runningSrv))
    except Exception, e:
        print('WARNING: Could not list ServerRuntimes: ' + str(e))

    passCount = 0
    failCount = 0
    skipCount = 0

    for ds in datasources:
        dsName  = ds['dsName']
        targets = ds['targets']

        for targetServer in targets:
            targetServer = targetServer.strip()
            label = dsName + ' on ' + targetServer

            if targetServer not in runningSrv:
                print('SKIP  - ' + label + ' (server not running)')
                skipCount += 1
                continue

            try:
                cd('/ServerRuntimes/' + targetServer +
                   '/JDBCServiceRuntime/' + targetServer +
                   '/JDBCDataSourceRuntimeMBeans/' + dsName)
                cmo.testPool()
                print('OK    - ' + label)
                passCount += 1
            except Exception, e:
                print('FAIL  - ' + label + ': ' + str(e))
                failCount += 1

    print('')
    print('--- Test Summary ---')
    print('Passed : ' + str(passCount))
    print('Failed : ' + str(failCount))
    print('Skipped: ' + str(skipCount))
{deploy_block}
# ================================================================
# DISCONNECT
# ================================================================
print('')
print('Disconnecting from WebLogic...')
disconnect()
exit()
"""

        # ── Write WLST script to remote and execute ──
        script_path = "/tmp/wlst_ds_deploy_$$.py"
        wrapper_script = f"""#!/bin/bash
set -e

source /home/oracle/.profile >/dev/null 2>&1 || true

WLST=$(find /u01 -name wlst.sh 2>/dev/null | grep -i wlserver | head -1)
if [ -z "$WLST" ]; then
    echo "ERROR: wlst.sh not found under /u01"
    exit 1
fi
echo "Using WLST: $WLST"

TMP_WLST="/tmp/wlst_combined_$$.py"

cat <<'WLSTEOF' > "$TMP_WLST"
{wlst_script}
WLSTEOF

echo "Executing combined WLST script..."
"$WLST" "$TMP_WLST"
RET=$?

rm -f "$TMP_WLST"
exit $RET
"""

        wrapper_path = "/tmp/wlst_combined_deploy.sh"
        write_cmd = f"cat > {wrapper_path} << 'EOFSCRIPT'\n{wrapper_script}EOFSCRIPT\nchmod 755 {wrapper_path}"

        write_result = await self.ssh_service.execute_command(
            host, username, password, write_cmd, get_pty=True
        )
        if not write_result.get("success"):
            error_msg = f"Failed to write WLST script: {write_result.get('stderr')}"
            logs.append(f"[ERROR] {error_msg}")
            return {"success": False, "logs": logs, "error": error_msg}

        # Execute as oracle user
        exec_cmd = (
            f"bash {wrapper_path}"
            if username == "oracle"
            else f"su - oracle -c 'bash {wrapper_path}'"
        )

        captured_lines: list[str] = []
        pending = ""

        async def wlst_output_collector(text: str) -> None:
            nonlocal pending
            if not text:
                return
            pending += text.replace("\r", "\n")
            parts = pending.split("\n")
            for line in parts[:-1]:
                cleaned = line.strip()
                if cleaned:
                    captured_lines.append(cleaned)
                    prefixed = f"[WLST] {cleaned}"
                    logs.append(prefixed)
                    await self._call_output_callback(on_output_callback, prefixed)
            pending = parts[-1]

        result = await self.ssh_service.execute_interactive_command(
            host, username, password, exec_cmd,
            on_output_callback=wlst_output_collector,
            timeout=1800,
        )
        tail = pending.strip()
        if tail:
            captured_lines.append(tail)

        # Cleanup
        await self.ssh_service.execute_command(
            host, username, password, f"rm -f {wrapper_path}"
        )

        if not result.get("success"):
            error_detail = "WLST combined datasource/deploy failed"
            if captured_lines:
                error_detail = f"WLST failed: {captured_lines[-1][:120]}"
            logs.append(f"[ERROR] {error_detail}")
            return {"success": False, "logs": logs, "error": error_detail}

        # Check captured output for deploy failure markers
        deploy_failed = any("DEPLOY_FAILED:" in line for line in captured_lines)
        if deploy_failed:
            error_detail = "FICHOME deployment failed"
            for line in captured_lines:
                if "DEPLOY_FAILED:" in line:
                    error_detail = line
                    break
            logs.append(f"[ERROR] {error_detail}")
            return {"success": False, "logs": logs, "error": error_detail}

        logs.append("[OK] All datasources created"
                     + (" and FICHOME deployed" if deploy_app_enabled else "")
                     + " successfully")
        return {"success": True, "logs": logs}

    # ============== WEBLOGIC DATASOURCE CREATION (SINGLE) ==============

    async def create_weblogic_datasource(
        self,
        host: str,
        username: str,
        password: str,
        admin_url: str,
        weblogic_username: str,
        weblogic_password: str,
        ds_name: str,
        jndi_name: str,
        db_url: str,
        db_user: str,
        db_password: str,
        targets: list[str],
        wl_home: Optional[str] = None,
        on_output_callback: Optional[Callable[[str], Any]] = None,
        on_subtask_callback: Optional[Callable[[str], Any]] = None,
    ) -> dict:

        logs: list[str] = []

        await self._call_subtask_callback(
            on_subtask_callback, f"[DATASOURCE] Creating datasource: {ds_name}"
        )

        targets_csv = ",".join(t.strip() for t in targets)

        script_content = f"""#!/bin/bash
set -e

source /home/oracle/.profile >/dev/null 2>&1 || true

WLST=$(find /u01 -name wlst.sh 2>/dev/null | grep -i wlserver | head -1)
if [ -z "$WLST" ]; then
    echo "ERROR: WLST not found via find /u01 -name wlst.sh | grep -i wlserver"
    exit 1
fi
echo "Using WLST: $WLST"

TMP_WLST="/tmp/create_ds_{ds_name}_$$.py"

cat <<'WLSTEOF' > "$TMP_WLST"
from java.lang import String
import jarray
from javax.management import ObjectName

adminUrl  = '{admin_url}'
username  = '{weblogic_username}'
password  = '{weblogic_password}'

dsName   = '{ds_name}'
jndiName = '{jndi_name}'

dbUrl      = '{db_url}'
dbUser     = '{db_user}'
dbPassword = '{db_password}'
driver     = 'oracle.jdbc.OracleDriver'

targets = '{targets_csv}'.split(',')

print('Connecting to WebLogic...')
connect(username, password, adminUrl)

# Cancel any stale edit session
try:
    edit()
    cancelEdit('y')
    print('Cancelled stale edit session.')
except:
    print('No stale edit session to cancel.')

# Phase 1: Delete existing datasource
print('')
print('===== PHASE 1: DELETE EXISTING DATASOURCE =====')
edit()
startEdit()

cd('/JDBCSystemResources')
if dsName in ls(returnMap='true'):
    print('Deleting existing datasource: ' + dsName)
    delete(dsName, 'JDBCSystemResource')
    save()
    activate()
    print('Phase 1 complete: Deleted ' + dsName)
else:
    print('Datasource ' + dsName + ' does not exist, skip delete.')
    cancelEdit('y')

# Phase 2: Create fresh datasource
print('')
print('===== PHASE 2: CREATE FRESH DATASOURCE =====')
edit()
startEdit()

print('Creating datasource: ' + dsName)
cd('/')
cmo.createJDBCSystemResource(dsName)

cd('/JDBCSystemResources/' + dsName + '/JDBCResource/' + dsName)
cmo.setName(dsName)

# JNDI
cd('/JDBCSystemResources/' + dsName + '/JDBCResource/' + dsName + '/JDBCDataSourceParams/' + dsName)
set('JNDINames', jarray.array([String(jndiName)], String))

# Driver params
cd('/JDBCSystemResources/' + dsName +
   '/JDBCResource/' + dsName +
   '/JDBCDriverParams/' + dsName)

set('Url', dbUrl)
set('DriverName', driver)
cmo.setPassword(dbPassword)

# Username property
cd('/JDBCSystemResources/' + dsName +
   '/JDBCResource/' + dsName +
   '/JDBCDriverParams/' + dsName + '/Properties/' + dsName)

try:
    cmo.createProperty('user')
except:
    pass

cd('Properties/user')
set('Value', dbUser)

# Pool params
cd('/JDBCSystemResources/' + dsName +
   '/JDBCResource/' + dsName +
   '/JDBCConnectionPoolParams/' + dsName)

set('InitialCapacity', 0)
set('MaxCapacity', 10)
set('TestTableName', 'SQL ISVALID')

# Targeting
cd('/JDBCSystemResources/' + dsName)

targetList = []
for t in targets:
    t = t.strip()
    if not t:
        continue
    print('Targeting datasource to: ' + t)
    serverMBean = getMBean('/Servers/' + t)
    if serverMBean is not None:
        targetList.append(serverMBean.getObjectName())
    else:
        print('WARNING: Server ' + t + ' not found, skipping')

if len(targetList) > 0:
    set('Targets', jarray.array(targetList, ObjectName))
else:
    print('WARNING: No valid targets found')

save()
activate()

print('Datasource created successfully.')

# Test datasource
domainRuntime()
for t in targets:
    try:
        print('Testing datasource on ' + t)
        cd('/ServerRuntimes/' + t +
           '/JDBCServiceRuntime/' + t +
           '/JDBCDataSourceRuntimeMBeans/' + dsName)
        print('Test result: ' + str(cmo.testPool()))
    except:
        print('Test failed on ' + t)

disconnect()
exit()
WLSTEOF

echo "Executing WLST..."
"$WLST" "$TMP_WLST"

rm -f "$TMP_WLST"
echo "Datasource {ds_name} completed."
"""

        script_path = f"/tmp/create_ds_{ds_name}.sh"

        write_cmd = f"""cat > {script_path} << 'EOF'
{script_content}
EOF
chmod 755 {script_path}
"""

        write_result = await self.ssh_service.execute_command(
            host, username, password, write_cmd, get_pty=True
        )

        if not write_result.get("success"):
            return {"success": False, "logs": ["Script write failed"]}

        exec_cmd = (
            f"bash {script_path}"
            if username == "oracle"
            else f"su - oracle -c 'bash {script_path}'"
        )

        result = await self.ssh_service.execute_interactive_command(
            host,
            username,
            password,
            exec_cmd,
            on_output_callback=on_output_callback,
            timeout=600,
        )

        await self.ssh_service.execute_command(
            host, username, password, f"rm -f {script_path}"
        )

        if not result.get("success"):
            return {"success": False, "logs": ["Datasource creation failed"]}

        return {"success": True, "logs": [f"Datasource {ds_name} created successfully"]}

    # ============== CALLBACK HELPERS ==============

    async def _call_subtask_callback(
        self,
        callback: Optional[Callable[[str], Any]],
        message: str,
    ) -> None:
        """Helper to call subtask callback safely."""
        if callback is not None:
            try:
                result = callback(message)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                pass

    async def _call_output_callback(
        self,
        callback: Optional[Callable[[str], Any]],
        message: str,
    ) -> None:
        """Helper to call output callback safely."""
        if callback is not None:
            try:
                result = callback(message)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                pass