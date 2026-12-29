"""
BD / ECM / SANC installation router.

Endpoints:
    POST   /start
    GET    /status/{task_id}
    GET    /tasks
    GET    /logs/{task_id}/full
    GET    /logs/{task_id}/tail
    POST   /test-connection
    GET    /rollback
    GET    /checkpoint
    DELETE /checkpoint
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime
from typing import Optional

from services import patch_order
from services.utils import shell_escape

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from core.config import AaiPatchSteps, InstallationSteps, UpgradeSteps
from core.task_manager import task_manager as tm
from core.dependencies import create_installation_service
from core.prompt_helpers import (
    make_osc_prompt_callback,
    make_envcheck_prompt_callback,
    make_setup_prompt_callback,
)
from schemas.installation import (
    InstallationRequest,
    InstallationResponse,
    InstallationStatus,
    PatchListRequest,
    UpgradeRequest,
)
from services.ssh_service import SSHService

router = APIRouter()
logger = logging.getLogger(__name__)


# ── Endpoints ────────────────────────────────────────────────────────────────

@router.post("/start", response_model=InstallationResponse)
async def start_installation(request: InstallationRequest):
    try:
        task_id = str(uuid.uuid4())

        tm.latest_request_cache["request"] = request.dict()
        tm.latest_request_cache["task_id"] = task_id
        tm.latest_request_cache["error"] = None

        tm.register_task(
            task_id,
            InstallationStatus(
                task_id=task_id,
                status="started",
                current_step="Initializing connection",
                current_module="BD_PACK",
                progress=0,
                logs=[
                    f"[INFO] Installation started (task {task_id[:8]})",
                    f"[INFO] Target: {request.host}",
                ],
            ),
        )
        tm.save_task_context(task_id, request=request.dict())

        asyncio_task = asyncio.create_task(run_installation_process(task_id, request))
        tm.register_asyncio_task(task_id, asyncio_task)

        return InstallationResponse(
            task_id=task_id,
            status="started",
            message="Installation process initiated",
        )
    except Exception as exc:
        logger.exception("Failed to start installation")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/upgrade", response_model=InstallationResponse)
async def start_upgrade(request: UpgradeRequest):
    """Start a patch workflow (separate from install/addon flows).

    patch_type "bd_patch" -> install.sh + PatchConfig.xml; "aai_ml_patch" -> OFSAAIUpdate.sh.
    """
    try:
        task_id = str(uuid.uuid4())
        is_aai = request.patch_type == "aai_ml_patch"
        module = AaiPatchSteps.MODULE if is_aai else "UPGRADE"
        label = "AAI ML patch" if is_aai else "BD patch upgrade"

        request_payload = request.model_dump() if hasattr(request, "model_dump") else request.dict()
        tm.latest_request_cache["request"] = request_payload
        tm.latest_request_cache["task_id"] = task_id
        tm.latest_request_cache["error"] = None

        tm.register_task(
            task_id,
            InstallationStatus(
                task_id=task_id,
                status="started",
                current_step="Initializing upgrade",
                current_module=module,
                progress=0,
                logs=[
                    f"[INFO] {label} started (task {task_id[:8]})",
                    f"[INFO] Target: {request.host}",
                    f"[INFO] Patch: {request.patch_id}",
                ],
            ),
        )
        tm.save_task_context(task_id, request=request_payload)

        runner = _execute_aai_patch if is_aai else _execute_upgrade
        asyncio_task = asyncio.create_task(runner(task_id, request))
        tm.register_asyncio_task(task_id, asyncio_task)

        return InstallationResponse(
            task_id=task_id,
            status="started",
            message="Upgrade process initiated",
        )
    except Exception as exc:
        logger.exception("Failed to start upgrade")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/patches")
async def list_patches(request: PatchListRequest):
    """List the patch zips in the GitLab repo's PATCH/ folder (pulls first; read-only)."""
    svc = create_installation_service()
    try:
        result = await svc.installer.list_repo_patches(request.host, request.username, request.password)
    except Exception as exc:
        logger.exception("Listing patches failed")
        raise HTTPException(status_code=502, detail=f"Could not list patches: {type(exc).__name__}: {exc}") from exc
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error") or "No patches found")
    return result


@router.get("/status/{task_id}", response_model=InstallationStatus)
async def get_installation_status(task_id: str):
    task = tm.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Installation task not found")
    return task


@router.get("/tasks")
async def list_installation_tasks():
    return {"tasks": list(tm.tasks.values())}


@router.get("/logs/{task_id}/full", response_class=PlainTextResponse)
async def get_full_logs(task_id: str):
    logs = await tm.logs.read_all_logs(task_id)
    return PlainTextResponse(content="\n".join(logs), media_type="text/plain; charset=utf-8")


@router.get("/logs/{task_id}/tail")
async def get_tail_logs(task_id: str, n: int = 50):
    logs = await tm.logs.read_last_n_logs(task_id, n)
    return {"task_id": task_id, "log_lines": logs, "total_lines": len(logs), "limit": n}


@router.post("/test-connection")
async def test_connection(request: InstallationRequest):
    ssh_service = SSHService()
    last_result: dict = {"success": False, "error": "SSH connection failed"}
    for attempt in range(1, 4):
        result = await ssh_service.test_connection(request.host, request.username, request.password)
        if result.get("success"):
            return {**result, "attempt": attempt}
        last_result = result
        if attempt < 3:
            await asyncio.sleep(1)
    return {**last_result, "attempt": 3}


@router.get("/rollback")
async def rollback():
    if not tm.latest_request_cache.get("request"):
        raise HTTPException(
            status_code=404,
            detail="No cached request found. No previous installation attempt or cache cleared.",
        )
    return {
        "success": True,
        "cached_request": tm.latest_request_cache["request"],
        "previous_error": tm.latest_request_cache.get("error"),
        "message": "Returning cached request values from previous run. You can modify and resubmit.",
    }


@router.get("/checkpoint")
async def get_checkpoint():
    if not tm.bd_checkpoint.get("completed"):
        raise HTTPException(
            status_code=404,
            detail="No BD Pack checkpoint found. BD Pack has not completed successfully yet.",
        )
    return {
        "success": True,
        "bd_pack_completed": True,
        "host": tm.bd_checkpoint.get("host"),
        "task_id": tm.bd_checkpoint.get("task_id"),
        "timestamp": tm.bd_checkpoint.get("timestamp"),
        "cached_request": tm.bd_checkpoint.get("request"),
        "message": "BD Pack checkpoint is available. You can resume ECM installation using resume_from_checkpoint=true.",
    }


@router.delete("/checkpoint")
async def clear_checkpoint():
    tm.clear_bd_checkpoint()
    return {"success": True, "message": "BD Pack checkpoint cleared."}


