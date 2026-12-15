import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.patch_order import CRR_PATCH_ORDER, check_patch_order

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
