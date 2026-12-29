import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.patch_order import CRR_PATCH_ORDER, CRR_PATCH_ORDER_81212, check_patch_order

IDS = [pid for pid, _ in CRR_PATCH_ORDER]


def test_first_patch_needs_nothing():
    assert check_patch_order("38708811", set())["success"]


def test_blocks_until_earlier_patches_recorded():
    result = check_patch_order("37515870", set())
    assert not result["success"] and "38708811" in result["error"]
    assert check_patch_order("37515870", {"38708811"})["success"]


def test_sanc_is_not_required_for_crr():
    applied = set(IDS[:-1]) - {"37586943"}
    assert check_patch_order("37344204", applied)["success"]


def test_skip_allows_missing_but_never_excluded_patch():
    assert check_patch_order("37025880", set(), skip_order_check=True)["success"]
    assert not check_patch_order("37538920", set(), skip_order_check=True)["success"]


def _save_tf(stdout):
    import asyncio
    from services.installer import InstallerService

    class Ssh:
        commands = []

        async def execute_command(self, host, user, password, command, **kwargs):
            self.commands.append(command)
            return {"success": True, "stdout": stdout, "stderr": ""}

    installer = InstallerService.__new__(InstallerService)
    installer.ssh_service = Ssh()
    result = asyncio.run(installer.save_tf_bus_dmn_nm(
        db_ssh_host="db", db_ssh_username="root", db_ssh_password="x", db_sys_password="y",
        db_oracle_sid="CDB", db_pdb="PDB1", atomic_schema="atomic",
    ))
    return result, installer.ssh_service.commands


def test_save_tf_bus_dmn_reports_saved_values_and_removes_script():
    result, commands = _save_tf("SYS_LOGIN_OK\nSAVED=1\nTF_SAVE_DONE\n")
    assert result["success"] and "ATOMIC.KDD_BUS_DMN_SANC" in result["logs"][0]
    assert commands[-1].startswith("rm -f ")


def test_save_tf_bus_dmn_fails_on_sql_error():
    result, _ = _save_tf("SYS_LOGIN_OK\nORA-20001: copy does not match\n")
    assert not result["success"] and "ORA-20001" in result["error"]


def test_81212_order_needs_only_base_chain_not_81209():
    # 8.1.2.9 patches are not required for 8.1.2.12.
    applied = {"38708811", "37515870"}
    assert not check_patch_order("38681161", applied, version="8.1.2.12")["success"]
    applied |= {"37529329", "37529337"}
    assert check_patch_order("38681161", applied, version="8.1.2.12")["success"]
    assert not check_patch_order("39073828", applied, version="8.1.2.12")["success"]
    applied.add("38681161")
    assert check_patch_order("39073828", applied, version="8.1.2.12")["success"]


def test_81212_full_chain_and_optional_sanc():
    ids = [pid for pid, _ in CRR_PATCH_ORDER_81212]
    applied = set(ids[:-1]) - {"39107415"}  # SANC not installed
    result = check_patch_order("39694032", applied, version="8.1.2.12")
    assert result["success"]
    assert any("39107415" in line for line in result["logs"] if "WARN" in line)


def test_default_version_is_81209():
    assert not check_patch_order("37025880", set())["success"]
    assert not check_patch_order("37025880", set(), version="8.1.2.9")["success"]


def test_patch_config_fills_placeholder_values_by_token():
    from services.installer import InstallerService as OFSAAInstaller
    template = (
        '<UserInteractions>'
        '<Variable name="SCHEMA_OUT_XML_PATH">##SCHEMA_OUT_XML_PATH##</Variable>'
        '<Variable name="SCORING_PROTOCOL_SERVER_PORT">##SCORING_PROTOCOL_SERVER_PORT##</Variable>'
        '<Variable name="COMM_LOG_PATH">##COMM_LOG_PATH##</Variable>'
        '<Variable name="BIG_DATA_ENABLE">##BIG_DATA_ENABLE##</Variable>'
        '</UserInteractions>'
    )
    values = {"schema_output_path": "/x/out.xml", "scoring_url": "10.0.0.1:8080", "comm_log_path": "/logs/kyc",
              "big_data_enable": "FALSE", "template_only": True}
    built = OFSAAInstaller._build_patch_config_xml(template, values)
    assert "error" not in built
    assert ">10.0.0.1:8080<" in built["xml"] and ">/logs/kyc<" in built["xml"]
    values["comm_log_path"] = ""
    assert "COMM_LOG_PATH" in OFSAAInstaller._build_patch_config_xml(template, values)["error"]