@router.delete("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str):
    """Cancel a running task — kills SSH, stops async worker."""
    task = tm.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    cancelled = await tm.cancel_task(task_id, "Cancelled by user")
    if not cancelled:
        raise HTTPException(status_code=400, detail=f"Task is not running (status={task.status})")
    return {"success": True, "task_id": task_id, "message": "Task cancelled"}


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _ssh_connect(task_id: str, svc, host: str, username: str, password: str) -> bool:
    """Try SSH connection with 3 retries. Returns True on success."""
    for attempt in range(1, 4):
        await tm.append_output(task_id, f"[INFO] SSH connection attempt {attempt}/3")
        connection = await svc.ssh_service.test_connection(host, username, password)
        if connection.get("success"):
            await tm.append_output(task_id, "[OK] SSH connection established")
            return True
        if attempt < 3:
            await tm.append_output(task_id, "[WARN] SSH connection failed. Retrying...")
            await asyncio.sleep(1)
    error_msg = connection.get("error", "SSH connection failed after 3 attempts")
    await tm.append_output(task_id, f"[ERROR] {error_msg}")
    await tm.update_status(task_id, "failed", "SSH connection failed")
    return False


class _PatchRun:
    """Shared plumbing for the patch workflows: step updates, failures, backup and restore."""

    def __init__(self, task_id: str, request: UpgradeRequest, steps_cls, module: str):
        import posixpath

        self.task_id = task_id
        self.request = request
        self.steps = steps_cls.STEP_NAMES
        self.progress = steps_cls.PROGRESS_VALUES
        self.restore_step_name = steps_cls.RESTORE_STEP_NAME
        self.module = module
        self.svc = create_installation_service()
        self.installer = self.svc.installer
        self.backup: dict = {}
        self.app_backup_source = (
            request.app_backup_source or posixpath.dirname(request.fic_home.rstrip("/"))
        ).rstrip("/")
        self.app_backup_dir = (request.app_backup_dir or posixpath.dirname(self.app_backup_source)).rstrip("/")

    @property
    def ssh(self) -> tuple[str, str, str]:
        return self.request.host, self.request.username, self.request.password

    async def set_step(self, index: int) -> None:
        await tm.append_output(self.task_id, f"[STEP] {self.steps[index]}")
        await tm.update_status(self.task_id, "running", self.steps[index], self.progress[index], module=self.module)

    async def complete(self) -> None:
        last = len(self.steps) - 1
        await self.set_step(last)
        await tm.update_status(self.task_id, "completed", self.steps[last], self.progress[last], module=self.module)

    async def forward(self, line: str) -> None:
        await tm.append_output(self.task_id, line)

    async def emit_logs(self, result: dict) -> None:
        for line in result.get("logs", []):
            await tm.append_output(self.task_id, line)

    async def fail(self, message: str, error: Optional[str] = None) -> None:
        task = tm.get_task(self.task_id)
        if task:
            task.status = "failed"
            task.error = error or message
        await tm.append_output(self.task_id, f"[ERROR] {message}")
        if error and error != message:
            await tm.append_output(self.task_id, f"[ERROR] {error}")
        await tm.update_status(self.task_id, "failed", module=self.module)

    async def run_step(self, result: dict, step_label: str) -> bool:
        await self.emit_logs(result)
        if not result.get("success"):
            await self.fail(f"{step_label} failed", result.get("error"))
            return False
        return True

    def cancelled(self) -> bool:
        return tm.is_cancelled(self.task_id)

    async def check_crr_order(self) -> bool:
        """CRR environments only: earlier patches must be recorded on the server."""
        if not self.request.crr_base_installed:
            return True
        read = await patch_order.read_applied_patches(self.svc.ssh_service, *self.ssh)
        if not read.get("success"):
            await self.fail("CRR patch order check failed", read.get("error"))
            return False
        result = patch_order.check_patch_order(
            self.request.patch_id, read["applied"], skip_order_check=self.request.skip_patch_order_check,
            version=self.request.patch_version,
        )
        return await self.run_step(result, "CRR patch order check")

    async def record_crr_patch(self) -> None:
        """Called once no later failure can restore the pre-patch state."""
        if not self.request.crr_base_installed:
            return
        result = await patch_order.record_applied_patch(self.svc.ssh_service, *self.ssh, self.request.patch_id)
        if result.get("success"):
            await self.forward(f"[OK] Recorded patch {self.request.patch_id} as applied")
        else:
            await self.forward(
                f"[WARN] Patch {self.request.patch_id} is applied but could not be recorded: {result.get('error')}"
            )

    async def check_dirs(self, required_dirs: dict[str, str]) -> bool:
        check_cmd = "; ".join(
            f"if [ -d {shell_escape(path)} ]; then echo 'OKATE:{label}'; "
            f"else echo 'MISSING:{label}:{path}'; fi"
            for label, path in required_dirs.items()
        )
        check = await self.svc.ssh_service.execute_command(*self.ssh, check_cmd, timeout=120)
        out_lines = (check.get("stdout") or "").splitlines()
        missing = [line.strip() for line in out_lines if line.strip().startswith("MISSING:")]
        found = [line.strip() for line in out_lines if line.strip().startswith("OKATE:")]
        if missing or not check.get("success"):
            details = missing[0] if missing else (check.get("stderr") or "prerequisite check failed")
            await self.fail(f"Prerequisite check failed: {details}")
            return False
        for line in found:
            await self.forward(f"[OK] Found {line.split('OKATE:', 1)[1]}")
        return True

    async def check_disk_space(self, installer_copy_dirs: tuple[str, ...] = ()) -> bool:
        """Runs before anything is stopped, so a full disk never leaves the app down."""
        result = await self.installer.check_upgrade_disk_space(
            *self.ssh,
            source_dir=self.app_backup_source,
            backup_dir=self.app_backup_dir,
            include_backup=self.request.backup_before_patch,
            installer_copy_dirs=installer_copy_dirs,
        )
        return await self.run_step(result, "Disk space check")

    async def take_backup(self) -> bool:
        """Pre-patch app archive + DB schema export (only when backup_before_patch)."""
        request = self.request
        if not request.backup_before_patch:
            await self.forward("[WARN] Pre-patch backup disabled; a failed patch will not be rolled back")
            return True
        app_backup = await self.installer.backup_upgrade_application(
            *self.ssh,
            source_dir=self.app_backup_source,
            backup_dir=self.app_backup_dir,
            backup_tag=request.backup_tag,
            patch_id=request.patch_id,
            on_output_callback=self.forward,
        )
        if not await self.run_step(app_backup, "Application backup"):
            return False
        db_backup = await self.svc.recovery.backup_db_schemas(
            *self.ssh,
            db_sys_password=request.db_sys_password,
            db_jdbc_service=request.db_jdbc_service,
            db_oracle_sid=request.db_oracle_sid,
            schema_config_schema_name=request.schema_config_schema_name,
            schema_atomic_schema_name=request.schema_atomic_schema_name,
            db_ssh_host=request.db_ssh_host,
            db_ssh_username=request.db_ssh_username,
            db_ssh_password=request.db_ssh_password,
            backup_tag=request.backup_tag,
            on_log=self.forward,
        )
        if not db_backup.get("success"):
            await self.fail("DB schema backup failed", db_backup.get("error"))
            return False
        self.backup = {"archive": app_backup["archive"], "dump_prefix": db_backup.get("dump_prefix")}
        await self.forward(
            f"[OK] Pre-upgrade backup ready (app: {self.backup['archive']}, db dump: {self.backup['dump_prefix']})"
        )
        return True

    async def restore_pre_upgrade(self) -> bool:
        """Put the application + DB back to the pre-patch backup. Returns True on success."""
        request = self.request
        await tm.append_output(self.task_id, f"[STEP] {self.restore_step_name}")
        await tm.update_status(self.task_id, "running", self.restore_step_name, module=self.module)
        ok = True

        app_restore = await self.installer.restore_upgrade_application(
            *self.ssh,
            source_dir=self.app_backup_source,
            archive=self.backup["archive"],
            on_output_callback=self.forward,
        )
        await self.emit_logs(app_restore)
        if not app_restore.get("success"):
            await self.forward(f"[ERROR] Application restore failed: {app_restore.get('error')}")
            ok = False
        else:
            # The domain's exploded EAR may already hold patched files; re-explode the restored EAR.
            reexplode = await self.installer.rebuild_and_explode_ear(
                *self.ssh,
                ficweb_dir=request.ficweb_dir,
                weblogic_domain_home=request.weblogic_domain_home,
                app_name=request.app_name,
                ant_script=request.ant_script,
                run_build=False,
                on_output_callback=self.forward,
            )
            await self.emit_logs(reexplode)
            if not reexplode.get("success"):
                await self.forward(f"[ERROR] Re-exploding restored EAR failed: {reexplode.get('error')}")
                ok = False

        db_restore = await self.svc.recovery.restore_db_schemas(
            *self.ssh,
            db_sys_password=request.db_sys_password,
            db_jdbc_service=request.db_jdbc_service,
            db_oracle_sid=request.db_oracle_sid,
            db_ssh_host=request.db_ssh_host,
            db_ssh_username=request.db_ssh_username,
            db_ssh_password=request.db_ssh_password,
            backup_tag=request.backup_tag,
            schemas=[request.schema_atomic_schema_name, request.schema_config_schema_name],
            dump_prefix=self.backup.get("dump_prefix"),
            schema_password=request.schema_password,
            on_log=self.forward,
        )
        if not db_restore.get("success"):
            await self.forward(f"[ERROR] DB schema restore failed: {db_restore.get('error')}")
            ok = False

        if ok:
            await self.forward("[OK] Pre-upgrade state restored; starting services again")
            ok = await self.bring_up_after_restore()
        return ok

    async def bring_up_after_restore(self) -> bool:
        """Start OFSAA services, AdminServer and the target server; activate the app; check its URL."""
        request = self.request
        start_result = await self.installer.run_startofsaa_script(*self.ssh, on_output_callback=self.forward)
        await self.emit_logs(start_result)
        if not start_result.get("success"):
            await self.forward(f"[ERROR] startofsaa.sh after restore failed: {start_result.get('error')}")
            return False
        running = await self.installer.wait_for_ofsaa_services(
            *self.ssh, patterns=self.service_patterns(), want_running=True,
            wait_seconds=request.service_start_wait_seconds,
        )
        await self.emit_logs(running)
        if not running.get("success"):
            await self.forward(f"[ERROR] OFSAA services after restore: {running.get('error')}")
            return False
        admin_result = await self.installer.start_weblogic_admin_server(
            *self.ssh,
            weblogic_domain_home=request.weblogic_domain_home,
            weblogic_admin_url=request.weblogic_admin_url,
            admin_server_name=request.admin_server_name,
            wait_seconds=request.admin_start_timeout_seconds,
        )
        await self.emit_logs(admin_result)
        if not admin_result.get("success"):
            await self.forward(f"[ERROR] AdminServer after restore: {admin_result.get('error')}")
            return False
        activate = await self.installer.start_server_and_activate_app(
            *self.ssh,
            weblogic_admin_url=request.weblogic_admin_url,
            weblogic_username=request.weblogic_username,
            weblogic_password=request.weblogic_password,
            weblogic_domain_home=request.weblogic_domain_home,
            admin_server_name=request.admin_server_name,
            app_name=request.app_name,
            target_server=request.target_server,
            wlst_path=request.wlst_path,
            on_output_callback=self.forward,
        )
        await self.emit_logs(activate)
        if not activate.get("success"):
            await self.forward(f"[ERROR] {request.app_name} after restore: {activate.get('error')}")
            return False
        url = await self.installer.verify_application_url(
            *self.ssh,
            server_info=activate.get("server_info", {}),
            weblogic_domain_home=request.weblogic_domain_home,
            app_name=request.app_name,
            timeout_seconds=request.app_health_timeout_seconds,
            on_output_callback=self.forward,
        )
        await self.emit_logs(url)
        if not url.get("success"):
            await self.forward(f"[ERROR] Application URL after restore: {url.get('error')}")
            return False
        await self.forward(f"[OK] {request.app_name} is back up on the pre-upgrade version")
        return True

    def service_patterns(self) -> dict[str, Optional[str]]:
        return {
            "FICServer": self.request.ficserver_process_pattern,
            "ICC server": self.request.icc_process_pattern,
            "Agent": self.request.agent_process_pattern,
        }

    async def patch_failed(self, step_label: str, result: dict) -> None:
        """Failure while patching: restore the pre-patch backup if one was taken.

        Failures flagged ``no_changes`` (e.g. the installer's own environment check,
        or "patch already applied") changed nothing, so they never trigger a restore.
        """
        await self.emit_logs(result)
        error = result.get("error")
        if result.get("no_changes"):
            await self.fail(f"{step_label} failed; nothing was changed, so no restore is needed", error)
            return
        if self.backup and self.request.restore_on_failure:
            await self.forward(f"[ERROR] {step_label} failed: {error}")
            restored = await self.restore_pre_upgrade()
            outcome = (
                "restored to the pre-upgrade backup and services restarted"
                if restored else "restore or restart did not complete - see the errors above"
            )
            await self.fail(f"{step_label} failed; {outcome}", error)
        else:
            await self.fail(f"{step_label} failed", error)

    async def start_app_and_verify(
        self, activate_index: int, verify_index: int, admin_index: Optional[int] = None
    ) -> bool:
        """AdminServer up -> start target + redeploy app -> STATE_ACTIVE -> URL answers.

        ``admin_index`` gives the AdminServer check its own tracker step; without it the
        check runs as part of the activate step.
        """
        request = self.request
        await self.set_step(admin_index if admin_index is not None else activate_index)
        admin_result = await self.installer.start_weblogic_admin_server(
            *self.ssh,
            weblogic_domain_home=request.weblogic_domain_home,
            weblogic_admin_url=request.weblogic_admin_url,
            admin_server_name=request.admin_server_name,
            wait_seconds=request.admin_start_timeout_seconds,
        )
        if not await self.run_step(admin_result, "AdminServer start"):
            return False
        if self.cancelled():
            return False
        if admin_index is not None:
            await self.set_step(activate_index)
        activate_result = await self.installer.start_server_and_activate_app(
            *self.ssh,
            weblogic_admin_url=request.weblogic_admin_url,
            weblogic_username=request.weblogic_username,
            weblogic_password=request.weblogic_password,
            weblogic_domain_home=request.weblogic_domain_home,
            admin_server_name=request.admin_server_name,
            app_name=request.app_name,
            target_server=request.target_server,
            wlst_path=request.wlst_path,
            on_output_callback=self.forward,
        )
        if not await self.run_step(activate_result, "Application redeploy"):
            return False

        await self.set_step(verify_index)
        url_result = await self.installer.verify_application_url(
            *self.ssh,
            server_info=activate_result.get("server_info", {}),
            weblogic_domain_home=request.weblogic_domain_home,
            app_name=request.app_name,
            timeout_seconds=request.app_health_timeout_seconds,
            on_output_callback=self.forward,
        )
        return await self.run_step(url_result, "Application URL check")


async def _execute_upgrade(task_id: str, request: UpgradeRequest) -> None:
    """Execute the BD / ECM patch workflow (install.sh + PatchConfig.xml) asynchronously."""
    import posixpath

    run = _PatchRun(task_id, request, UpgradeSteps, "UPGRADE")
    installer = run.installer
    try:
        await tm.update_status(task_id, "running", "Connecting to target server", 0, module=run.module)
        if not await _ssh_connect(task_id, run.svc, *run.ssh):
            return

        # ── Step 1: prerequisites ───────────────────────────────────────────
        await run.set_step(0)
        try:
            installer._parse_admin_url(request.weblogic_admin_url)
        except ValueError as exc:
            await run.fail(f"Invalid Admin URL: {exc}")
            return
        required_dirs = {
            "kit root": request.kit_root,
            "ficweb": request.ficweb_dir,
            "FICServer bin": request.fic_server_bin,
            "WebLogic domain": request.weblogic_domain_home,
        }
        if request.backup_before_patch:
            required_dirs["backup source"] = run.app_backup_source
        if not await run.check_dirs(required_dirs) or run.cancelled():
            return
        if not await run.check_crr_order() or run.cancelled():
            return
        if not await run.check_disk_space() or run.cancelled():
            return

        # Everything below is checked BEFORE anything is stopped (app stays up on failure).
        # DB grants the installer needs (V_$PARAMETER for IS_RAC, CTX_DDL for ECM text
        # indexes, ...): given as SYS when the DB fields are filled in.
        db_fields = (
            request.db_ssh_host, request.db_ssh_username, request.db_ssh_password,
            request.db_sys_password, request.db_oracle_sid, request.db_jdbc_service,
            request.schema_config_schema_name,
        )
        if request.restore_tf_bus_dmn_nm and not (
            all((v or "").strip() for v in db_fields) and (request.schema_atomic_schema_name or "").strip()
        ):
            await run.fail(
                "SANC TF_BUS_DMN_NM step needs the DB fields: DB SSH host/user/password, SYS password, "
                "Oracle SID, PDB, CONFIG and ATOMIC schema"
            )
            return
        if all((v or "").strip() for v in db_fields):
            db_prereq = await installer.ensure_aai_db_prerequisites(
                db_ssh_host=request.db_ssh_host,
                db_ssh_username=request.db_ssh_username,
                db_ssh_password=request.db_ssh_password,
                db_sys_password=request.db_sys_password,
                db_oracle_sid=request.db_oracle_sid,
                db_pdb=request.db_jdbc_service,
                config_schema=request.schema_config_schema_name,
                atomic_schema=request.schema_atomic_schema_name,
            )
            if not await run.run_step(db_prereq, "Database grants") or run.cancelled():
                return
        else:
            await run.forward(
                "[WARN] DB fields not filled in: skipping the SYS grants check "
                "(V_$PARAMETER, DBMS_REDACT, CTX_DDL). The installer may fail if they are missing."
            )
        # Jars some patches remove but FICHOME still needs (log4j 1.x): must be in Git.
        compat = await installer.find_compat_jars(*run.ssh, jar_names=request.compat_jars)
        if not await run.run_step(compat, "Compatibility jars check") or run.cancelled():
            return
        compat_jars = compat.get("jars", {})
        webroot_lib = posixpath.join(request.ficweb_dir, "webroot", "WEB-INF", "lib")
        exploded_lib = posixpath.join(
            request.weblogic_domain_home, "applications",
            f"{request.app_name}.ear", f"{request.app_name}.war", "WEB-INF", "lib",
        )

        config_values = {
            "schema_output_path": request.schema_output_path,
            "execute_pre_post_scripts": request.execute_pre_post_scripts,
            "fsdf_upload_model": request.fsdf_upload_model,
            "data_cm_tbsp": request.data_cm_tbsp,
            "idx_cm_tbsp": request.idx_cm_tbsp,
            "big_data_enable": request.big_data_enable,
            "scoring_url": request.scoring_url,
            "comm_log_path": request.comm_log_path,
            "rr_upload_model": request.rr_upload_model,
            "rrs_data_tbsp": request.rrs_data_tbsp,
            "rrs_index_tbsp": request.rrs_index_tbsp,
            "template_only": request.patch_config_template_only,
        }
        config_check = await installer.check_patch_config(
            *run.ssh, kit_root=request.kit_root, patch_zip_name=request.patch_zip_name,
            config_values=config_values,
        )
        if not await run.run_step(config_check, "PatchConfig.xml check") or run.cancelled():
            return
        if request.patch_id in installer.COMMONS_LOGGING_PATCHES:
            # Read-only, before anything is stopped (CRR 8.1.2.12 pre-installation step 6).
            cl_check = await installer.fix_commons_logging(
                *run.ssh, lib_dir=webroot_lib, apply=False, label="ficweb lib"
            )
            if not await run.run_step(cl_check, "commons-logging check") or run.cancelled():
                return

        # ── Step 2: stop target managed server + services, keep FICServer ──
        await run.set_step(1)
        stop_result = await installer.stop_services_keep_ficserver(
            *run.ssh,
            target_server=request.target_server,
            weblogic_admin_url=request.weblogic_admin_url,
            weblogic_username=request.weblogic_username,
            weblogic_password=request.weblogic_password,
            weblogic_domain_home=request.weblogic_domain_home,
            admin_server_name=request.admin_server_name,
            admin_start_timeout_seconds=request.admin_start_timeout_seconds,
            wlst_path=request.wlst_path,
            on_output_callback=run.forward,
        )
        if not await run.run_step(stop_result, "Stopping services") or run.cancelled():
            return

        # ── Step 3: pre-patch backup (optional) ─────────────────────────────
        await run.set_step(2)
        if not await run.take_backup() or run.cancelled():
            return

        # ── Step 4: extract patch + permissions + PatchConfig.xml ──────────
        await run.set_step(3)
        prepare_result = await installer.prepare_upgrade_patch(
            *run.ssh,
            kit_root=request.kit_root,
            patch_id=request.patch_id,
            patch_zip_name=request.patch_zip_name,
            config_values=config_values,
            on_output_callback=run.forward,
        )
        # Nothing has been changed yet (only extraction), so no restore is needed.
        if not await run.run_step(prepare_result, "Preparing patch"):
            return
        if request.patch_version == "8.1.2.12":
            params_result = await installer.apply_params_conf(
                *run.ssh,
                path=f"{request.kit_root.rstrip('/')}/{request.patch_id}/conf/params.conf",
                patch_id=request.patch_id,
                web_type=request.webserver_type,
                web_version=request.webserver_version,
            )
            if not await run.run_step(params_result, "Setting web server in params.conf"):
                return
        installer_java = ""
        if (request.patch_version == "8.1.2.12" and request.installer_java_home
                and request.patch_id in installer.WEBSERVER_PARAMS_REQUIRED):
            java_result = await installer.ensure_java_override(*run.ssh, java_home=request.installer_java_home)
            if not await run.run_step(java_result, "Preparing installer Java"):
                return
            installer_java = request.installer_java_home

        # ── Step 5: PatchConfig.xml (written in prepare step) ───────────────
        await run.set_step(4)
        await run.forward("[OK] PatchConfig.xml configured")
        if run.cancelled():
            return

        # ── Step 6: run the patch installer ─────────────────────────────────
        await run.set_step(5)
        # Sanctions: clear TF_BUS_DMN_NM (after saving it) or the model upload fails.
        if request.patch_id in installer.TF_BUS_DMN_MODEL_PATCHES:
            saved = await installer.save_tf_bus_dmn_nm(
                db_ssh_host=request.db_ssh_host,
                db_ssh_username=request.db_ssh_username,
                db_ssh_password=request.db_ssh_password,
                db_sys_password=request.db_sys_password,
                db_oracle_sid=request.db_oracle_sid,
                db_pdb=request.db_jdbc_service,
                atomic_schema=request.schema_atomic_schema_name,
            )
            if not saved.get("success"):
                await run.patch_failed("Saving TF_BUS_DMN_NM", {**saved, "no_changes": True})
                return
            await run.emit_logs(saved)
        if request.patch_id in installer.COMMONS_LOGGING_PATCHES:
            cl_fix = await installer.fix_commons_logging(
                *run.ssh, lib_dir=webroot_lib, apply=True, label="ficweb lib"
            )
            if not cl_fix.get("success"):
                await run.patch_failed("commons-logging step", {**cl_fix, "no_changes": True})
                return
            await run.emit_logs(cl_fix)
        install_result = await installer.run_patch_installer(
            *run.ssh,
            kit_root=request.kit_root,
            patch_id=request.patch_id,
            java_home=installer_java,
            on_output_callback=run.forward,
            on_prompt_callback=make_setup_prompt_callback(tm, task_id),
            timeout=7200,
        )
        tf_retry_sql: list[str] = []
        if not install_result.get("success"):
            # SANC: the installer's own SQL uses KDD_BUS_DMN.TF_BUS_DMN_NM, which the BD/ECM
            # 8.1.2.9 model dropped, so those statements fail with ORA-00904. If those are the
            # ONLY errors (FATAL 0), continue: the TF step adds the column and re-runs them.
            tolerated = False
            if request.restore_tf_bus_dmn_nm and not install_result.get("no_changes"):
                scan = await installer.scan_patch_log_errors(
                    *run.ssh, kit_root=request.kit_root, patch_id=request.patch_id,
                )
                if installer.only_tf_bus_dmn_errors(scan):
                    tolerated = True
                    tf_retry_sql = [e["query"] for e in scan["errors"]]
                    await run.emit_logs(install_result)
                    await run.forward(
                        f"[WARN] Installer summary: FATAL {scan['fatal']}, ERROR {scan['error']} "
                        f"({scan['log']}). Every error is ORA-00904 on TF_BUS_DMN_NM (column not "
                        f"there yet); continuing - the TF_BUS_DMN_NM step re-runs {len(tf_retry_sql)} statement(s)."
                    )
                elif scan.get("success"):
                    for e in scan.get("errors", [])[:10]:
                        sql = " ".join((e.get("query") or "").split())[:200]
                        await run.forward(f"[ERROR] {e.get('ora')}" + (f"  <- {sql}" if sql else ""))
            if not tolerated:
                await run.patch_failed("Patch installer", install_result)
                return
        else:
            await run.emit_logs(install_result)
        if run.cancelled():
            return

        # Put back jars the installer may have removed (ECM removes log4j jars),
        # so ant.sh builds them into the new EAR.
        jars_webroot = await installer.install_compat_jars(
            *run.ssh, jars=compat_jars, target_dir=webroot_lib, label="ficweb webroot",
        )
        if not jars_webroot.get("success"):
            await run.patch_failed("Restoring compatibility jars", jars_webroot)
            return
        await run.emit_logs(jars_webroot)

        # SANC readme post-install: put KDD_BUS_DMN.TF_BUS_DMN_NM back (dropped by the
        # BD/ECM 8.1.2.9 data model) and copy its values from KDD_BUS_DMN_TEMP.
        if request.restore_tf_bus_dmn_nm:
            await run.forward("Restoring KDD_BUS_DMN.TF_BUS_DMN_NM from KDD_BUS_DMN_TEMP (SANC post-install)")
            tf_result = await installer.restore_tf_bus_dmn_nm(
                db_ssh_host=request.db_ssh_host,
                db_ssh_username=request.db_ssh_username,
                db_ssh_password=request.db_ssh_password,
                db_sys_password=request.db_sys_password,
                db_oracle_sid=request.db_oracle_sid,
                db_pdb=request.db_jdbc_service,
                atomic_schema=request.schema_atomic_schema_name,
                retry_sql=tf_retry_sql,
            )
            if not tf_result.get("success"):
                # The patch itself is installed: no restore. This step is safe to rerun.
                tf_result = {**tf_result, "error": f"{tf_result.get('error')} (patch install.sh succeeded; "
                                                   "fix and rerun this SQL step, no restore done)"}
            if not await run.run_step(tf_result, "TF_BUS_DMN_NM restore") or run.cancelled():
                return

        # ── Step 7: rebuild + explode EAR ───────────────────────────────────
        await run.set_step(6)
        ear_result = await installer.rebuild_and_explode_ear(
            *run.ssh,
            ficweb_dir=request.ficweb_dir,
            weblogic_domain_home=request.weblogic_domain_home,
            app_name=request.app_name,
            ant_script=request.ant_script,
            on_output_callback=run.forward,
        )
        if not ear_result.get("success"):
            await run.patch_failed("EAR rebuild", ear_result)
            return
        await run.emit_logs(ear_result)
        # The exploded WAR is what WebLogic deploys: make sure the jars are there too.
        jars_exploded = await installer.install_compat_jars(
            *run.ssh, jars=compat_jars, target_dir=exploded_lib, label="exploded WAR",
        )
        if not jars_exploded.get("success"):
            await run.patch_failed("Restoring compatibility jars", jars_exploded)
            return
        await run.emit_logs(jars_exploded)
        await run.record_crr_patch()
        if run.cancelled():
            return

        # ── Steps 8 + 9: start OFSAA services and run check ─────────────────
        if request.start_services_after_deploy:
            await run.set_step(7)
            start_result = await installer.run_startofsaa_script(*run.ssh, on_output_callback=run.forward)
            if not await run.run_step(start_result, "startofsaa.sh") or run.cancelled():
                return
            # startofsaa.sh does not report an agent failure: confirm ROUTER/AM/MESSAGE, restart if needed.
            agent = await installer.ensure_agent_services(
                *run.ssh,
                settle_seconds=request.agent_settle_seconds,
                port_release_seconds=request.agent_port_release_seconds,
                attempts=request.agent_start_attempts,
                on_output_callback=run.forward,
            )
            if not await run.run_step(agent, "Agent services (ROUTER/AM/MESSAGE)") or run.cancelled():
                return
            await run.set_step(8)
            check_result = await installer.run_checkofsaa_script(*run.ssh, on_output_callback=run.forward)
            if not await run.run_step(check_result, "checkofsaa.sh"):
                return
        if run.cancelled():
            return

        # ── Steps 10-12: AdminServer, start target + redeploy, URL check ───
        if not await run.start_app_and_verify(admin_index=9, activate_index=10, verify_index=11):
            return

        # ── Step 13: done ───────────────────────────────────────────────────
        await run.complete()
    except asyncio.CancelledError:
        await tm.update_status(task_id, "failed", "Cancelled by user", module=run.module)
    except Exception as exc:
        logger.exception("Upgrade failed for task %s", task_id)
        await run.fail(f"Upgrade failed: {type(exc).__name__}: {exc}")


async def _execute_aai_patch(task_id: str, request: UpgradeRequest) -> None:
    """Execute the AAI ML patch workflow (OFSAAIUpdate.sh) asynchronously."""
    import posixpath
    from core.config import OfsaaScripts

    run = _PatchRun(task_id, request, AaiPatchSteps, AaiPatchSteps.MODULE)
    installer = run.installer
    patterns = run.service_patterns()
    try:
        await tm.update_status(task_id, "running", "Connecting to target server", 0, module=run.module)
        if not await _ssh_connect(task_id, run.svc, *run.ssh):
            return

        # ── Step 1: load .profile, resolve OFSAA homes, verify prerequisites ──
        await run.set_step(0)
        try:
            installer._parse_admin_url(request.weblogic_admin_url)
        except ValueError as exc:
            await run.fail(f"Invalid Admin URL: {exc}")
            return
        env = await installer.read_ofsaa_env(*run.ssh)
        for key, value in env.items():
            await run.forward(f"[INFO] .profile {key}={value or '(not set)'}")
        fic_home = request.fic_home.rstrip("/")
        fic_app_home = (request.fic_app_home or env.get("FIC_APP_HOME") or "").rstrip("/")
        fic_db_home = (request.fic_db_home or env.get("FIC_DB_HOME") or "").rstrip("/")
        if not fic_app_home or not fic_db_home:
            await run.fail(
                "FIC_APP_HOME / FIC_DB_HOME not found in the oracle .profile; "
                "fill them in on the Upgrade form"
            )
            return
        await run.forward(f"[INFO] Using FIC_APP_HOME={fic_app_home}, FIC_DB_HOME={fic_db_home}")
        required_dirs = {
            "FIC_HOME": fic_home,
            "FIC_APP_HOME": fic_app_home,
            "FIC_DB_HOME": fic_db_home,
            "ficweb": request.ficweb_dir,
            "FICServer bin": posixpath.join(fic_app_home, OfsaaScripts.FICSERVER_SUBDIR),
            "ICC bin": posixpath.join(fic_app_home, OfsaaScripts.ICC_SUBDIR),
            "agent bin": posixpath.join(fic_db_home, OfsaaScripts.AGENT_SUBDIR),
            "kit root": request.kit_root,
            "WebLogic domain": request.weblogic_domain_home,
        }
        if request.backup_before_patch:
            required_dirs["backup source"] = run.app_backup_source
        if not await run.check_dirs(required_dirs) or run.cancelled():
            return
        if not await run.check_crr_order() or run.cancelled():
            return
        # OFSAAIUpdate.sh copies FIC_HOME and FTPSHARE itself (FICHOME_BKP, FTPSHARE_BKP).
        installer_copies = (fic_home, posixpath.join(posixpath.dirname(fic_home), "FTPSHARE"))
        if not await run.check_disk_space(installer_copies) or run.cancelled():
            return

        # Everything below is checked BEFORE anything is stopped, so a wrong
        # value fails in seconds and the application stays up.
        zip_check = await installer.inspect_aai_patch_zip(
            *run.ssh,
            kit_root=request.kit_root,
            patch_zip_name=request.patch_zip_name,
            installer_script=request.patch_installer_script,
            on_output_callback=run.forward,
        )
        if not await run.run_step(zip_check, "Patch zip check") or run.cancelled():
            return
        db_prereq = await installer.ensure_aai_db_prerequisites(
            db_ssh_host=request.db_ssh_host,
            db_ssh_username=request.db_ssh_username,
            db_ssh_password=request.db_ssh_password,
            db_sys_password=request.db_sys_password,
            db_oracle_sid=request.db_oracle_sid,
            db_pdb=request.db_jdbc_service,
            config_schema=request.schema_config_schema_name,
            atomic_schema=request.schema_atomic_schema_name,
        )
        if not await run.run_step(db_prereq, "Database prerequisites") or run.cancelled():
            return
        # Jars the patch removes but FICHOME still needs (log4j 1.x): must be in Git
        # before anything is stopped, otherwise the final redeploy would fail.
        compat = await installer.find_compat_jars(*run.ssh, jar_names=request.compat_jars)
        if not await run.run_step(compat, "Compatibility jars check") or run.cancelled():
            return
        compat_jars = compat.get("jars", {})
        webroot_lib = posixpath.join(request.ficweb_dir, "webroot", "WEB-INF", "lib")
        exploded_lib = posixpath.join(
            request.weblogic_domain_home, "applications",
            f"{request.app_name}.ear", f"{request.app_name}.war", "WEB-INF", "lib",
        )

        # ── Step 2: stop the managed server (AdminServer stays up) ─────────
        await run.set_step(1)
        stop_ms = await installer.stop_target_server(
            *run.ssh,
            target_server=request.target_server,
            weblogic_admin_url=request.weblogic_admin_url,
            weblogic_username=request.weblogic_username,
            weblogic_password=request.weblogic_password,
            weblogic_domain_home=request.weblogic_domain_home,
            admin_server_name=request.admin_server_name,
            admin_start_timeout_seconds=request.admin_start_timeout_seconds,
            wlst_path=request.wlst_path,
            on_output_callback=run.forward,
        )
        if not await run.run_step(stop_ms, f"Stopping {request.target_server}") or run.cancelled():
            return

        # ── Step 3: stop FICServer, ICC, agent ──────────────────────────────
        await run.set_step(2)
        stop_svc = await installer.stop_ofsaa_services(
            *run.ssh,
            fic_app_home=fic_app_home,
            fic_db_home=fic_db_home,
            patterns=patterns,
            wait_seconds=request.service_stop_wait_seconds,
            force_stop=request.force_stop_services,
            on_output_callback=run.forward,
        )
        if not await run.run_step(stop_svc, "Stopping OFSAA services") or run.cancelled():
            return

        # ── Step 4: pre-patch backup (optional) ─────────────────────────────
        await run.set_step(3)
        if not await run.take_backup() or run.cancelled():
            return

        # ── Step 5: chmod -R 775 ficapp, ficweb, ficdb ──────────────────────
        await run.set_step(4)
        perms = await installer.set_ofsaa_permissions(
            *run.ssh, directories=[fic_app_home, request.ficweb_dir, fic_db_home],
        )
        if not await run.run_step(perms, "Setting permissions") or run.cancelled():
            return

        # ── Step 6: get the zip from GitLab and unzip into the kit root ────
        await run.set_step(5)
        prepared = await installer.prepare_aai_patch(
            *run.ssh,
            kit_root=request.kit_root,
            patch_zip_name=request.patch_zip_name,
            installer_script=request.patch_installer_script,
            on_output_callback=run.forward,
        )
        # Unzipping only touches the installer kit, not FIC_HOME or the DB: no restore on failure.
        if not await run.run_step(prepared, "Extracting patch"):
            return
        if run.cancelled():
            return
        if request.patch_version == "8.1.2.12":
            params_result = await installer.apply_params_conf(
                *run.ssh,
                path=f"{os.path.dirname(prepared['installer_path'])}/params.conf",
                patch_id=request.patch_id,
                web_type=request.webserver_type,
                web_version=request.webserver_version,
            )
            if not await run.run_step(params_result, "Setting web server in params.conf"):
                return
        installer_java = ""
        if (request.patch_version == "8.1.2.12" and request.installer_java_home
                and request.patch_id in installer.WEBSERVER_PARAMS_REQUIRED):
            java_result = await installer.ensure_java_override(*run.ssh, java_home=request.installer_java_home)
            if not await run.run_step(java_result, "Preparing installer Java"):
                return
            installer_java = request.installer_java_home

        # ── Step 7: chmod 755 + . $HOME/.profile + ./OFSAAIUpdate.sh ────────
        await run.set_step(6)
        patch_result = await installer.run_aai_patch_installer(
            *run.ssh,
            installer_path=prepared["installer_path"],
            fic_home=fic_home,
            java_home=installer_java,
            on_output_callback=run.forward,
            on_prompt_callback=make_setup_prompt_callback(tm, task_id),
            timeout=7200,
        )
        if not patch_result.get("success"):
            await run.patch_failed("AAI patch installer", patch_result)
            return
        await run.emit_logs(patch_result)
        if run.cancelled():
            return

        # Put back the jars the patch removed, so ant.sh builds them into the new EAR.
        jars_webroot = await installer.install_compat_jars(
            *run.ssh, jars=compat_jars, target_dir=webroot_lib, label="ficweb webroot",
        )
        if not jars_webroot.get("success"):
            await run.patch_failed("Restoring compatibility jars", jars_webroot)
            return
        await run.emit_logs(jars_webroot)

        # ── Step 8: delete tmp + cache of the managed server only ───────────
        await run.set_step(7)
        cache = await installer.clear_server_cache(
            *run.ssh,
            weblogic_domain_home=request.weblogic_domain_home,
            server_name=request.target_server,
        )
        if not cache.get("success"):
            await run.patch_failed("Clearing server cache", cache)
            return
        await run.emit_logs(cache)

        # ── Step 9: ant.sh + explode EAR ────────────────────────────────────
        await run.set_step(8)
        ear_result = await installer.rebuild_and_explode_ear(
            *run.ssh,
            ficweb_dir=request.ficweb_dir,
            weblogic_domain_home=request.weblogic_domain_home,
            app_name=request.app_name,
            ant_script=request.ant_script,
            on_output_callback=run.forward,
        )
        if not ear_result.get("success"):
            await run.patch_failed("EAR rebuild", ear_result)
            return
        await run.emit_logs(ear_result)
        # The exploded WAR is what WebLogic deploys: make sure the jars are there too.
        jars_exploded = await installer.install_compat_jars(
            *run.ssh, jars=compat_jars, target_dir=exploded_lib, label="exploded WAR",
        )
        if not jars_exploded.get("success"):
            await run.patch_failed("Restoring compatibility jars", jars_exploded)
            return
        await run.emit_logs(jars_exploded)
        await run.record_crr_patch()
        if run.cancelled():
            return

        # ── Step 10: startofsaa.sh (FICServer, ICC, agent) + confirm ────────
        await run.set_step(9)
        start_result = await installer.run_startofsaa_script(*run.ssh, on_output_callback=run.forward)
        if not await run.run_step(start_result, "startofsaa.sh"):
            return
        running = await installer.wait_for_ofsaa_services(
            *run.ssh, patterns=patterns, want_running=True, wait_seconds=request.service_start_wait_seconds,
        )
        if not await run.run_step(running, "OFSAA services start") or run.cancelled():
            return
        # startofsaa.sh does not report an agent failure: confirm ROUTER/AM/MESSAGE, restart if needed.
        agent = await installer.ensure_agent_services(
            *run.ssh,
            settle_seconds=request.agent_settle_seconds,
            port_release_seconds=request.agent_port_release_seconds,
            attempts=request.agent_start_attempts,
            on_output_callback=run.forward,
        )
        if not await run.run_step(agent, "Agent services (ROUTER/AM/MESSAGE)") or run.cancelled():
            return

        # ── Steps 11-12: AdminServer up, start target + redeploy, URL check ─
        if not await run.start_app_and_verify(activate_index=10, verify_index=11):
            return

        # ── Step 13: done ───────────────────────────────────────────────────
        await run.complete()
    except asyncio.CancelledError:
        await tm.update_status(task_id, "failed", "Cancelled by user", module=run.module)
    except Exception as exc:
        logger.exception("AAI patch failed for task %s", task_id)
        await run.fail(f"AAI patch failed: {type(exc).__name__}: {exc}")


async def _restore_bd_on_ecm_failure(
    task_id: str,
    request: InstallationRequest,
    svc,
    trace,
) -> None:
    """Restore to BD state after ECM failure."""
    await tm.append_output(task_id, "\n[RECOVERY] ==================== ECM FAILURE - RESTORING BD STATE ====================")
    await tm.update_status(task_id, "running", "Restoring to BD state after ECM failure", module="RESTORE")
    tm.save_task_context(task_id, rollback_status="started", rollback_module="ECM", rollback_target="BD")

    db_sys_pass = request.db_sys_password or getattr(request, "schema_default_password", None)
    db_service = request.schema_jdbc_service or getattr(request, "ecm_schema_jdbc_service", None)

    if not db_sys_pass or not db_service:
        await tm.append_output(task_id, "[RECOVERY] WARNING: db_sys_password or schema_jdbc_service not provided.")
        await tm.append_output(task_id, "[RECOVERY] Cannot auto-restore DB schemas. Manual restore required.")

    manifest_result = await svc.select_restore_manifest(
        request,
        ["BD"],
        on_log=lambda line: tm.append_output(task_id, line),
    )
    if not manifest_result.get("success"):
        await tm.append_output(task_id, "[RECOVERY] ERROR: No valid BD restore manifest found.")
        await tm.append_output(task_id, f"[RECOVERY] {manifest_result.get('error', 'Manifest selection failed')}")
        await trace("BD restore manifest selection failed")
        return

    tm.save_task_context(task_id, restore_manifest_path=manifest_result.get("manifest_path"), restore_target_tag="BD")
    try:
        restore_result = await svc.full_restore_from_manifest(
            request.host,
            request.username,
            request.password,
            manifest=manifest_result["manifest"],
            db_sys_password=db_sys_pass or "",
            db_oracle_sid=getattr(request, "oracle_sid", None) or "OFSAADB",
            db_ssh_host=getattr(request, "db_ssh_host", None),
            db_ssh_username=getattr(request, "db_ssh_username", None),
            db_ssh_password=getattr(request, "db_ssh_password", None),
            schema_password=getattr(request, "schema_default_password", None),
        )
    except BaseException as _frm_exc:
        import traceback as _tb
        await tm.append_output(task_id, f"[RECOVERY] ERROR: Restore operation raised unexpectedly: {type(_frm_exc).__name__}: {_frm_exc}")
        await tm.append_output(task_id, f"[RECOVERY] Traceback: {_tb.format_exc()}")
        raise
    await tm.append_output(task_id, "\n".join(restore_result.get("logs", [])))

    if restore_result.get("success"):
        tm.save_task_context(task_id, rollback_status="completed", rollback_target="BD")
        await tm.append_output(task_id, "[RECOVERY] BD state restored successfully. You can retry ECM installation.")
        await tm.append_output(task_id, "[RECOVERY] Use resume_from_checkpoint=true to skip BD Pack and retry ECM only.")
    else:
        tm.save_task_context(task_id, rollback_status="failed", rollback_target="BD", rollback_failed_steps=restore_result.get("failed_steps", []))
        failed = restore_result.get("failed_steps", [])
        await tm.append_output(task_id, f"[RECOVERY] WARNING: Some restore steps failed: {', '.join(failed)}")
        await tm.append_output(task_id, "[RECOVERY] Please manually complete the failed steps before retrying ECM.")

    await trace("BD state restore process completed")


async def _restore_on_sanc_failure(
    task_id: str,
    request: InstallationRequest,
    svc,
    trace,
) -> None:
    """Restore to ECM (or BD) state after SANC failure.

    Tries ECM backup first; falls back to BD backup if ECM backup not found.
    """
    await tm.append_output(task_id, "\n[RECOVERY] ==================== SANC FAILURE - RESTORING PREVIOUS STATE ====================")
    await tm.update_status(task_id, "running", "Restoring to previous state after SANC failure", module="RESTORE")
    tm.save_task_context(task_id, rollback_status="started", rollback_module="SANC")

    db_sys_pass = request.db_sys_password or getattr(request, "schema_default_password", None)
    db_service = request.sanc_schema_jdbc_service or request.schema_jdbc_service

    if not db_sys_pass or not db_service:
        await tm.append_output(task_id, "[RECOVERY] WARNING: db_sys_password or schema_jdbc_service not provided.")
        await tm.append_output(task_id, "[RECOVERY] Cannot auto-restore DB schemas. Manual restore required.")

    # Always try ECM first — ECM may have been installed in a prior run even if install_ecm=False now.
    # select_restore_manifest validates each tag and falls back gracefully if no ECM manifest exists.
    restore_tags = ["ECM", "BD"]
    manifest_result = await svc.select_restore_manifest(
        request,
        restore_tags,
        on_log=lambda line: tm.append_output(task_id, line),
    )
    if not manifest_result.get("success"):
        await tm.append_output(task_id, "[RECOVERY] ERROR: No valid restore manifest found for previous state.")
        await tm.append_output(task_id, f"[RECOVERY] {manifest_result.get('error', 'Manifest selection failed')}")
        await trace("Previous-state restore manifest selection failed")
        return

    selected_tag = manifest_result["manifest"].get("tag", "unknown")
    await tm.update_status(task_id, "running", f"Restoring to {selected_tag} state after SANC failure", module="RESTORE")
    tm.save_task_context(task_id, restore_manifest_path=manifest_result.get("manifest_path"), restore_target_tag=selected_tag)
    try:
        restore_result = await svc.full_restore_from_manifest(
            request.host,
            request.username,
            request.password,
            manifest=manifest_result["manifest"],
            db_sys_password=db_sys_pass or "",
            db_oracle_sid=getattr(request, "oracle_sid", None) or "OFSAADB",
            db_ssh_host=getattr(request, "db_ssh_host", None),
            db_ssh_username=getattr(request, "db_ssh_username", None),
            db_ssh_password=getattr(request, "db_ssh_password", None),
            schema_password=getattr(request, "schema_default_password", None),
        )
    except BaseException as _frm_exc:
        import traceback as _tb
        await tm.append_output(task_id, f"[RECOVERY] ERROR: Restore operation raised unexpectedly: {type(_frm_exc).__name__}: {_frm_exc}")
        await tm.append_output(task_id, f"[RECOVERY] Traceback: {_tb.format_exc()}")
        raise
    await tm.append_output(task_id, "\n".join(restore_result.get("logs", [])))

    restored_tag = restore_result.get("restored_tag", "unknown")
    if restore_result.get("success"):
        tm.save_task_context(task_id, rollback_status="completed", rollback_target=restored_tag)
        await tm.append_output(task_id, f"[RECOVERY] Restored to {restored_tag} state successfully. You can retry SANC installation.")
    else:
        tm.save_task_context(task_id, rollback_status="failed", rollback_target=restored_tag, rollback_failed_steps=restore_result.get("failed_steps", []))
        failed = restore_result.get("failed_steps", [])
        await tm.append_output(task_id, f"[RECOVERY] WARNING: Some restore steps failed: {', '.join(failed)}")
        await tm.append_output(task_id, "[RECOVERY] Please manually complete the failed steps before retrying SANC.")

    await trace("Previous state restore process completed")


async def _restore_on_crr_failure(
    task_id: str,
    request: InstallationRequest,
    svc,
    trace,
) -> None:
    """Restore to SANC (else ECM, else BD) state after CRR failure."""
    await tm.append_output(task_id, "\n[RECOVERY] ==================== CRR FAILURE - RESTORING PREVIOUS STATE ====================")
    await tm.update_status(task_id, "running", "Restoring to previous state after CRR failure", module="RESTORE")
    tm.save_task_context(task_id, rollback_status="started", rollback_module="CRR")

    db_sys_pass = request.db_sys_password or getattr(request, "schema_default_password", None)
    db_service = request.crr_schema_jdbc_service or request.schema_jdbc_service
    if not db_sys_pass or not db_service:
        await tm.append_output(task_id, "[RECOVERY] WARNING: db_sys_password or schema_jdbc_service not provided.")
        await tm.append_output(task_id, "[RECOVERY] Cannot auto-restore DB schemas. Manual restore required.")

    gate_tag = (tm.task_context.get(task_id) or {}).get("selected_backup_tag")
    restore_order = ["SANC", "ECM", "BD"]
    if gate_tag in restore_order:
        restore_order = [gate_tag] + [t for t in restore_order if t != gate_tag]
    manifest_result = await svc.select_restore_manifest(
        request,
        restore_order,
        on_log=lambda line: tm.append_output(task_id, line),
    )
    if not manifest_result.get("success"):
        await tm.append_output(task_id, "[RECOVERY] ERROR: No valid restore manifest found for previous state.")
        await tm.append_output(task_id, f"[RECOVERY] {manifest_result.get('error', 'Manifest selection failed')}")
        await trace("Previous-state restore manifest selection failed")
        return

    selected_tag = manifest_result["manifest"].get("tag", "unknown")
    await tm.update_status(task_id, "running", f"Restoring to {selected_tag} state after CRR failure", module="RESTORE")
    tm.save_task_context(task_id, restore_manifest_path=manifest_result.get("manifest_path"), restore_target_tag=selected_tag)
    try:
        restore_result = await svc.full_restore_from_manifest(
            request.host,
            request.username,
            request.password,
            manifest=manifest_result["manifest"],
            db_sys_password=db_sys_pass or "",
            db_oracle_sid=getattr(request, "oracle_sid", None) or "OFSAADB",
            db_ssh_host=getattr(request, "db_ssh_host", None),
            db_ssh_username=getattr(request, "db_ssh_username", None),
            db_ssh_password=getattr(request, "db_ssh_password", None),
            schema_password=getattr(request, "schema_default_password", None),
        )
    except BaseException as _frm_exc:
        import traceback as _tb
        await tm.append_output(task_id, f"[RECOVERY] ERROR: Restore operation raised unexpectedly: {type(_frm_exc).__name__}: {_frm_exc}")
        await tm.append_output(task_id, f"[RECOVERY] Traceback: {_tb.format_exc()}")
        raise
    await tm.append_output(task_id, "\n".join(restore_result.get("logs", [])))

    restored_tag = restore_result.get("restored_tag", "unknown")
    if restore_result.get("success"):
        tm.save_task_context(task_id, rollback_status="completed", rollback_target=restored_tag)
        await tm.append_output(task_id, f"[RECOVERY] Restored to {restored_tag} state successfully. You can retry CRR installation.")
    else:
        tm.save_task_context(task_id, rollback_status="failed", rollback_target=restored_tag, rollback_failed_steps=restore_result.get("failed_steps", []))
        failed = restore_result.get("failed_steps", [])
        await tm.append_output(task_id, f"[RECOVERY] WARNING: Some restore steps failed: {', '.join(failed)}")
        await tm.append_output(task_id, "[RECOVERY] Please manually complete the failed steps before retrying CRR.")

    await trace("Previous state restore process completed")


async def _take_backup(
    task_id: str,
    svc,
    request: InstallationRequest,
    tag: str,
    trace,
) -> None:
    """Take application tar + DB schema backup with given tag.

    All schema/DB parameters resolved via build_backup_params(request, tag) —
    the single source of truth.  No schema names are passed as arguments.
    """
    from core.config import build_backup_params
    params = build_backup_params(request, tag)
    app_backup_path: Optional[str] = None

    # Application backup
    await tm.update_status(task_id, "running", f"Taking application backup (tar) [{tag}]", module="BACKUP")
    app_result = await svc.backup_application(
        params.app_host, params.app_username, params.app_password, backup_tag=tag,
    )
    await tm.append_output(task_id, "\n".join(app_result.get("logs", [])))
    if not app_result.get("success"):
        await tm.append_output(task_id, f"[WARN] {tag} application backup failed.")
    else:
        app_backup_path = app_result.get("backup_path")
        await trace(f"{tag} application backup completed")

    # DB schema backup
    if params.db_sys_password and params.db_service:
        await tm.update_status(task_id, "running", f"Taking DB schema backup [{tag}]", module="BACKUP")
        db_result = await svc.backup_db_schemas(
            params.app_host, params.app_username, params.app_password,
            db_sys_password=params.db_sys_password,
            db_jdbc_service=params.db_service,
            db_oracle_sid=params.oracle_sid,
            schema_config_schema_name=params.schema_config,
            schema_atomic_schema_name=params.schema_atomic,
            db_ssh_host=params.db_ssh_host,
            db_ssh_username=params.db_ssh_username,
            db_ssh_password=params.db_ssh_password,
            backup_tag=tag,
        )
        await tm.append_output(task_id, "\n".join(db_result.get("logs", [])))
        if not db_result.get("success"):
            await tm.append_output(task_id, f"[WARN] {tag} DB schema backup failed.")
        else:
            tm.bd_checkpoint["completed"] = True
            tm.bd_checkpoint["request"] = request.dict()
            tm.bd_checkpoint["task_id"] = task_id
            tm.bd_checkpoint["host"] = request.host
            tm.bd_checkpoint["timestamp"] = datetime.now().isoformat()

            if app_backup_path and db_result.get("timestamp") and db_result.get("dump_prefix"):
                manifest_result = await svc.record_backup_manifest(
                    request=request,
                    backup_tag=tag,
                    app_backup_path=app_backup_path,
                    dump_prefix=db_result["dump_prefix"],
                    dump_timestamp=db_result["timestamp"],
                    db_service=params.db_service,
                    schemas=params.schemas,
                )
                manifest_path = manifest_result.get("manifest_path")
                if manifest_result.get("error"):
                    await tm.append_output(task_id, f"[WARN] {manifest_result['error']}")
                if manifest_path:
                    tm.save_task_context(
                        task_id,
                        selected_backup_tag=tag,
                        backup_manifest_path=manifest_path,
                        backup_decision="backup_created",
                    )
                    await tm.append_output(task_id, f"[BACKUP-GOVERNOR] Backup manifest saved: {manifest_path}")
            await trace(f"{tag} DB schema backup completed")
    else:
        await tm.append_output(task_id, f"[WARN] db_sys_password or JDBC service not provided. Skipping {tag} DB schema backup.")


# ── Main installation worker ─────────────────────────────────────────────────

class TaskCancelledError(Exception):
    """Raised when a task is cancelled by the user."""
    pass


def _check_cancelled(task_id: str) -> None:
    """Raise TaskCancelledError if the task has been cancelled."""
    if tm.is_cancelled(task_id):
        raise TaskCancelledError("Task cancelled by user")


async def run_installation_process(task_id: str, request: InstallationRequest):
    task = tm.get_task(task_id)
    svc = create_installation_service()
    steps = InstallationSteps.STEP_NAMES

    def should_cleanup_failed_fresh() -> bool:
        if (request.installation_mode or "fresh").lower() != "fresh":
            return False
        try:
            return steps.index(task.current_step or "") >= 7
        except ValueError:
            return False

    async def handle_failure(message: str, error: Optional[str] = None, *, skip_cleanup: bool = False) -> None:
        if "Environment check failed" in message:
            tm.latest_request_cache["error"] = f"{message}: {error}" if error else message
        tm.save_task_context(task_id, failure_message=message, failure_error=error)

        if not skip_cleanup and should_cleanup_failed_fresh():
            await tm.append_output(task_id, "[INFO] Fresh installation failed at Step 8+. Starting automatic cleanup...")
            tm.save_task_context(task_id, cleanup_status="started", cleanup_mode="fresh")
            try:
                cleanup_result = await svc.cleanup_failed_fresh_installation(
                    request.host, request.username, request.password,
                )
                await tm.append_output(task_id, "\n".join(cleanup_result.get("logs", [])))
                verify_result = await svc.verify_fresh_cleanup(request.host, request.username, request.password)
                await tm.append_output(task_id, "\n".join(verify_result.get("logs", [])))
                if verify_result.get("success"):
                    tm.save_task_context(task_id, cleanup_status="completed", cleanup_mode="fresh")
                else:
                    tm.save_task_context(task_id, cleanup_status="failed", cleanup_mode="fresh", cleanup_failures=verify_result.get("remaining_paths", []))
            except Exception as cleanup_exc:
                logger.exception("Fresh-installation cleanup/verification failed for task %s", task_id)
                await tm.append_output(
                    task_id,
                    f"[WARN] Automatic cleanup/verification failed: {type(cleanup_exc).__name__}: {cleanup_exc}",
                )
                tm.save_task_context(task_id, cleanup_status="failed", cleanup_mode="fresh")
        task.status = "failed"
        task.error = error or message
        await tm.append_output(task_id, f"[ERROR] {message}")
        if error and error != message:
            await tm.append_output(task_id, f"[ERROR] {error}")
        await tm.update_status(task_id, "failed")

    async def mark_restored_and_failed(reason: str) -> None:
        """Mark task as failed after a restore completed successfully.
        Does NOT emit [ERROR] lines — the [RECOVERY] logs already explain what happened."""
        tm.save_task_context(task_id, failure_message=reason)
        task.status = "failed"
        task.error = reason
        await tm.update_status(task_id, "failed")

    async def trace(message: str) -> None:
        logger.info("task=%s %s", task_id[:8], message)
        await tm.append_output(task_id, f"[TRACE] {message}")

    async def ensure_valid_backup_before_module(module_name: str) -> bool:
        await tm.append_output(task_id, f"[INFO] Validating backup gate before {module_name}...")
        await tm.update_status(task_id, "running", f"Validating backup before {module_name}", module="BACKUP")
        result = await svc.ensure_valid_backup_before_module(
            task_id,
            request,
            module_name,
            on_log=lambda line: tm.append_output(task_id, line),
            on_step=lambda text: tm.update_status(task_id, "running", text, module="BACKUP"),
        )
        if result.get("manifest_path"):
            tm.save_task_context(
                task_id,
                selected_backup_tag=result.get("backup_tag"),
                backup_manifest_path=result.get("manifest_path"),
                backup_decision=result.get("decision"),
            )
        if result.get("backup_tag") == "BD" and result.get("success"):
            tm.bd_checkpoint["completed"] = True
            tm.bd_checkpoint["request"] = request.dict()
            tm.bd_checkpoint["task_id"] = task_id
            tm.bd_checkpoint["host"] = request.host
            tm.bd_checkpoint["timestamp"] = datetime.now().isoformat()
        if result.get("success"):
            await trace(
                f"Backup gate passed before {module_name}: {result.get('decision')} ({result.get('backup_tag')})"
            )
            return True
        await tm.append_output(task_id, f"[ERROR] Backup gate failed before {module_name}")
        if result.get("error"):
            await tm.append_output(task_id, f"[ERROR] {result.get('error')}")
        return False

    try:
        await tm.update_status(task_id, "running", task.current_step)

        # SSH connection
        if not await _ssh_connect(task_id, svc, request.host, request.username, request.password):
            await handle_failure("SSH connection failed after 3 attempts")
            return
        await trace("SSH connection established; starting installation workflow")

        # Validate resume_from_checkpoint
        if request.resume_from_checkpoint:
            if not tm.bd_checkpoint.get("completed"):
                await handle_failure("Cannot resume: No BD Pack backup found. Run BD Pack first or disable resume_from_checkpoint.")
                return
            if tm.bd_checkpoint.get("host") != request.host:
                await tm.append_output(task_id, f"[WARN] BD backup was for host {tm.bd_checkpoint.get('host')}, current host is {request.host}")

        # Output callback (shared across all modules)
        async def output_callback(text: str):
            await tm.append_output(task_id, text)

        # ═══════════════════════════════════════════════════════════════════
        # BD PACK
        # ═══════════════════════════════════════════════════════════════════
        if request.install_bdpack and not request.resume_from_checkpoint:
            await tm.update_status(task_id, module="BD_PACK")

            if not request.install_ecm and not request.install_sanc and not request.install_crr:
                await tm.append_output(task_id, "[INFO] Clearing filesystem caches before BD Pack...")
                await svc.ssh_service.execute_command(request.host, request.username, request.password, "echo 2 | sudo tee /proc/sys/vm/drop_caches")

            # Set open_cursors=2000 on DB server
            db_host_for_cursor = getattr(request, "db_ssh_host", None) or request.host
            db_user_for_cursor = getattr(request, "db_ssh_username", None) or request.username
            db_pass_for_cursor = getattr(request, "db_ssh_password", None) or request.password
            # Must run as oracle user with ORACLE_HOME/ORACLE_SID set for sqlplus OS auth
            cursor_inner = 'source /home/oracle/.profile >/dev/null 2>&1; echo "ALTER SYSTEM SET open_cursors=2000 SCOPE=BOTH;" | sqlplus / as sysdba'
            if db_user_for_cursor == "oracle":
                cursor_cmd = cursor_inner
            else:
                cursor_cmd = (
                    "if command -v sudo >/dev/null 2>&1; then "
                    f"sudo -u oracle bash -c {shell_escape(cursor_inner)}; "
                    "else "
                    f"su - oracle -c {shell_escape(cursor_inner)}; "
                    "fi"
                )
            await tm.append_output(task_id, "[INFO] Setting open_cursors=2000 on DB server...")
            cursor_result = await svc.ssh_service.execute_command(db_host_for_cursor, db_user_for_cursor, db_pass_for_cursor, cursor_cmd)
            cursor_stdout = cursor_result.get("stdout", "")
            if cursor_result.get("success") or "System altered" in cursor_stdout:
                await tm.append_output(task_id, "[OK] open_cursors=2000 set successfully")
            else:
                cursor_err = cursor_result.get("stderr") or cursor_stdout or "unknown error"
                await tm.append_output(task_id, f"[WARN] Failed to set open_cursors: {cursor_err}")

            # Clean old installer kit folders to avoid stale files
            await tm.append_output(task_id, "[INFO] Cleaning old installer kit folders...")
            kit_dirs = [
                "/u01/BD_Installer_Kit", "/u01/bd_installer_kit",
                "/u01/ECM_Installer_Kit", "/u01/ecm_installer_kit",
                "/u01/SANC_Installer_Kit", "/u01/sanc_installer_kit",
                "/u01/Installation_Kit", "/u01/installer_kit",
            ]
            rm_cmd = (
                "sudo rm -rf "
                + " ".join(kit_dirs)
                + " && "
                + " && ".join(f"test ! -e {shell_escape(path)}" for path in kit_dirs)
            )
            bd_cleanup_result = await svc.ssh_service.execute_command(
                request.host,
                request.username,
                request.password,
                rm_cmd,
            )
            if not bd_cleanup_result.get("success"):
                await handle_failure(
                    "Failed to clean old installer kit folders",
                    bd_cleanup_result.get("stderr") or bd_cleanup_result.get("stdout") or "One or more installer kit folders still exist",
                )
                return
            await tm.append_output(task_id, "[OK] Old installer kit folders cleaned")

            # Step 1: Oracle user and oinstall group
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[0])
            result = await svc.create_oracle_user_and_oinstall_group(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Oracle user setup failed", result.get("error"))
                return

            # Step 2: Mount point /u01
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[1])
            result = await svc.create_mount_point(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Mount point creation failed", result.get("error"))
                return

            # Step 3: Install packages
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[2])
            result = await svc.install_ksh_and_git(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Package installation failed", result.get("error"))
                return

            # Step 4: Create .profile
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[3])
            result = await svc.create_profile_file(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Profile creation failed", result.get("error"))
                return

            # Step 5: Java installation
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[4])
            await trace("Starting Java installation step")
            result = await svc.install_java_from_repo(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Java installation failed", result.get("error"))
                return
            await trace("Java installation step completed")

            java_home = result.get("java_home")
            if java_home:
                update_java = await svc.update_java_profile(request.host, request.username, request.password, java_home)
                await tm.append_output(task_id, "\n".join(update_java.get("logs", [])))
                if not update_java.get("success"):
                    await handle_failure("Updating JAVA_HOME failed", update_java.get("error"))
                    return

            # Step 6: OFSAA directories
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[5])
            result = await svc.create_ofsaa_directories(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("OFSAA directory creation failed", result.get("error"))
                return

            # Step 7: Oracle client check
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[6])
            result = await svc.check_existing_oracle_client_and_update_profile(
                request.host, request.username, request.password, request.oracle_sid,
            )
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Oracle client detection failed", result.get("error"))
                return

            # Step 8: Installer setup and envCheck
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[7])
            await trace("Starting installer download/extract step")
            result = await svc.download_and_extract_installer(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(result.get("logs", [])))
            if not result.get("success"):
                await handle_failure("Installer download failed", result.get("error"))
                return
            await trace("Installer download/extract step completed")

            perm_result = await svc.set_installer_permissions(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(perm_result.get("logs", [])))
            if not perm_result.get("success"):
                await handle_failure("Installer permission setup failed", perm_result.get("error"))
                return

            await tm.append_output(task_id, "[INFO] Sourcing /home/oracle/.profile before envCheck")

            bd_db_password = request.db_sys_password or ""
            bd_oracle_sid = request.oracle_sid or "OFSAADB"

            env_result = await svc.run_environment_check(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_envcheck_prompt_callback(tm, task_id, bd_db_password, bd_oracle_sid),
            )
            await tm.append_output(task_id, "\n".join(env_result.get("logs", [])))
            if not env_result.get("success"):
                await handle_failure("Environment check failed", env_result.get("error"))
                return
            await trace("Environment check step completed")

            # Step 9: Apply XML/properties and run osc.sh
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[8])
            await trace("Starting config apply and osc.sh step")
            cfg_result = await svc.apply_installer_config_files(
                request.host, request.username, request.password,
                schema_jdbc_host=request.schema_jdbc_host,
                schema_jdbc_port=request.schema_jdbc_port,
                schema_jdbc_service=request.schema_jdbc_service,
                schema_host=request.schema_host,
                schema_setup_env=request.schema_setup_env,
                schema_apply_same_for_all=request.schema_apply_same_for_all,
                schema_default_password=request.schema_default_password,
                schema_datafile_dir=request.schema_datafile_dir,
                schema_tablespace_autoextend=request.schema_tablespace_autoextend,
                schema_external_directory_value=request.schema_external_directory_value,
                schema_config_schema_name=request.schema_config_schema_name,
                schema_atomic_schema_name=request.schema_atomic_schema_name,
                pack_app_enable=request.pack_app_enable,
                prop_base_country=request.prop_base_country,
                prop_default_jurisdiction=request.prop_default_jurisdiction,
                prop_smtp_host=request.prop_smtp_host,
                prop_partition_date_format=request.prop_partition_date_format,
                prop_datadumpdt_minus_0=request.prop_datadumpdt_minus_0,
                prop_endthisweek_minus_00=request.prop_endthisweek_minus_00,
                prop_startnextmnth_minus_00=request.prop_startnextmnth_minus_00,
                prop_analyst_data_source=request.prop_analyst_data_source,
                prop_miner_data_source=request.prop_miner_data_source,
                prop_web_service_user=request.prop_web_service_user,
                prop_web_service_password=request.prop_web_service_password,
                prop_nls_length_semantics=request.prop_nls_length_semantics,
                prop_configure_obiee=request.prop_configure_obiee,
                prop_obiee_url=request.prop_obiee_url,
                prop_sw_rmiport=request.prop_sw_rmiport,
                prop_big_data_enable=request.prop_big_data_enable,
                prop_sqoop_working_dir=request.prop_sqoop_working_dir,
                prop_ssh_auth_alias=request.prop_ssh_auth_alias,
                prop_ssh_host_name=request.prop_ssh_host_name,
                prop_ssh_port=request.prop_ssh_port,
                prop_cssource=request.prop_cssource,
                prop_csloadtype=request.prop_csloadtype,
                prop_crrsource=request.prop_crrsource,
                prop_crrloadtype=request.prop_crrloadtype,
                prop_fsdf_upload_model=request.prop_fsdf_upload_model,
                aai_webappservertype=request.aai_webappservertype,
                aai_dbserver_ip=request.aai_dbserver_ip,
                aai_oracle_service_name=request.aai_oracle_service_name,
                aai_abs_driver_path=request.aai_abs_driver_path,
                aai_olap_server_implementation=request.aai_olap_server_implementation,
                aai_sftp_enable=request.aai_sftp_enable,
                aai_file_transfer_port=request.aai_file_transfer_port,
                aai_javaport=request.aai_javaport,
                aai_nativeport=request.aai_nativeport,
                aai_agentport=request.aai_agentport,
                aai_iccport=request.aai_iccport,
                aai_iccnativeport=request.aai_iccnativeport,
                aai_olapport=request.aai_olapport,
                aai_msgport=request.aai_msgport,
                aai_routerport=request.aai_routerport,
                aai_amport=request.aai_amport,
                aai_https_enable=request.aai_https_enable,
                aai_web_server_ip=request.aai_web_server_ip,
                aai_web_server_port=request.aai_web_server_port,
                aai_context_name=request.aai_context_name,
                aai_webapp_context_path=request.aai_webapp_context_path,
                aai_web_local_path=request.aai_web_local_path,
                aai_weblogic_domain_home=request.aai_weblogic_domain_home,
                aai_ftspshare_path=request.aai_ftspshare_path,
                aai_sftp_user_id=request.aai_sftp_user_id,
            )
            await tm.append_output(task_id, "\n".join(cfg_result.get("logs", [])))
            if not cfg_result.get("success"):
                await handle_failure("Applying installer config files failed", cfg_result.get("error"))
                return

            osc_result = await svc.run_osc_schema_creator(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_osc_prompt_callback(tm, task_id, bd_db_password),
            )
            await tm.append_output(task_id, "\n".join(osc_result.get("logs", [])))
            if not osc_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] osc.sh execution failed. Starting automatic recovery cleanup...")
                cleanup_result = await svc.cleanup_after_osc_failure(
                    app_host=request.host,
                    app_username=request.username,
                    app_password=request.password,
                    db_host=request.schema_jdbc_host or request.host,
                    db_username=request.username,
                    db_password=request.password,
                    db_sys_password=request.db_sys_password,
                    db_jdbc_host=request.schema_jdbc_host or request.host,
                    db_jdbc_port=request.schema_jdbc_port or 1521,
                    db_jdbc_service=request.schema_jdbc_service,
                    schema_config_schema_name=request.schema_config_schema_name,
                    schema_atomic_schema_name=request.schema_atomic_schema_name,
                    db_ssh_host=getattr(request, "db_ssh_host", None),
                    db_ssh_username=getattr(request, "db_ssh_username", None),
                    db_ssh_password=getattr(request, "db_ssh_password", None),
                )
                await tm.append_output(task_id, "\n".join(cleanup_result.get("logs", [])))
                verify_cleanup = await svc.verify_cleanup_after_osc_failure(
                    app_host=request.host,
                    app_username=request.username,
                    app_password=request.password,
                    db_sys_password=request.db_sys_password,
                    db_jdbc_host=request.schema_jdbc_host or request.host,
                    db_jdbc_port=request.schema_jdbc_port or 1521,
                    db_jdbc_service=request.schema_jdbc_service,
                    schema_config_schema_name=request.schema_config_schema_name,
                    schema_atomic_schema_name=request.schema_atomic_schema_name,
                    db_ssh_host=getattr(request, "db_ssh_host", None),
                    db_ssh_username=getattr(request, "db_ssh_username", None),
                    db_ssh_password=getattr(request, "db_ssh_password", None),
                )
                await tm.append_output(task_id, "\n".join(verify_cleanup.get("logs", [])))
                tm.save_task_context(
                    task_id,
                    cleanup_status="completed" if verify_cleanup.get("success") else "failed",
                    cleanup_mode="osc_failure",
                    cleanup_failures=verify_cleanup.get("failures", []),
                )
                if cleanup_result.get("failed_steps"):
                    await tm.append_output(task_id, f"\n[RECOVERY] The following cleanup steps failed: {', '.join(cleanup_result['failed_steps'])}")
                    await tm.append_output(task_id, "[RECOVERY] Please manually complete the failed steps before retrying installation")
                await handle_failure("osc.sh execution failed - automatic cleanup initiated", osc_result.get("error"), skip_cleanup=True)
                return
            await trace("osc.sh step completed")

            # Step 10: setup.sh SILENT
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", steps[9])
            await trace("Starting setup.sh SILENT step")
            setup_result = await svc.run_setup_silent(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_setup_prompt_callback(tm, task_id, sftp_password=request.prop_web_service_password),
                pack_app_enable=request.pack_app_enable,
                installation_mode=request.installation_mode,
                install_sanc=request.install_sanc,
            )
            await tm.append_output(task_id, "\n".join(setup_result.get("logs", [])))
            if not setup_result.get("success"):
                await tm.append_output(
                    task_id,
                    "\n[RECOVERY] setup.sh failed after osc.sh completed. Dropping DB schemas/tablespaces and cleaning up...",
                )
                try:
                    cleanup_result = await svc.cleanup_after_osc_failure(
                        app_host=request.host,
                        app_username=request.username,
                        app_password=request.password,
                        db_host=request.schema_jdbc_host or request.host,
                        db_username=request.username,
                        db_password=request.password,
                        db_sys_password=request.db_sys_password,
                        db_jdbc_host=request.schema_jdbc_host or request.host,
                        db_jdbc_port=request.schema_jdbc_port or 1521,
                        db_jdbc_service=request.schema_jdbc_service,
                        schema_config_schema_name=request.schema_config_schema_name,
                        schema_atomic_schema_name=request.schema_atomic_schema_name,
                        db_ssh_host=getattr(request, "db_ssh_host", None),
                        db_ssh_username=getattr(request, "db_ssh_username", None),
                        db_ssh_password=getattr(request, "db_ssh_password", None),
                    )
                    await tm.append_output(task_id, "\n".join(cleanup_result.get("logs", [])))
                    verify_cleanup = await svc.verify_cleanup_after_osc_failure(
                        app_host=request.host,
                        app_username=request.username,
                        app_password=request.password,
                        db_sys_password=request.db_sys_password,
                        db_jdbc_host=request.schema_jdbc_host or request.host,
                        db_jdbc_port=request.schema_jdbc_port or 1521,
                        db_jdbc_service=request.schema_jdbc_service,
                        schema_config_schema_name=request.schema_config_schema_name,
                        schema_atomic_schema_name=request.schema_atomic_schema_name,
                        db_ssh_host=getattr(request, "db_ssh_host", None),
                        db_ssh_username=getattr(request, "db_ssh_username", None),
                        db_ssh_password=getattr(request, "db_ssh_password", None),
                    )
                    await tm.append_output(task_id, "\n".join(verify_cleanup.get("logs", [])))
                    tm.save_task_context(
                        task_id,
                        cleanup_status="completed" if verify_cleanup.get("success") else "failed",
                        cleanup_mode="setup_failure",
                        cleanup_failures=verify_cleanup.get("failures", []),
                    )
                    if cleanup_result.get("failed_steps"):
                        await tm.append_output(task_id, f"\n[RECOVERY] The following cleanup steps failed: {', '.join(cleanup_result['failed_steps'])}")
                        await tm.append_output(task_id, "[RECOVERY] Please manually complete the failed steps before retrying installation")
                except Exception as cleanup_exc:
                    logger.exception("Cleanup after setup.sh failure failed for task %s", task_id)
                    await tm.append_output(
                        task_id,
                        f"[WARN] Automatic cleanup after setup.sh failure failed: {type(cleanup_exc).__name__}: {cleanup_exc}",
                    )
                    tm.save_task_context(task_id, cleanup_status="failed", cleanup_mode="setup_failure")
                await handle_failure("setup.sh SILENT execution failed", setup_result.get("error"), skip_cleanup=True)
                return
            await trace("setup.sh SILENT step completed")
            await tm.append_output(task_id, "[OK] BD Pack installation completed")

            # Save BD Pack checkpoint
            tm.bd_checkpoint["completed"] = True
            tm.bd_checkpoint["request"] = request.dict()
            tm.bd_checkpoint["task_id"] = task_id
            tm.bd_checkpoint["host"] = request.host
            tm.bd_checkpoint["timestamp"] = datetime.now().isoformat()

            # BD Pack backup
            await tm.append_output(task_id, "\n[INFO] ==================== BD PACK BACKUP ====================")
            await _take_backup(task_id, svc, request, "BD", trace)
            await tm.append_output(task_id, "[INFO] BD Pack backup phase complete")
            await tm.append_output(task_id, "[CHECKPOINT] BD Pack checkpoint saved. ECM can be restored to this point if it fails.")

        else:
            if request.resume_from_checkpoint and tm.bd_checkpoint.get("completed"):
                await tm.append_output(task_id, "[INFO] Resuming from BD Pack backup - skipping BD Pack installation")
                await tm.append_output(task_id, "[INFO] BD Pack will NOT be reinstalled. Starting ECM from BD backup restore point.")
                await trace("Resuming from BD Pack backup - BD reinstall skipped")
            else:
                await tm.append_output(task_id, "[INFO] Skipping BD Pack installation as per request")
                await trace("Skipping BD Pack installation")

        # ═══════════════════════════════════════════════════════════════════
        # ECM PACK
        # ═══════════════════════════════════════════════════════════════════
        if request.install_ecm:
            await tm.update_status(task_id, module="ECM_PACK")
            await tm.append_output(task_id, "\n[INFO] ==================== ECM MODULE INSTALLATION ====================")

            await tm.append_output(task_id, "[INFO] Clearing filesystem caches before ECM Pack...")
            await svc.ssh_service.execute_command(request.host, request.username, request.password, "echo 2 | sudo tee /proc/sys/vm/drop_caches")

            await tm.append_output(task_id, "[INFO] Removing old ECM_PACK_INSTALLATION_KIT folder...")
            ecm_cleanup_result = await svc.ssh_service.execute_command(
                request.host,
                request.username,
                request.password,
                "sudo rm -rf /u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT && test ! -e /u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT",
            )
            if not ecm_cleanup_result.get("success"):
                await handle_failure(
                    "Failed to remove old ECM installer kit",
                    ecm_cleanup_result.get("stderr") or ecm_cleanup_result.get("stdout") or "ECM_PACK_INSTALLATION_KIT still exists",
                )
                return
            await tm.append_output(task_id, "[OK] ECM_PACK_INSTALLATION_KIT removed")

            if not await ensure_valid_backup_before_module("ECM"):
                await handle_failure("ECM backup validation failed", "Could not verify or create a proper BD backup before ECM")
                return

            # ECM Step 1: Download and extract
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Downloading and extracting ECM installer kit", module="ECM_PACK")
            await trace("Starting ECM installer download/extract step")
            ecm_download_result = await svc.download_and_extract_ecm_installer(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(ecm_download_result.get("logs", [])))
            if not ecm_download_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] ECM download failed. Initiating restore to BD state...")
                await _restore_bd_on_ecm_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("ECM installer download failed - restored to BD state")
                return
            await trace("ECM installer download/extract step completed")

            # ECM Step 2: Set permissions
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Setting ECM kit permissions")
            ecm_perm_result = await svc.set_ecm_permissions(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(ecm_perm_result.get("logs", [])))
            if not ecm_perm_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] ECM permissions failed. Initiating restore to BD state...")
                await _restore_bd_on_ecm_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("ECM permission setup failed - restored to BD state")
                return

            # ECM Step 3: Apply config files
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Applying ECM configuration files")
            await trace("Starting ECM config apply step")
            ecm_cfg_result = await svc.apply_ecm_config_files(
                request.host, request.username, request.password,
                ecm_schema_jdbc_host=request.ecm_schema_jdbc_host,
                ecm_schema_jdbc_port=request.ecm_schema_jdbc_port,
                ecm_schema_jdbc_service=request.ecm_schema_jdbc_service,
                ecm_schema_host=request.ecm_schema_host,
                ecm_schema_setup_env=request.ecm_schema_setup_env,
                ecm_schema_prefix_schema_name=request.ecm_schema_prefix_schema_name,
                ecm_schema_apply_same_for_all=request.ecm_schema_apply_same_for_all,
                ecm_schema_default_password=request.ecm_schema_default_password,
                ecm_schema_datafile_dir=request.ecm_schema_datafile_dir,
                ecm_schema_config_schema_name=request.ecm_schema_config_schema_name,
                ecm_schema_atomic_schema_name=request.ecm_schema_atomic_schema_name,
                ecm_prop_base_country=request.ecm_prop_base_country,
                ecm_prop_default_jurisdiction=request.ecm_prop_default_jurisdiction,
                ecm_prop_smtp_host=request.ecm_prop_smtp_host,
                ecm_prop_web_service_user=request.ecm_prop_web_service_user,
                ecm_prop_web_service_password=request.ecm_prop_web_service_password,
                ecm_prop_nls_length_semantics=request.ecm_prop_nls_length_semantics,
                ecm_prop_analyst_data_source=request.ecm_prop_analyst_data_source,
                ecm_prop_miner_data_source=request.ecm_prop_miner_data_source,
                ecm_prop_configure_obiee=request.ecm_prop_configure_obiee,
                ecm_prop_fsdf_upload_model=request.ecm_prop_fsdf_upload_model,
                ecm_prop_amlsource=request.ecm_prop_amlsource,
                ecm_prop_kycsource=request.ecm_prop_kycsource,
                ecm_prop_cssource=request.ecm_prop_cssource,
                ecm_prop_externalsystemsource=request.ecm_prop_externalsystemsource,
                ecm_prop_tbamlsource=request.ecm_prop_tbamlsource,
                ecm_prop_fatcasource=request.ecm_prop_fatcasource,
                ecm_prop_ofsecm_datasrcname=request.ecm_prop_ofsecm_datasrcname,
                ecm_prop_comn_gateway_ds=request.ecm_prop_comn_gateway_ds,
                ecm_prop_t2jurl=request.ecm_prop_t2jurl,
                ecm_prop_j2turl=request.ecm_prop_j2turl,
                ecm_prop_cmngtwyurl=request.ecm_prop_cmngtwyurl,
                ecm_prop_bdurl=request.ecm_prop_bdurl,
                ecm_prop_ofss_wls_url=request.ecm_prop_ofss_wls_url,
                ecm_prop_aai_url=request.ecm_prop_aai_url,
                ecm_prop_cs_url=request.ecm_prop_cs_url,
                ecm_prop_arachnys_nns_service_url=request.ecm_prop_arachnys_nns_service_url,
                ecm_aai_webappservertype=request.ecm_aai_webappservertype,
                ecm_aai_dbserver_ip=request.ecm_aai_dbserver_ip,
                ecm_aai_oracle_service_name=request.ecm_aai_oracle_service_name,
                ecm_aai_abs_driver_path=request.ecm_aai_abs_driver_path,
                ecm_aai_olap_server_implementation=request.ecm_aai_olap_server_implementation,
                ecm_aai_sftp_enable=request.ecm_aai_sftp_enable,
                ecm_aai_file_transfer_port=request.ecm_aai_file_transfer_port,
                ecm_aai_javaport=request.ecm_aai_javaport,
                ecm_aai_nativeport=request.ecm_aai_nativeport,
                ecm_aai_agentport=request.ecm_aai_agentport,
                ecm_aai_iccport=request.ecm_aai_iccport,
                ecm_aai_iccnativeport=request.ecm_aai_iccnativeport,
                ecm_aai_olapport=request.ecm_aai_olapport,
                ecm_aai_msgport=request.ecm_aai_msgport,
                ecm_aai_routerport=request.ecm_aai_routerport,
                ecm_aai_amport=request.ecm_aai_amport,
                ecm_aai_https_enable=request.ecm_aai_https_enable,
                ecm_aai_web_server_ip=request.ecm_aai_web_server_ip,
                ecm_aai_web_server_port=request.ecm_aai_web_server_port,
                ecm_aai_context_name=request.ecm_aai_context_name,
                ecm_aai_webapp_context_path=request.ecm_aai_webapp_context_path,
                ecm_aai_web_local_path=request.ecm_aai_web_local_path,
                ecm_aai_weblogic_domain_home=request.ecm_aai_weblogic_domain_home,
                ecm_aai_ftspshare_path=request.ecm_aai_ftspshare_path,
                ecm_aai_sftp_user_id=request.ecm_aai_sftp_user_id,
            )
            await tm.append_output(task_id, "\n".join(ecm_cfg_result.get("logs", [])))
            if not ecm_cfg_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] ECM config apply failed. Initiating restore to BD state...")
                await _restore_bd_on_ecm_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("ECM config files apply failed - restored to BD state")
                return
            await trace("ECM config apply step completed")

            # ECM Step 4a: Run ECM osc.sh
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Running ECM schema creator (osc.sh)")
            await trace("Starting ECM osc.sh step")
            ecm_db_password = request.db_sys_password or ""

            ecm_osc_result = await svc.run_ecm_osc_schema_creator(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_osc_prompt_callback(tm, task_id, ecm_db_password),
            )
            await tm.append_output(task_id, "\n".join(ecm_osc_result.get("logs", [])))
            if not ecm_osc_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] ECM osc.sh failed. Initiating restore to BD state...")
                await _restore_bd_on_ecm_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("ECM osc.sh execution failed - restored to BD state")
                return
            await trace("ECM osc.sh step completed")

            # ECM Step 4b: Run ECM setup.sh SILENT
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Running ECM setup (setup.sh SILENT)")
            await trace("Starting ECM setup.sh SILENT step")
            ecm_setup_result = await svc.run_ecm_setup_silent(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_setup_prompt_callback(tm, task_id),
            )
            await tm.append_output(task_id, "\n".join(ecm_setup_result.get("logs", [])))
            if not ecm_setup_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] ECM setup.sh failed. Initiating restore to BD state...")
                await _restore_bd_on_ecm_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("ECM setup.sh SILENT execution failed - restored to BD state")
                return
            await trace("ECM setup.sh SILENT step completed")
            await tm.append_output(task_id, "[OK] ECM Module installation completed")

            # ECM success backup
            await tm.append_output(task_id, "\n[INFO] ==================== ECM SUCCESS BACKUP ====================")
            await _take_backup(task_id, svc, request, "ECM", trace)
            await tm.append_output(task_id, "[INFO] ECM backup phase complete")

            # Clear BD checkpoint after successful ECM
            if tm.bd_checkpoint.get("completed"):
                tm.clear_bd_checkpoint()
                await tm.append_output(task_id, "[CHECKPOINT] BD Pack checkpoint cleared after successful ECM completion.")

        # ═══════════════════════════════════════════════════════════════════
        # SANC PACK
        # ═══════════════════════════════════════════════════════════════════
        if request.install_sanc:
            await tm.update_status(task_id, module="SANC_PACK")
            await tm.append_output(task_id, "\n[INFO] ==================== SANC MODULE INSTALLATION ====================")

            await tm.append_output(task_id, "[INFO] Clearing filesystem caches before SANC Pack...")
            await svc.ssh_service.execute_command(request.host, request.username, request.password, "echo 2 | sudo tee /proc/sys/vm/drop_caches")

            await tm.append_output(task_id, "[INFO] Removing old SANC_PACK_INSTALLATION_KIT folder...")
            sanc_cleanup_result = await svc.ssh_service.execute_command(
                request.host,
                request.username,
                request.password,
                "sudo rm -rf /u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT && test ! -e /u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT",
            )
            if not sanc_cleanup_result.get("success"):
                await handle_failure(
                    "Failed to remove old SANC installer kit",
                    sanc_cleanup_result.get("stderr") or sanc_cleanup_result.get("stdout") or "SANC_PACK_INSTALLATION_KIT still exists",
                )
                return
            await tm.append_output(task_id, "[OK] SANC_PACK_INSTALLATION_KIT removed")

            if not await ensure_valid_backup_before_module("SANC"):
                await handle_failure("SANC backup validation failed", "Could not verify or create a proper backup before SANC")
                return

            # SANC Step 1: Download and extract
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Downloading and extracting SANC installer kit", module="SANC_PACK")
            await trace("Starting SANC installer download/extract step")
            sanc_download_result = await svc.download_and_extract_sanc_installer(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(sanc_download_result.get("logs", [])))
            if not sanc_download_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] SANC download failed. Initiating restore to previous state...")
                await _restore_on_sanc_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("SANC installer download failed - restored to previous state")
                return
            await trace("SANC installer download/extract step completed")

            # SANC Step 2: Set permissions
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Setting SANC kit permissions")
            sanc_perm_result = await svc.set_sanc_permissions(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(sanc_perm_result.get("logs", [])))
            if not sanc_perm_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] SANC permissions failed. Initiating restore to previous state...")
                await _restore_on_sanc_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("SANC permission setup failed - restored to previous state")
                return

            # SANC Step 3: Apply config files
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Applying SANC configuration files")
            await trace("Starting SANC config apply step")
            sanc_cfg_result = await svc.apply_sanc_config_files(
                request.host, request.username, request.password,
                sanc_schema_jdbc_host=request.sanc_schema_jdbc_host,
                sanc_schema_jdbc_port=request.sanc_schema_jdbc_port,
                sanc_schema_jdbc_service=request.sanc_schema_jdbc_service,
                sanc_schema_host=request.sanc_schema_host,
                sanc_schema_setup_env=request.sanc_schema_setup_env,
                sanc_schema_apply_same_for_all=request.sanc_schema_apply_same_for_all,
                sanc_schema_default_password=request.sanc_schema_default_password,
                sanc_schema_datafile_dir=request.sanc_schema_datafile_dir,
                sanc_schema_tablespace_autoextend=request.sanc_schema_tablespace_autoextend,
                sanc_schema_external_directory_value=request.sanc_schema_external_directory_value,
                sanc_schema_config_schema_name=request.sanc_schema_config_schema_name,
                sanc_schema_atomic_schema_name=request.sanc_schema_atomic_schema_name,
                sanc_cs_swiftinfo=request.sanc_cs_swiftinfo,
                sanc_tflt_swiftinfo=request.sanc_tflt_swiftinfo,
                aai_webappservertype=request.aai_webappservertype,
                aai_dbserver_ip=request.aai_dbserver_ip,
                aai_oracle_service_name=request.aai_oracle_service_name,
                aai_abs_driver_path=request.aai_abs_driver_path,
                aai_olap_server_implementation=request.aai_olap_server_implementation,
                aai_sftp_enable=request.aai_sftp_enable,
                aai_file_transfer_port=request.aai_file_transfer_port,
                aai_javaport=request.aai_javaport,
                aai_nativeport=request.aai_nativeport,
                aai_agentport=request.aai_agentport,
                aai_iccport=request.aai_iccport,
                aai_iccnativeport=request.aai_iccnativeport,
                aai_olapport=request.aai_olapport,
                aai_msgport=request.aai_msgport,
                aai_routerport=request.aai_routerport,
                aai_amport=request.aai_amport,
                aai_https_enable=request.aai_https_enable,
                aai_web_server_ip=request.aai_web_server_ip,
                aai_web_server_port=request.aai_web_server_port,
                aai_context_name=request.aai_context_name,
                aai_webapp_context_path=request.aai_webapp_context_path,
                aai_web_local_path=request.aai_web_local_path,
                aai_weblogic_domain_home=request.aai_weblogic_domain_home,
                aai_ftspshare_path=request.aai_ftspshare_path,
                aai_sftp_user_id=request.aai_sftp_user_id,
            )
            await tm.append_output(task_id, "\n".join(sanc_cfg_result.get("logs", [])))
            if not sanc_cfg_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] SANC config apply failed. Initiating restore to previous state...")
                await _restore_on_sanc_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("SANC config files apply failed - restored to previous state")
                return
            await trace("SANC config apply step completed")

            # SANC Step 4a: Run SANC osc.sh
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Running SANC schema creator (osc.sh)")
            await trace("Starting SANC osc.sh step")
            sanc_db_password = request.db_sys_password or ""

            sanc_osc_result = await svc.run_sanc_osc_schema_creator(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_osc_prompt_callback(tm, task_id, sanc_db_password),
            )
            await tm.append_output(task_id, "\n".join(sanc_osc_result.get("logs", [])))
            if not sanc_osc_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] SANC osc.sh failed. Initiating restore to previous state...")
                await _restore_on_sanc_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("SANC osc.sh execution failed - restored to previous state")
                return
            await trace("SANC osc.sh step completed")

            # SANC Step 4b: Run SANC setup.sh SILENT
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Running SANC setup (setup.sh SILENT)")
            await trace("Starting SANC setup.sh SILENT step")
            sanc_setup_result = await svc.run_sanc_setup_silent(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_setup_prompt_callback(tm, task_id),
            )
            await tm.append_output(task_id, "\n".join(sanc_setup_result.get("logs", [])))
            if not sanc_setup_result.get("success"):
                await tm.append_output(task_id, "\n[RECOVERY] SANC setup.sh failed. Initiating restore to previous state...")
                await _restore_on_sanc_failure(task_id, request, svc, trace)
                await mark_restored_and_failed("SANC setup.sh SILENT execution failed - restored to previous state")
                return
            await trace("SANC setup.sh SILENT step completed")
            await tm.append_output(task_id, "[OK] SANC Module installation completed")

            # SANC success backup
            await tm.append_output(task_id, "\n[INFO] ==================== SANC SUCCESS BACKUP ====================")
            await _take_backup(task_id, svc, request, "SANC", trace)
            await tm.append_output(task_id, "[INFO] SANC Pack backup phase complete")

        # ═══════════════════════════════════════════════════════════════════
        # CRR PACK
        # ═══════════════════════════════════════════════════════════════════
        if request.install_crr:
            await tm.update_status(task_id, module="CRR_PACK")
            await tm.append_output(task_id, "\n[INFO] ==================== CRR MODULE INSTALLATION ====================")

            await tm.append_output(task_id, "[INFO] Clearing filesystem caches before CRR Pack...")
            await svc.ssh_service.execute_command(request.host, request.username, request.password, "echo 2 | sudo tee /proc/sys/vm/drop_caches")

            if not await ensure_valid_backup_before_module("CRR"):
                await handle_failure("CRR backup validation failed", "Could not verify or create a proper backup before CRR")
                return

            async def _crr_fail(step_msg: str, final_msg: str) -> None:
                await tm.append_output(task_id, f"\n[RECOVERY] {step_msg}. Initiating restore to previous state...")
                await _restore_on_crr_failure(task_id, request, svc, trace)
                await mark_restored_and_failed(f"{final_msg} - restored to previous state")

            # CRR Step 1: Download and extract (existing kit folder is reused, never removed)
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Downloading and extracting CRR installer kit", module="CRR_PACK")
            await trace("Starting CRR installer download/extract step")
            crr_download_result = await svc.download_and_extract_crr_installer(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(crr_download_result.get("logs", [])))
            if not crr_download_result.get("success"):
                await _crr_fail("CRR download failed", "CRR installer download failed")
                return
            await trace("CRR installer download/extract step completed")

            # CRR Step 2: chmod -R 755
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Setting CRR kit permissions")
            crr_perm_result = await svc.set_crr_permissions(request.host, request.username, request.password)
            await tm.append_output(task_id, "\n".join(crr_perm_result.get("logs", [])))
            if not crr_perm_result.get("success"):
                await _crr_fail("CRR permissions failed", "CRR permission setup failed")
                return

            # CRR Step 3: Apply config files (patched in git, copied into the kit)
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Applying CRR configuration files")
            await trace("Starting CRR config apply step")
            crr_cfg_result = await svc.apply_crr_config_files(
                request.host, request.username, request.password,
                crr_schema={
                    "crr_schema_jdbc_host": request.crr_schema_jdbc_host,
                    "crr_schema_jdbc_port": request.crr_schema_jdbc_port,
                    "crr_schema_jdbc_service": request.crr_schema_jdbc_service,
                    "crr_schema_host": request.crr_schema_host,
                    "crr_schema_setup_env": request.crr_schema_setup_env,
                    "crr_schema_is_tcps": request.crr_schema_is_tcps,
                    "crr_schema_prefix_schema_name": request.crr_schema_prefix_schema_name,
                    "crr_schema_apply_same_for_all": request.crr_schema_apply_same_for_all,
                    "crr_schema_default_password": request.crr_schema_default_password,
                    "crr_schema_datafile_dir": request.crr_schema_datafile_dir,
                    "crr_schema_tablespace_autoextend": request.crr_schema_tablespace_autoextend,
                    "crr_schema_config_schema_name": request.crr_schema_config_schema_name,
                    "crr_schema_atomic_schema_name": request.crr_schema_atomic_schema_name,
                },
                rr_upload_model=request.crr_rr_upload_model or "1",
                aai_updates={
                    "WEBAPPSERVERTYPE": request.aai_webappservertype,
                    "DBSERVER_IP": request.aai_dbserver_ip,
                    "ORACLE_SID/SERVICE_NAME": request.aai_oracle_service_name,
                    "ABS_DRIVER_PATH": request.aai_abs_driver_path,
                    "OLAP_SERVER_IMPLEMENTATION": request.aai_olap_server_implementation,
                    "SFTP_ENABLE": request.aai_sftp_enable,
                    "FILE_TRANSFER_PORT": request.aai_file_transfer_port,
                    "JAVAPORT": request.aai_javaport,
                    "NATIVEPORT": request.aai_nativeport,
                    "AGENTPORT": request.aai_agentport,
                    "ICCPORT": request.aai_iccport,
                    "ICCNATIVEPORT": request.aai_iccnativeport,
                    "OLAPPORT": request.aai_olapport,
                    "MSGPORT": request.aai_msgport,
                    "ROUTERPORT": request.aai_routerport,
                    "AMPORT": request.aai_amport,
                    "HTTPS_ENABLE": request.aai_https_enable,
                    "WEB_SERVER_IP": request.aai_web_server_ip,
                    "WEB_SERVER_PORT": request.aai_web_server_port,
                    "CONTEXT_NAME": request.aai_context_name,
                    "WEBAPP_CONTEXT_PATH": request.aai_webapp_context_path,
                    "WEB_LOCAL_PATH": request.aai_web_local_path,
                    "WEBLOGIC_DOMAIN_HOME": request.aai_weblogic_domain_home,
                    "OFSAAI_FTPSHARE_PATH": request.aai_ftspshare_path,
                    "OFSAAI_SFTP_USER_ID": request.aai_sftp_user_id,
                },
            )
            await tm.append_output(task_id, "\n".join(crr_cfg_result.get("logs", [])))
            if not crr_cfg_result.get("success"):
                await _crr_fail("CRR config apply failed", "CRR config files apply failed")
                return
            await trace("CRR config apply step completed")

            # CRR Step 4: osc.sh (SYS user/password and Y confirmations auto-answered)
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Running CRR schema creator (osc.sh)")
            await trace("Starting CRR osc.sh step")
            crr_osc_result = await svc.run_crr_osc_schema_creator(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_osc_prompt_callback(tm, task_id, request.db_sys_password or ""),
            )
            await tm.append_output(task_id, "\n".join(crr_osc_result.get("logs", [])))
            if not crr_osc_result.get("success"):
                await _crr_fail("CRR osc.sh failed", "CRR osc.sh execution failed")
                return
            await trace("CRR osc.sh step completed")

            # CRR Step 5: EXCEL_MAPPING_MASTER backup in the CONFIG schema
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Backing up EXCEL_MAPPING_MASTER in CONFIG schema")
            await trace("Starting CRR EXCEL_MAPPING_MASTER backup step")
            crr_cfg_schema = request.crr_schema_config_schema_name or request.schema_config_schema_name or ""
            crr_sql_result = await svc.run_crr_excel_mapping_backup(
                request.host, request.username, request.password,
                config_schema=crr_cfg_schema,
                schema_password=request.crr_schema_default_password or request.schema_default_password or "",
                db_host=request.crr_schema_jdbc_host or request.schema_jdbc_host or "",
                db_port=request.crr_schema_jdbc_port or request.schema_jdbc_port or 1521,
                db_service=request.crr_schema_jdbc_service or request.schema_jdbc_service or "",
            )
            await tm.append_output(task_id, "\n".join(crr_sql_result.get("logs", [])))
            if not crr_sql_result.get("success"):
                await tm.append_output(task_id, f"[ERROR] {crr_sql_result.get('error')}")
                await _crr_fail("CRR EXCEL_MAPPING_MASTER backup failed", "CRR EXCEL_MAPPING_MASTER backup failed")
                return

            # CRR Step 6: setup.sh SILENT
            _check_cancelled(task_id)
            await tm.update_status(task_id, "running", "Running CRR setup (setup.sh SILENT)")
            await trace("Starting CRR setup.sh SILENT step")
            crr_setup_result = await svc.run_crr_setup_silent(
                request.host, request.username, request.password,
                on_output_callback=output_callback,
                on_prompt_callback=make_setup_prompt_callback(tm, task_id),
            )
            await tm.append_output(task_id, "\n".join(crr_setup_result.get("logs", [])))
            if not crr_setup_result.get("success"):
                await _crr_fail("CRR setup.sh failed", "CRR setup.sh SILENT execution failed")
                return
            await trace("CRR setup.sh SILENT step completed")
            await tm.append_output(task_id, "[OK] CRR Module installation completed")

            await tm.append_output(task_id, "\n[INFO] ==================== CRR SUCCESS BACKUP ====================")
            await _take_backup(task_id, svc, request, "CRR", trace)
            await tm.append_output(task_id, "[INFO] CRR Pack backup phase complete")

        # ═══════════════════════════════════════════════════════════════════
        # COMPLETION
        # ═══════════════════════════════════════════════════════════════════
        task.status = "completed"
        task.progress = 100
        final_module = "BD_PACK"
        final_step = steps[9]
        if request.install_crr:
            final_module = "CRR_PACK"
            final_step = "Running CRR setup (setup.sh SILENT)"
        elif request.install_sanc:
            final_module = "SANC_PACK"
            final_step = "Running SANC setup (setup.sh SILENT)"
        elif request.install_ecm:
            final_module = "ECM_PACK"
            final_step = "Running ECM setup (setup.sh SILENT)"
        await tm.update_status(task_id, "completed", final_step, module=final_module)
        await tm.append_output(task_id, "[OK] Installation completed successfully")
        return

    except asyncio.TimeoutError as exc:
        await handle_failure("Installation timed out", str(exc))
    except (TaskCancelledError, asyncio.CancelledError):
        logger.info("Installation task %s was cancelled", task_id)
        await tm.append_output(task_id, "\n[CANCEL] ==================== TASK CANCELLED BY USER ====================")

        # Clear the cancel event so _check_cancelled does not interfere with restore
        _cancel_ev = tm.cancel_events.get(task_id)
        if _cancel_ev:
            _cancel_ev.clear()

        # Module-based restore on cancel
        current_module = getattr(task, "current_module", None)
        try:
            if current_module == "CRR_PACK":
                await tm.append_output(task_id, "[CANCEL] Cancelled during CRR Pack. Restoring to previous state...")
                await asyncio.shield(_restore_on_crr_failure(task_id, request, svc, trace))
            elif current_module == "SANC_PACK":
                await tm.append_output(task_id, "[CANCEL] Cancelled during SANC Pack. Restoring to previous state...")
                await asyncio.shield(_restore_on_sanc_failure(task_id, request, svc, trace))
            elif current_module == "ECM_PACK":
                await tm.append_output(task_id, "[CANCEL] Cancelled during ECM Pack. Restoring to BD state...")
                await asyncio.shield(_restore_bd_on_ecm_failure(task_id, request, svc, trace))
            elif current_module == "BD_PACK":
                await tm.append_output(task_id, "[CANCEL] Cancelled during BD Pack. Cleaning up partial installation...")
                if should_cleanup_failed_fresh():
                    cleanup = await svc.cleanup_failed_fresh_installation(
                        request.host, request.username, request.password,
                    )
                    await tm.append_output(task_id, "\n".join(cleanup.get("logs", [])))
                    verify_cleanup = await svc.verify_fresh_cleanup(request.host, request.username, request.password)
                    await tm.append_output(task_id, "\n".join(verify_cleanup.get("logs", [])))
                    tm.save_task_context(
                        task_id,
                        cleanup_status="completed" if verify_cleanup.get("success") else "failed",
                        cleanup_mode="fresh-cancel",
                        cleanup_failures=verify_cleanup.get("remaining_paths", []),
                    )
                else:
                    await tm.append_output(task_id, "[CANCEL] BD Pack cancel — no automatic cleanup for non-fresh installs.")
        except BaseException as restore_exc:
            import traceback as _tb
            logger.exception("Restore on cancel failed for task %s", task_id)
            await tm.append_output(task_id, f"[CANCEL] WARNING: Restore after cancel failed: {type(restore_exc).__name__}: {restore_exc}")
            await tm.append_output(task_id, f"[CANCEL] Traceback: {_tb.format_exc()}")

        if task.status not in ("failed",):
            await tm.update_status(task_id, "failed", "Cancelled by user")
    except Exception as exc:
        logger.exception("Installation process failed")
        await handle_failure("Installation failed", str(exc))


