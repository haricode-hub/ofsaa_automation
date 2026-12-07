import base64
import json
import os
import posixpath
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from services.ssh_service import SSHService
from services.utils import shell_escape

# Manifests live on the DB server, next to the Data Pump dumps they describe
# (<dir>/<app_host>/<TAG>_<timestamp>.json). Nothing is stored on the backend machine.
# Override with OFSAA_BACKUP_MANIFEST_REMOTE_DIR.
REMOTE_MANIFEST_DIR = os.getenv("OFSAA_BACKUP_MANIFEST_REMOTE_DIR", "/u01/backup/ofsaa/manifests")


@dataclass(frozen=True)
class DbTarget:
    """SSH login of the DB server that holds the manifests."""
    host: str
    username: str
    password: str


class BackupManifestService:
    def __init__(self, ssh_service: SSHService, manifest_dir: Optional[str] = None) -> None:
        self.ssh_service = ssh_service
        self.manifest_dir = (manifest_dir or REMOTE_MANIFEST_DIR).rstrip("/")

    def _host_dir(self, host: str) -> str:
        safe_host = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in host)
        return posixpath.join(self.manifest_dir, safe_host)

    @staticmethod
    def _safe_tag(tag: str) -> str:
        if not tag.isalnum():
            raise ValueError(f"Invalid backup tag: {tag!r}")
        return tag

    async def _run(self, db: DbTarget, cmd: str) -> dict:
        return await self.ssh_service.execute_command(db.host, db.username, db.password, cmd, timeout=120)

    def build_manifest(
        self,
        *,
        app_host: str,
        db_host: str,
        tag: str,
        db_service: str,
        schemas: list[str],
        app_backup_path: str,
        dump_prefix: str,
        dump_timestamp: str,
        metadata_path: str,
        app_backup_size: Optional[int] = None,
        metadata_size: Optional[int] = None,
    ) -> dict[str, Any]:
        return {
            "created_at": datetime.utcnow().isoformat() + "Z",
            "status": "complete",
            "tag": tag,
            "app_host": app_host,
            "db_host": db_host,
            "db_service": db_service,
            "schemas": sorted(schema.upper() for schema in schemas if schema),
            "app_backup": {
                "path": app_backup_path,
                "size": app_backup_size,
            },
            "db_backup": {
                "dump_prefix": dump_prefix,
                "dump_timestamp": dump_timestamp,
                "metadata_path": metadata_path,
                "metadata_size": metadata_size,
            },
        }

    async def write_manifest(self, db: DbTarget, host: str, tag: str, manifest: dict[str, Any]) -> str:
        """Write the manifest on the DB server; returns its remote path."""
        tag = self._safe_tag(tag)
        timestamp = manifest.get("db_backup", {}).get("dump_timestamp") or datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        host_dir = self._host_dir(host)
        path = posixpath.join(host_dir, f"{tag}_{timestamp}.json")
        body = {k: v for k, v in manifest.items() if k != "manifest_path"}
        encoded = base64.b64encode(json.dumps(body, indent=2, sort_keys=True).encode("utf-8")).decode("ascii")
        tmp = f"{path}.tmp"
        cmd = (
            f"mkdir -p {shell_escape(host_dir)} && "
            f"echo {shell_escape(encoded)} | base64 -d > {shell_escape(tmp)} && "
            f"mv -f {shell_escape(tmp)} {shell_escape(path)} && echo MANIFEST_WRITTEN"
        )
        result = await self._run(db, cmd)
        if "MANIFEST_WRITTEN" not in (result.get("stdout") or ""):
            raise RuntimeError(
                f"Could not write backup manifest {path} on {db.host}: "
                f"{(result.get('stderr') or result.get('stdout') or '').strip()}"
            )
        return path

    async def load_latest_manifest(self, db: DbTarget, host: str, tag: str) -> Optional[dict[str, Any]]:
        tag = self._safe_tag(tag)
        host_dir = self._host_dir(host)
        cmd = (
            f"f=$(ls -1 {shell_escape(host_dir)}/{tag}_*.json 2>/dev/null | sort -r | head -1); "
            f'[ -n "$f" ] && echo "MANIFEST_PATH=$f" && cat "$f"'
        )
        result = await self._run(db, cmd)
        out = result.get("stdout") or ""
        first, _, rest = out.partition("\n")
        if not first.startswith("MANIFEST_PATH="):
            return None
        try:
            data = json.loads(rest)
        except json.JSONDecodeError:
            return None
        data["manifest_path"] = f"{db.host}:{first[len('MANIFEST_PATH='):].strip()}"
        return data

    async def purge_manifests_for_tags(self, db: DbTarget, host: str, tags: list[str]) -> list[str]:
        """Delete all manifests for the given tags of a host (on the DB server).

        Called after BD is force-reinstalled to invalidate stale ECM/SANC manifests
        that no longer represent the current server state.

        Returns list of deleted file paths.
        """
        host_dir = self._host_dir(host)
        patterns = " ".join(f"{shell_escape(host_dir)}/{self._safe_tag(t)}_*.json" for t in tags)
        cmd = f'for f in {patterns}; do [ -f "$f" ] && rm -f "$f" && echo "DELETED=$f"; done; true'
        result = await self._run(db, cmd)
        return [
            line[len("DELETED="):].strip()
            for line in (result.get("stdout") or "").splitlines()
            if line.startswith("DELETED=")
        ]

    async def validate_manifest(
        self,
        manifest: dict[str, Any],
        *,
        ssh_service: SSHService,
        app_ssh_host: str,
        app_ssh_username: str,
        app_ssh_password: str,
        db_ssh_host: str,
        db_ssh_username: str,
        db_ssh_password: str,
        expected_tag: str,
    ) -> dict[str, Any]:
        logs: list[str] = []

        if manifest.get("status") != "complete":
            logs.append("[BACKUP-GOVERNOR] Manifest status is not complete")
            return {"valid": False, "logs": logs}

        if manifest.get("tag") != expected_tag:
            logs.append(f"[BACKUP-GOVERNOR] Manifest tag mismatch: expected {expected_tag}, found {manifest.get('tag')}")
            return {"valid": False, "logs": logs}

        app_path = manifest.get("app_backup", {}).get("path")
        if not app_path:
            logs.append("[BACKUP-GOVERNOR] Manifest missing application backup path")
            return {"valid": False, "logs": logs}

        app_check = await ssh_service.execute_command(
            app_ssh_host,
            app_ssh_username,
            app_ssh_password,
            f"test -s {shell_escape(app_path)} && stat --format='%s' {shell_escape(app_path)}",
        )
        app_size = (app_check.get("stdout") or "").strip()
        if not app_check.get("success") or not app_size.isdigit() or int(app_size) <= 0:
            logs.append(f"[BACKUP-GOVERNOR] Application backup is missing or empty: {app_path}")
            return {"valid": False, "logs": logs}
        logs.append(f"[BACKUP-GOVERNOR] Application backup verified: {app_path}")

        metadata_path = manifest.get("db_backup", {}).get("metadata_path")
        dump_prefix = manifest.get("db_backup", {}).get("dump_prefix")
        if not metadata_path or not dump_prefix:
            logs.append("[BACKUP-GOVERNOR] Manifest missing DB backup metadata or dump prefix")
            return {"valid": False, "logs": logs}

        metadata_check = await ssh_service.execute_command(
            db_ssh_host,
            db_ssh_username,
            db_ssh_password,
            f"test -s {shell_escape(metadata_path)} && stat --format='%s' {shell_escape(metadata_path)}",
        )
        metadata_size = (metadata_check.get("stdout") or "").strip()
        if not metadata_check.get("success") or not metadata_size.isdigit() or int(metadata_size) <= 0:
            logs.append(f"[BACKUP-GOVERNOR] Restore metadata is missing or empty: {metadata_path}")
            return {"valid": False, "logs": logs}
        logs.append(f"[BACKUP-GOVERNOR] Restore metadata verified: {metadata_path}")

        dump_check_cmd = (
            f"count=$(ls -1 /u01/backup/ofsaa/{dump_prefix}_*.dmp 2>/dev/null | wc -l); "
            f"if [ \"$count\" -gt 0 ]; then echo $count; else exit 1; fi"
        )
        dump_check = await ssh_service.execute_command(
            db_ssh_host,
            db_ssh_username,
            db_ssh_password,
            dump_check_cmd,
        )
        dump_count = (dump_check.get("stdout") or "").strip()
        if not dump_check.get("success") or not dump_count.isdigit() or int(dump_count) <= 0:
            logs.append(f"[BACKUP-GOVERNOR] No dump files found for prefix: {dump_prefix}")
            return {"valid": False, "logs": logs}
        logs.append(f"[BACKUP-GOVERNOR] DB dump files verified: prefix={dump_prefix}, count={dump_count}")

        manifest["validated_at"] = datetime.utcnow().isoformat() + "Z"
        return {"valid": True, "logs": logs, "manifest": manifest}
