from services.installer import InstallerService
from services.ssh_service import SSHService
from services.validation import ValidationService

SCHEMA_XML = """<APPPACKSCHEMA>
<JDBC_URL>jdbc:oracle:thin:@//1.1.1.1:1521/OLD</JDBC_URL>
<HOST>old</HOST>
<SETUPINFO NAME="DEV" PREFIX_SCHEMA_NAME="N" />
<PASSWORD APPLYSAMEFORALL="Y" DEFAULT="" />
<TABLESPACES>
<TABLESPACE NAME="OFS_RRS_DATA_TBSP" VALUE="RRS_TABLE_SPACE" DATAFILE="/old/dir/rr_data_tablespace.dbf" SIZE="512M" AUTOEXTEND="ON" ENCRYPT="OFF" />
</TABLESPACES>
<SCHEMAS>
<SCHEMA TYPE="CONFIG" NAME="FCCMCONFIG" PASSWORD="" APP_ID="OFS_AAI" />
<SCHEMA TYPE="ATOMIC" NAME="FCCMATOMIC" PASSWORD="" APP_ID="OFS_RRS" INFODOM=""/>
</SCHEMAS>
</APPPACKSCHEMA>
"""

PROPS = """##Start: User input required for silent installer.

RR_UPLOAD_MODEL=##OFS_RRS_UPLOAD_DM##

##End: User input required for silent installer.
RRINFODOM=##OFS_RRS_INFODOM_NAME##
BIG_DATA_ENABLE=FALSE
"""


def make_installer():
    ssh = SSHService()
    return InstallerService(ssh, ValidationService(ssh))


def test_crr_schema_patch():
    out = make_installer()._patch_ofs_crr_schema_in_content(
        SCHEMA_XML,
        crr_schema_jdbc_host="192.168.3.206", crr_schema_jdbc_port=1521, crr_schema_jdbc_service="FCCMDB.x.com",
        crr_schema_host="192.168.3.207", crr_schema_setup_env="UAT", crr_schema_apply_same_for_all="Y",
        crr_schema_default_password="pw1", crr_schema_datafile_dir="/new/dir/",
        crr_schema_config_schema_name="CFG", crr_schema_atomic_schema_name="ATM",
    )
    assert "jdbc:oracle:thin:@//192.168.3.206:1521/FCCMDB.x.com" in out
    assert "<HOST>192.168.3.207</HOST>" in out
    assert 'SETUPINFO NAME="UAT" PREFIX_SCHEMA_NAME="N"' in out
    assert 'DEFAULT="pw1"' in out
    assert 'DATAFILE="/new/dir/rr_data_tablespace.dbf"' in out
    assert 'AUTOEXTEND="ON"' in out  # not provided -> kept
    assert 'TYPE="CONFIG" NAME="CFG"' in out and 'TYPE="ATOMIC" NAME="ATM"' in out


def test_crr_properties_only_upload_model_changes():
    out = make_installer()._patch_ecm_default_properties_content(PROPS, updates={"RR_UPLOAD_MODEL": "1"})
    assert "RR_UPLOAD_MODEL=1\n" in out
    assert out.replace("RR_UPLOAD_MODEL=1", "RR_UPLOAD_MODEL=##OFS_RRS_UPLOAD_DM##") == PROPS


def test_crr_schema_adds_is_tcps_and_prefix():
    kit = '<APPPACKSCHEMA>\n\t<APP_PACK_ID>OFS_CRR_PACK</APP_PACK_ID>\n\t <JDBC_URL></JDBC_URL>\n\t<SETUPINFO NAME="DEV" PREFIX_SCHEMA_NAME="Y" />\n</APPPACKSCHEMA>\n'
    inst = make_installer()
    kw = dict(crr_schema_prefix_schema_name="N", crr_schema_jdbc_host="h", crr_schema_jdbc_port=1521, crr_schema_jdbc_service="s")
    out = inst._patch_ofs_crr_schema_in_content(kit, **kw)
    assert out.index("<IS_TCPS>FALSE</IS_TCPS>") < out.index("<JDBC_URL>")
    assert out.index("<APP_PACK_ID>") < out.index("<IS_TCPS>")
    assert 'PREFIX_SCHEMA_NAME="N"' in out
    assert inst._patch_ofs_crr_schema_in_content(out, **kw) == out  # idempotent, no second IS_TCPS


def test_crr_is_tcps_from_ui_value():
    inst = make_installer()
    kit = '<A>\n\t<APP_PACK_ID>P</APP_PACK_ID>\n\t <JDBC_URL></JDBC_URL>\n</A>\n'
    assert "<IS_TCPS>FALSE</IS_TCPS>" in inst._patch_ofs_crr_schema_in_content(kit)  # default
    out = inst._patch_ofs_crr_schema_in_content(kit, crr_schema_is_tcps="TRUE")
    assert "<IS_TCPS>TRUE</IS_TCPS>" in out and out.count("IS_TCPS>") == 2
    again = inst._patch_ofs_crr_schema_in_content(out, crr_schema_is_tcps="FALSE")  # existing line is updated
    assert "<IS_TCPS>FALSE</IS_TCPS>" in again and again.count("IS_TCPS>") == 2