async def recover_interrupted_tasks() -> None:
    restored = tm.restore_persisted_tasks()
    for payload in restored:
        task_id = payload.get("task_id")
        task = tm.get_task(task_id) if task_id else None
        context = payload.get("context", {})
        request_payload = context.get("request")
        if not task_id or not task or task.status != "interrupted" or not isinstance(request_payload, dict):
            continue

        request = InstallationRequest(**request_payload)
        svc = create_installation_service()

        async def trace(message: str) -> None:
            logger.info("recovery task=%s %s", task_id[:8], message)
            await tm.append_output(task_id, f"[TRACE] {message}")

        await tm.append_output(task_id, "[RECOVERY] Backend restart detected. Starting automatic recovery for interrupted task.")
        try:
            if task.current_module == "CRR_PACK":
                await _restore_on_crr_failure(task_id, request, svc, trace)
                task.error = "Recovered after backend restart; retry CRR if needed"
                await tm.update_status(task_id, "failed", "Recovered after backend restart; retry CRR if needed")
            elif task.current_module == "SANC_PACK":
                await _restore_on_sanc_failure(task_id, request, svc, trace)
                task.error = "Recovered after backend restart; retry SANC if needed"
                await tm.update_status(task_id, "failed", "Recovered after backend restart; retry SANC if needed")
            elif task.current_module == "ECM_PACK":
                await _restore_bd_on_ecm_failure(task_id, request, svc, trace)
                task.error = "Recovered after backend restart; retry ECM if needed"
                await tm.update_status(task_id, "failed", "Recovered after backend restart; retry ECM if needed")
            elif task.current_module == "BD_PACK":
                if (request.installation_mode or "fresh").lower() == "fresh":
                    cleanup = await svc.cleanup_failed_fresh_installation(request.host, request.username, request.password)
                    await tm.append_output(task_id, "\n".join(cleanup.get("logs", [])))
                    verify = await svc.verify_fresh_cleanup(request.host, request.username, request.password)
                    await tm.append_output(task_id, "\n".join(verify.get("logs", [])))
                    tm.save_task_context(
                        task_id,
                        cleanup_status="completed" if verify.get("success") else "failed",
                        cleanup_mode="restart-recovery",
                        cleanup_failures=verify.get("remaining_paths", []),
                    )
                    task.error = "Recovered after backend restart; retry BD if needed"
                    await tm.update_status(task_id, "failed", "Recovered after backend restart; retry BD if needed")
                else:
                    task.error = "Backend restarted during BD task; no auto-cleanup for non-fresh install"
                    await tm.update_status(task_id, "failed", "Backend restarted during BD task; no auto-cleanup for non-fresh install")
            else:
                task.error = "Backend restarted during task; manual retry required"
                await tm.update_status(task_id, "failed", "Backend restarted during task; manual retry required")
        except Exception as exc:
            logger.exception("Automatic interrupted-task recovery failed for %s", task_id)
            await tm.append_output(task_id, f"[RECOVERY] Automatic recovery failed: {exc}")
            task.error = "Automatic recovery failed after backend restart"
            await tm.update_status(task_id, "failed", "Automatic recovery failed after backend restart")