def _commons_logging(state_out: str, apply: bool):
    import asyncio
    from services.installer import InstallerService

    class FakeSSH:
        async def execute_command(self, *a, **k):
            return {"success": True, "stdout": state_out, "stderr": ""}

    svc = InstallerService.__new__(InstallerService)
    svc.ssh_service = FakeSSH()
    return asyncio.run(svc.fix_commons_logging("h", "u", "p", lib_dir="/lib", apply=apply))


def test_commons_logging_states():
    both = _commons_logging("STATE|1|1\nREMOVED\n", True)
    assert both["success"] and "removed" in both["logs"][0]
    assert "nothing to do" in _commons_logging("STATE|1|0\n", True)["logs"][0]
    only_new = _commons_logging("STATE|0|1\n", False)
    assert not only_new["success"] and "1.1.3" in only_new["error"]
    assert not _commons_logging("MISSING_DIR\n", False)["success"]


def test_81212_backup_stays_editable():
    from schemas.installation import UpgradeRequest
    base = dict(
        host="h", username="u", password="p", patch_id="37529329",
        patch_zip_name="p37529329_81200_Generic.zip",
        db_sys_password="x", db_ssh_host="d", db_ssh_username="root", db_ssh_password="x",
        db_oracle_sid="S", db_pdb_name="P", db_jdbc_service="svc",
        schema_atomic_schema_name="A", schema_config_schema_name="C",
        weblogic_domain_home="/d", weblogic_admin_url="t3://x:1", weblogic_username="w",
        weblogic_password="w", target_server="MS1",
    )
    req = UpgradeRequest(**base, patch_version="8.1.2.12", backup_before_patch=False, restore_on_failure=False)
    # The user's choice is kept: unticking the backup is allowed for 8.1.2.12.
    assert not req.backup_before_patch and not req.restore_on_failure
    on = UpgradeRequest(**base, patch_version="8.1.2.12", backup_before_patch=True)
    assert on.backup_before_patch
    # With the backup ticked the DB fields are still required.
    import pytest
    bad = {k: v for k, v in base.items() if k != "db_sys_password"}
    with pytest.raises(Exception, match="db_sys_password"):
        UpgradeRequest(**bad, patch_version="8.1.2.12", backup_before_patch=True)


def test_single_ficserver_command_keeps_the_listener_and_avoids_self_match():
    from services.installer import InstallerService as OFSAAInstaller
    cmd = OFSAAInstaller._single_ficserver_command()
    assert "[F]ICServer" in cmd and "pgrep" not in cmd  # ps, since pgrep misses the long command line
    assert 'ss -ltnp' in cmd and 'kill -15' in cmd  # only non-listening duplicates are stopped


def test_params_conf_script_sets_only_the_two_lines_and_validates():
    import pytest
    from services.installer import InstallerService as I
    s = I._params_conf_script("/u01/kit/OFS_AAI/params.conf", "weblogic", "14.1.2", required=True)
    assert "WEBSERVER_TYPE=WEBLOGIC" in s and "WEBSERVER_VERSION=14.1.2" in s
    assert "sed -i" in s and s.count("sed -i") == 2          # in place: keeps owner and permissions
    assert "LINES_NOT_FOUND" in s and "NO_FILE" in s           # refuses to guess when the file differs
    for bad_type, bad_ver in (("IIS", "14.1.2"), ("WEBLOGIC", "14.1; rm -rf /"), ("WEBLOGIC", ""), ("WEBLOGIC", "abc")):
        with pytest.raises(ValueError):
            I._params_conf_script("/x", bad_type, bad_ver, required=True)


