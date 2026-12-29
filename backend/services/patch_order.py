"""Patch order for environments with the CRR base installed.

Each patch applied successfully is recorded on the target server; a patch is
blocked until every earlier required patch is recorded. Nothing here is used
when ``crr_base_installed`` is off.
"""
from services.utils import shell_escape

APPLIED_PATCHES_FILE = "/home/oracle/.ofsaa_applied_patches"

# (patch_id, label) in the order they must be applied.
CRR_PATCH_ORDER = [
    ("38708811", "BD prescript"),
    ("37515870", "BD 8.1.2.0.22 CRR additional"),
    ("36420089", "AAI 8.1.2.5"),
    ("37025880", "BD 8.1.2.9"),
    ("37013828", "ECM 8.1.2.9"),
    ("37586943", "SANC 8.1.2.9"),
    ("37529329", "CRR 8.1.2.0.2"),
    ("37529337", "CRR 8.1.2.0.3"),
    ("37344204", "CRR 8.1.2.9"),
]
# 8.1.2.12 (BFA installation document, "Version 8.1.2.12 with CRR"): same shape, newer patches.
# Only the 8.1.2.0 base is required; 8.1.2.9 is not.
CRR_PATCH_ORDER_81212 = [
    ("38708811", "BD prescript"),
    ("37515870", "BD 8.1.2.0.22 CRR additional"),
    # CRR prerequisites come before the AAI 8.1.2.6 upgrade (CRR 8.1.2.12 guide,
    # Pre-Installation steps 2 and 3).
    ("37529329", "CRR 8.1.2.0.2"),
    ("37529337", "CRR 8.1.2.0.3"),
    ("38681161", "AAI 8.1.2.6"),
    ("39073828", "BD 8.1.2.12"),
    ("39025972", "ECM 8.1.2.12"),
    ("39107415", "SANC 8.1.2.12"),
    ("39694032", "CRR 8.1.2.12"),
]
PATCH_ORDERS = {"8.1.2.9": CRR_PATCH_ORDER, "8.1.2.12": CRR_PATCH_ORDER_81212}
# Only applied when SANC is installed, so later patches do not wait for it.
OPTIONAL_PATCHES = {"37586943", "39107415"}
# Never applied on a CRR environment.
EXCLUDED_PATCHES = {"37538920"}


def check_patch_order(
    patch_id: str, applied: set, *, skip_order_check: bool = False, version: str = "8.1.2.9"
) -> dict:
    """Return {"success", "logs", "error"} for applying ``patch_id`` after ``applied``."""
    order = PATCH_ORDERS.get(version, CRR_PATCH_ORDER)
    if patch_id in EXCLUDED_PATCHES:
        return {
            "success": False,
            "logs": [],
            "error": f"Patch {patch_id} must not be applied when the CRR base is installed",
        }
    ids = [pid for pid, _ in order]
    if patch_id not in ids:
        return {
            "success": True,
            "logs": [f"[WARN] Patch {patch_id} is not in the {version} CRR patch order; order not checked"],
        }

    earlier = order[: ids.index(patch_id)]
    logs = [
        f"[WARN] {label} ({pid}) is not recorded; if SANC is installed, apply it before this patch"
        for pid, label in earlier
        if pid in OPTIONAL_PATCHES and pid not in applied
    ]
    missing = [f"{pid} ({label})" for pid, label in earlier if pid not in OPTIONAL_PATCHES and pid not in applied]
    if not missing:
        logs.append(f"[OK] CRR patch order check passed for {patch_id}")
        return {"success": True, "logs": logs}
    if skip_order_check:
        logs.append(f"[WARN] Order check skipped; not recorded on this server: {', '.join(missing)}")
        return {"success": True, "logs": logs}
    return {
        "success": False,
        "logs": logs,
        "error": (
            f"Apply these patches first: {', '.join(missing)}. If they were applied outside this tool, "
            "enable 'Skip patch order check'."
        ),
    }


async def read_applied_patches(ssh_service, host: str, username: str, password: str) -> dict:
    """Patch ids recorded on the target server (empty set when the file does not exist)."""
    path = shell_escape(APPLIED_PATCHES_FILE)
    result = await ssh_service.execute_command(
        host, username, password, f"if [ -f {path} ]; then cat {path}; fi"
    )
    if not result.get("success"):
        return {"success": False, "error": result.get("stderr") or f"Could not read {APPLIED_PATCHES_FILE}"}
    applied = {line.split()[0] for line in (result.get("stdout") or "").splitlines() if line.strip()}
    return {"success": True, "applied": applied}


async def record_applied_patch(ssh_service, host: str, username: str, password: str, patch_id: str) -> dict:
    path = shell_escape(APPLIED_PATCHES_FILE)
    result = await ssh_service.execute_command(
        host, username, password,
        f"echo {shell_escape(patch_id)} \"$(date '+%Y-%m-%d %H:%M:%S')\" >> {path}",
    )
    if not result.get("success"):
        return {"success": False, "error": result.get("stderr") or f"Could not write {APPLIED_PATCHES_FILE}"}
    return {"success": True}
