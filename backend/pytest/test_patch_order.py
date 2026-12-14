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
