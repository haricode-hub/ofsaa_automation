import asyncio

from services.installer import InstallerService

GB = 1024 * 1024  # in KB


def _check(stdout, **kwargs):
    class Ssh:
        async def execute_command(self, *args, **_kwargs):
            return {"success": True, "stdout": stdout, "stderr": ""}

    installer = InstallerService.__new__(InstallerService)
    installer.ssh_service = Ssh()
    params = {"source_dir": "/u01/OFSAA", "backup_dir": "/u01", "include_backup": True, **kwargs}
    return asyncio.run(installer.check_upgrade_disk_space("h", "u", "p", **params))


def test_blocks_when_backup_and_working_space_do_not_fit():
    result = _check(f"SRC_FREE={14 * GB}\nBKP_FREE={14 * GB}\nSAME_FS=1\nSRC_USED={25 * GB}\n")
    assert not result["success"]
    assert "14.0 GB free, about 21.0 GB needed" in result["error"]


def test_passes_with_enough_space():
    result = _check(f"SRC_FREE={30 * GB}\nBKP_FREE={30 * GB}\nSAME_FS=1\nSRC_USED={25 * GB}\n")
    assert result["success"]


def test_backup_on_another_filesystem_is_checked_separately():
    result = _check(f"SRC_FREE={10 * GB}\nBKP_FREE={5 * GB}\nSAME_FS=0\nSRC_USED={25 * GB}\n")
    assert not result["success"]
    assert result["error"].startswith("Not enough disk space on /u01:")


def test_counts_the_copies_the_aai_installer_makes():
    stdout = f"SRC_FREE={14 * GB}\nBKP_FREE={14 * GB}\nSAME_FS=1\nCOPY_USED={12 * GB}\n"
    result = _check(stdout, include_backup=False, installer_copy_dirs=("/u01/OFSAA/FICHOME",))
    assert not result["success"]


def test_unreadable_disk_usage_fails_the_check():
    assert not _check("")["success"]