def test_webserver_defaults_and_required_patches():
    from schemas.installation import UpgradeRequest
    from services.installer import InstallerService as I
    assert I.WEBSERVER_PARAMS_REQUIRED == {"38681161", "39073828", "39025972", "39107415"}
    f = UpgradeRequest.model_fields
    assert f["webserver_type"].default == "WEBLOGIC" and f["webserver_version"].default == "14.1.2"


def test_installer_java_default_and_validation():
    import pytest
    from schemas.installation import UpgradeRequest
    assert UpgradeRequest.model_fields["installer_java_home"].default == "/u01/oracle/Middleware/jdk-17.0.17"
    base = {
        "host": "h", "username": "u", "password": "p", "weblogic_domain_home": "/d", "weblogic_admin_url": "t3://x:7100",
        "weblogic_username": "w", "weblogic_password": "w", "target_server": "OFSAA_MS1",
    }
    assert UpgradeRequest(**base).installer_java_home == "/u01/oracle/Middleware/jdk-17.0.17"
    # a bad path is rejected, an empty value (keep the profile's Java) is allowed
    for bad in ("jdk-17", "/u01/../x", "/u01/jdk 17", "/u01/jdk;rm"):
        with pytest.raises(Exception):
            UpgradeRequest(**base, installer_java_home=bad)
    assert UpgradeRequest(**base, installer_java_home="").installer_java_home == ""


def test_java_override_profile_block_is_guarded_and_set_at_run_time_only():
    from services.installer import InstallerService as I
    block = I._java_override_profile_block()
    assert block.startswith(I.JAVA_OVERRIDE_MARK)
    assert 'if [ -n "${OFSAA_INSTALLER_JAVA_HOME:-}" ]' in block      # inert unless the variable is set
    assert '-x "${OFSAA_INSTALLER_JAVA_HOME}/bin/java"' in block       # never points at a missing Java
    assert 'JAVA_BIN="${OFSAA_INSTALLER_JAVA_HOME}/bin"; export JAVA_BIN' in block
    assert block.rstrip().endswith("fi")
    assert I._java_env_export("") == "" and I._java_report_line("") == ""
    assert I._java_env_export("/u01/oracle/Middleware/jdk-17.0.17") == \
        "export OFSAA_INSTALLER_JAVA_HOME='/u01/oracle/Middleware/jdk-17.0.17'"
    import pytest
    with pytest.raises(ValueError):
        I._java_env_export("/u01/x; reboot")


def test_installer_scripts_export_java_before_the_profile_is_sourced():
    import asyncio
    from services.installer import InstallerService as I

    captured = {}

    class FakeSSH:
        async def execute_command(self, host, user, pw, cmd, **kw):
            captured["cmd"] = cmd
            return {"success": True, "stdout": "", "stderr": ""}

    inst = I.__new__(I)
    inst.ssh_service = FakeSSH()

    async def fake_stream(host, user, pw, script, path, label, **kw):
        captured["aai"] = script
        return {"success": True, "logs": [], "output": []}
    inst._run_as_oracle_streamed = fake_stream
    asyncio.run(inst.run_aai_patch_installer(
        "h", "u", "p", installer_path="/k/OFS_AAI/OFSAAIUpdate.sh", fic_home="/f",
        java_home="/u01/oracle/Middleware/jdk-17.0.17"))
    s = captured["aai"]
    assert s.index("OFSAA_INSTALLER_JAVA_HOME") < s.index('. "$HOME/.profile"') < s.index("Installer Java:")

    asyncio.run(inst.run_aai_patch_installer("h", "u", "p", installer_path="/k/OFS_AAI/OFSAAIUpdate.sh", fic_home="/f"))
    assert "OFSAA_INSTALLER_JAVA_HOME" not in captured["aai"]            # no Java given -> script unchanged
