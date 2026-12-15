from services.installer import InstallerService

VALUES = {
    "execute_pre_post_scripts": "1", "big_data_enable": "FALSE", "rr_upload_model": "1",
    "rrs_data_tbsp": "RRS_TABLE_SPACE", "rrs_index_tbsp": "RRS_INDEX_TABLE_SPACE", "template_only": True,
}


def _template(*pairs):
    body = "".join(f'<Variable name="{n}">{v}</Variable>' for n, v in pairs)
    return f"<UserInteractions>{body}</UserInteractions>"


def test_fills_crr_placeholders():
    result = InstallerService._build_patch_config_xml(_template(
        ("RR_UPLOAD_MODEL", "##OFS_RRS_UPLOAD_DM##"),
        ("DATA_TABLE_SPACE", "##OFS_RRS_DATA_TBSP##"),
        ("INDEX_TABLE_SPACE", "##OFS_RRS_INDEX_TBSP##"),
        ("EXECUTE_PRE_AND_POST_SCRIPTS", "##EXECUTE_PRE_AND_POST_SCRIPTS##"),
    ), VALUES)
    assert "error" not in result
    for expected in ('"RR_UPLOAD_MODEL">1<', '"DATA_TABLE_SPACE">RRS_TABLE_SPACE<',
                     '"INDEX_TABLE_SPACE">RRS_INDEX_TABLE_SPACE<', '"EXECUTE_PRE_AND_POST_SCRIPTS">1<'):
        assert expected in result["xml"]


def test_crr_values_are_not_added_to_other_patches():
    result = InstallerService._build_patch_config_xml(
        _template(("BIG_DATA_ENABLE", "FALSE")), {**VALUES, "template_only": False},
    )
    assert "TABLE_SPACE" not in result["xml"]
    assert "RR_UPLOAD_MODEL" not in result["xml"]
