import re

from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Any, Optional, List, Dict, Literal

class InstallationRequest(BaseModel):
    """Schema for installation request"""
    host: str = Field(..., description="Target host IP address or hostname")
    username: str = Field(..., description="Root username for SSH connection")
    password: str = Field(..., description="Root password for SSH connection")
    
    # Checkpoint/Resume support (repurposed: resume ECM from BD backup)
    resume_from_checkpoint: bool = Field(default=False, description="Resume from BD backup (skip BD Pack, start ECM from backup restore point)")
    
    # Database SYS/DBA password for backup/restore/cleanup operations
    db_sys_password: Optional[str] = Field(default=None, description="Oracle SYS password for sqlplus connections (backup/restore/schema cleanup)")

    # Dedicated backup/restore schema identifiers (used for expdp/impdp across ALL modules)
    # These are separate from the XML-patching fields and are shown in the Main Configuration section.
    backup_schema_atomic: Optional[str] = Field(default=None, description="ATOMIC schema name used for backup/restore (expdp/impdp)")
    backup_schema_config: Optional[str] = Field(default=None, description="CONFIG schema name used for backup/restore (expdp/impdp)")
    backup_jdbc_service: Optional[str] = Field(default=None, description="DB service name used for backup/restore connections")

    # Profile variables that user can customize
    fic_home: Optional[str] = Field(default="/u01/OFSAA/FICHOME", description="FIC_HOME path")
    java_home: Optional[str] = Field(default=None, description="Custom JAVA_HOME path (optional)")
    java_bin: Optional[str] = Field(default=None, description="Custom JAVA_BIN path (optional)")
    oracle_sid: Optional[str] = Field(default="OFSAADB", description="Oracle SID")

    # OFS_BD_SCHEMA_IN.xml user-driven inputs (optional)
    schema_jdbc_host: Optional[str] = Field(default=None, description="DB host for JDBC_URL")
    schema_jdbc_port: Optional[int] = Field(default=1521, description="DB port for JDBC_URL")
    schema_jdbc_service: Optional[str] = Field(default=None, description="DB service name for JDBC_URL")
    schema_host: Optional[str] = Field(default=None, description="Value for <HOST> in OFS_BD_SCHEMA_IN.xml")
    schema_setup_env: Optional[str] = Field(default=None, description="SETUPINFO NAME (DEV/UAT/PROD etc.)")
    schema_apply_same_for_all: Optional[str] = Field(default="Y", description="PASSWORD APPLYSAMEFORALL (Y/N)")
    schema_default_password: Optional[str] = Field(default=None, description="PASSWORD DEFAULT value")
    schema_datafile_dir: Optional[str] = Field(
        default=None,
        description="Base directory for TABLESPACE DATAFILE paths; filename will be preserved",
    )
    schema_tablespace_autoextend: Optional[str] = Field(default=None, description="TABLESPACE AUTOEXTEND (ON/OFF)")
    schema_external_directory_value: Optional[str] = Field(default=None, description="DIRECTORY VALUE path")
    schema_config_schema_name: Optional[str] = Field(default=None, description="SCHEMA TYPE=CONFIG NAME value")
    schema_atomic_schema_name: Optional[str] = Field(default=None, description="SCHEMA TYPE=ATOMIC NAME value (applies to all)")

    # OFS_BD_PACK.xml user-driven inputs (optional): APP_ID -> ENABLE flag (True => YES, False => blank)
    pack_app_enable: Optional[Dict[str, bool]] = Field(default=None, description="Application enablement map for OFS_BD_PACK.xml")

    # default.properties user-driven inputs (optional)
    prop_base_country: Optional[str] = Field(default=None, description="BASE_COUNTRY")
    prop_default_jurisdiction: Optional[str] = Field(default=None, description="DEFAULT_JURISDICTION")
    prop_smtp_host: Optional[str] = Field(default=None, description="SMTP_HOST")
    prop_partition_date_format: Optional[str] = Field(default="DD-MM-YYYY", description="PARTITION_DATE_FORMAT")
    prop_datadumpdt_minus_0: Optional[str] = Field(default=None, description="DATADUMPDT_MINUS_0")
    prop_endthisweek_minus_00: Optional[str] = Field(default=None, description="ENDTHISWEEK_MINUS_00")
    prop_startnextmnth_minus_00: Optional[str] = Field(default=None, description="STARTNEXTMNTH_MINUS_00")
    prop_analyst_data_source: Optional[str] = Field(default="ANALYST", description="ANALYST_DATA_SOURCE")
    prop_miner_data_source: Optional[str] = Field(default="MINER", description="MINER_DATA_SOURCE")
    prop_web_service_user: Optional[str] = Field(default=None, description="WEB_SERVICE_USER")
    prop_web_service_password: Optional[str] = Field(default=None, description="WEB_SERVICE_PASSWORD")
    prop_nls_length_semantics: Optional[str] = Field(default="CHAR", description="NLS_LENGTH_SEMANTICS")
    prop_configure_obiee: Optional[str] = Field(default="0", description="CONFIGURE_OBIEE (0-9)")
    prop_obiee_url: Optional[str] = Field(default="", description="OBIEE_URL (can be empty)")
    prop_sw_rmiport: Optional[str] = Field(default="8204", description="SW_RMIPORT")
    prop_big_data_enable: Optional[str] = Field(default="FALSE", description="BIG_DATA_ENABLE (TRUE/FALSE)")
    prop_sqoop_working_dir: Optional[str] = Field(default="", description="SQOOP_WORKING_DIR")
    prop_ssh_auth_alias: Optional[str] = Field(default="", description="SSH_AUTH_ALIAS")
    prop_ssh_host_name: Optional[str] = Field(default="", description="SSH_HOST_NAME")
    prop_ssh_port: Optional[str] = Field(default="", description="SSH_PORT")
    prop_cssource: Optional[str] = Field(default="", description="CSSOURCE")
    prop_csloadtype: Optional[str] = Field(default="", description="CSLOADTYPE")
    prop_crrsource: Optional[str] = Field(default="", description="CRRSOURCE")
    prop_crrloadtype: Optional[str] = Field(default="", description="CRRLOADTYPE")
    prop_fsdf_upload_model: Optional[str] = Field(default="1", description="FSDF_UPLOAD_MODEL (0/1)")

    # OFSAAI_InstallConfig.xml user-driven inputs (optional)
    aai_webappservertype: Optional[str] = Field(default="3", description="WEBAPPSERVERTYPE (1/2/3)")
    aai_dbserver_ip: Optional[str] = Field(default=None, description="DBSERVER_IP")
    aai_oracle_service_name: Optional[str] = Field(default=None, description="ORACLE_SID/SERVICE_NAME")
    aai_abs_driver_path: Optional[str] = Field(default=None, description="ABS_DRIVER_PATH")
    aai_olap_server_implementation: Optional[str] = Field(default="0", description="OLAP_SERVER_IMPLEMENTATION")
    aai_sftp_enable: Optional[str] = Field(default="1", description="SFTP_ENABLE")
    aai_file_transfer_port: Optional[str] = Field(default="22", description="FILE_TRANSFER_PORT")
    aai_javaport: Optional[str] = Field(default="9999", description="JAVAPORT")
    aai_nativeport: Optional[str] = Field(default="6666", description="NATIVEPORT")
    aai_agentport: Optional[str] = Field(default="6510", description="AGENTPORT")
    aai_iccport: Optional[str] = Field(default="6507", description="ICCPORT")
    aai_iccnativeport: Optional[str] = Field(default="6509", description="ICCNATIVEPORT")
    aai_olapport: Optional[str] = Field(default="10101", description="OLAPPORT")
    aai_msgport: Optional[str] = Field(default="6501", description="MSGPORT")
    aai_routerport: Optional[str] = Field(default="6502", description="ROUTERPORT")
    aai_amport: Optional[str] = Field(default="6506", description="AMPORT")
    aai_https_enable: Optional[str] = Field(default="1", description="HTTPS_ENABLE")
    aai_web_server_ip: Optional[str] = Field(default=None, description="WEB_SERVER_IP")
    aai_web_server_port: Optional[str] = Field(default="7002", description="WEB_SERVER_PORT")
    aai_context_name: Optional[str] = Field(default="FICHOME", description="CONTEXT_NAME")
    aai_webapp_context_path: Optional[str] = Field(default=None, description="WEBAPP_CONTEXT_PATH")
    aai_web_local_path: Optional[str] = Field(default="/u01/OFSAA/FTPSHARE", description="WEB_LOCAL_PATH")
    aai_weblogic_domain_home: Optional[str] = Field(default=None, description="WEBLOGIC_DOMAIN_HOME")
    aai_ftspshare_path: Optional[str] = Field(default="/u01/OFSAA/FTPSHARE", description="OFSAAI_FTPSHARE_PATH")
    aai_sftp_user_id: Optional[str] = Field(default="oracle", description="OFSAAI_SFTP_USER_ID")
    installation_mode: Literal["fresh", "addon"] = Field(
        default="fresh",
        description="Installation mode: fresh/addon",
    )
    install_sanc: Optional[bool] = Field(default=None, description="Install SANC module")
    install_crr: Optional[bool] = Field(default=None, description="Install CRR (OFS_CRR_PACK) module")

    # ============== CRR MODULE FIELDS ==============
    # OFS_CRR_SCHEMA_IN.xml fields (OFSAAI_InstallConfig.xml reuses the aai_* fields)
    crr_schema_jdbc_host: Optional[str] = Field(default=None, description="CRR DB host for JDBC_URL")
    crr_schema_jdbc_port: Optional[int] = Field(default=1521, description="CRR DB port for JDBC_URL")
    crr_schema_jdbc_service: Optional[str] = Field(default=None, description="CRR DB service name for JDBC_URL")
    crr_schema_host: Optional[str] = Field(default=None, description="CRR application hostname")
    crr_schema_setup_env: Optional[str] = Field(default="DEV", description="CRR SETUPINFO NAME")
    crr_schema_is_tcps: Optional[str] = Field(default="FALSE", description="CRR IS_TCPS (TRUE/FALSE)")
    crr_schema_prefix_schema_name: Optional[str] = Field(default="N", description="CRR SETUPINFO PREFIX_SCHEMA_NAME (Y/N)")
    crr_schema_apply_same_for_all: Optional[str] = Field(default="Y", description="CRR PASSWORD APPLYSAMEFORALL (Y/N)")
    crr_schema_default_password: Optional[str] = Field(default=None, description="CRR schema password")
    crr_schema_datafile_dir: Optional[str] = Field(default=None, description="CRR datafile directory base path")
    crr_schema_tablespace_autoextend: Optional[str] = Field(default=None, description="CRR TABLESPACE AUTOEXTEND (ON/OFF); empty keeps the XML value")
    crr_schema_config_schema_name: Optional[str] = Field(default=None, description="CRR CONFIG schema name")
    crr_schema_atomic_schema_name: Optional[str] = Field(default=None, description="CRR ATOMIC schema name")
    # OFS_RRS default.properties
    crr_rr_upload_model: Optional[str] = Field(default="1", description="CRR RR_UPLOAD_MODEL")

    # Module selection flags
    install_bdpack: bool = Field(default=False, description="Install BD Pack module")
    install_ecm: bool = Field(default=False, description="Install ECM module")

    # Optional SSH credentials to run DB-side operations on the DB server
    db_ssh_host: Optional[str] = Field(default=None, description="Optional SSH host for DB server to execute backup/restore scripts on the DB host")
    db_ssh_username: Optional[str] = Field(default=None, description="SSH username for DB host (optional)")
    db_ssh_password: Optional[str] = Field(default=None, description="SSH password for DB host (optional)")

    # ============== ECM MODULE FIELDS ==============
    # OFS_ECM_SCHEMA_IN.xml fields
    ecm_schema_jdbc_host: Optional[str] = Field(default=None, description="ECM DB host for JDBC_URL")
    ecm_schema_jdbc_port: Optional[int] = Field(default=1521, description="ECM DB port for JDBC_URL")
    ecm_schema_jdbc_service: Optional[str] = Field(default=None, description="ECM DB service name for JDBC_URL")
    ecm_schema_host: Optional[str] = Field(default=None, description="ECM Application hostname")
    ecm_schema_setup_env: Optional[str] = Field(default="DEV", description="ECM SETUPINFO NAME")
    ecm_schema_prefix_schema_name: Optional[str] = Field(default="N", description="ECM PREFIX_SCHEMA_NAME (Y/N)")
    ecm_schema_apply_same_for_all: Optional[str] = Field(default="Y", description="ECM PASSWORD APPLYSAMEFORALL")
    ecm_schema_default_password: Optional[str] = Field(default=None, description="ECM Schema password")
    ecm_schema_datafile_dir: Optional[str] = Field(default=None, description="ECM Datafile directory path")
    ecm_schema_config_schema_name: Optional[str] = Field(default=None, description="ECM CONFIG schema name")
    ecm_schema_atomic_schema_name: Optional[str] = Field(default=None, description="ECM ATOMIC schema name")

    # ECM default.properties fields
    ecm_prop_base_country: Optional[str] = Field(default="US", description="ECM BASE_COUNTRY")
    ecm_prop_default_jurisdiction: Optional[str] = Field(default="AMEA", description="ECM DEFAULT_JURISDICTION")
    ecm_prop_smtp_host: Optional[str] = Field(default=None, description="ECM SMTP_HOST")
    ecm_prop_web_service_user: Optional[str] = Field(default="oracle", description="ECM WEB_SERVICE_USER")
    ecm_prop_web_service_password: Optional[str] = Field(default=None, description="ECM WEB_SERVICE_PASSWORD")
    ecm_prop_nls_length_semantics: Optional[str] = Field(default="BYTE", description="ECM NLS_LENGTH_SEMANTICS")
    ecm_prop_analyst_data_source: Optional[str] = Field(default="ANALYST", description="ECM ANALYST_DATA_SOURCE")
    ecm_prop_miner_data_source: Optional[str] = Field(default="MINER", description="ECM MINER_DATA_SOURCE")
    ecm_prop_configure_obiee: Optional[str] = Field(default="0", description="ECM CONFIGURE_OBIEE")

    @model_validator(mode="after")
    def validate_installation_mode_rules(self):
        if self.installation_mode == "addon":
            if self.install_bdpack:
                raise ValueError("Addon mode cannot run BD Pack. Select ECM, SANC and/or CRR only.")
            if not (self.install_ecm or self.install_sanc or self.install_crr):
                raise ValueError("Addon mode requires ECM, SANC and/or CRR to be selected.")

        return self
    ecm_prop_fsdf_upload_model: Optional[str] = Field(default="0", description="ECM FSDF_UPLOAD_MODEL")
    ecm_prop_amlsource: Optional[str] = Field(default="OFSATOMIC", description="ECM AMLSOURCE")
    ecm_prop_kycsource: Optional[str] = Field(default="OFSATOMIC", description="ECM KYCSOURCE")
    ecm_prop_cssource: Optional[str] = Field(default="OFSATOMIC", description="ECM CSSOURCE")
    ecm_prop_externalsystemsource: Optional[str] = Field(default="OFSATOMIC", description="ECM EXTERNALSYSTEMSOURCE")
    ecm_prop_tbamlsource: Optional[str] = Field(default="OFSATOMIC", description="ECM TBAMLSOURCE")
    ecm_prop_fatcasource: Optional[str] = Field(default="OFSATOMIC", description="ECM FATCASOURCE")
    ecm_prop_ofsecm_datasrcname: Optional[str] = Field(default="FCCMINFO", description="ECM OFSECM_DATASRCNAME")
    ecm_prop_comn_gateway_ds: Optional[str] = Field(default="FCCMINFO", description="ECM COMN_GATWAY_DS")
    ecm_prop_t2jurl: Optional[str] = Field(default=None, description="ECM T2JURL")
    ecm_prop_j2turl: Optional[str] = Field(default=None, description="ECM J2TURL")
    ecm_prop_cmngtwyurl: Optional[str] = Field(default=None, description="ECM CMNGTWYURL")
    ecm_prop_bdurl: Optional[str] = Field(default=None, description="ECM BDURL")
    ecm_prop_ofss_wls_url: Optional[str] = Field(default=None, description="ECM OFSS_WLS_URL")
    ecm_prop_aai_url: Optional[str] = Field(default=None, description="ECM AAI_URL")
    ecm_prop_cs_url: Optional[str] = Field(default=None, description="ECM CS_URL")
    ecm_prop_arachnys_nns_service_url: Optional[str] = Field(default=None, description="ECM ARACHNYS_NNS_SERVICE_URL")

    # ECM OFSAAI_InstallConfig.xml fields (inherited from BD Pack structure)
    ecm_aai_webappservertype: Optional[str] = Field(default="3", description="ECM WEBAPPSERVERTYPE")
    ecm_aai_dbserver_ip: Optional[str] = Field(default=None, description="ECM DBSERVER_IP")
    ecm_aai_oracle_service_name: Optional[str] = Field(default=None, description="ECM ORACLE_SERVICE_NAME")
    ecm_aai_abs_driver_path: Optional[str] = Field(default=None, description="ECM ABS_DRIVER_PATH")
    ecm_aai_olap_server_implementation: Optional[str] = Field(default="0", description="ECM OLAP_SERVER_IMPLEMENTATION")
    ecm_aai_sftp_enable: Optional[str] = Field(default="1", description="ECM SFTP_ENABLE")
    ecm_aai_file_transfer_port: Optional[str] = Field(default="22", description="ECM FILE_TRANSFER_PORT")
    ecm_aai_javaport: Optional[str] = Field(default="9999", description="ECM JAVAPORT")
    ecm_aai_nativeport: Optional[str] = Field(default="6666", description="ECM NATIVEPORT")
    ecm_aai_agentport: Optional[str] = Field(default="6510", description="ECM AGENTPORT")
    ecm_aai_iccport: Optional[str] = Field(default="6507", description="ECM ICCPORT")
    ecm_aai_iccnativeport: Optional[str] = Field(default="6509", description="ECM ICCNATIVEPORT")
    ecm_aai_olapport: Optional[str] = Field(default="10101", description="ECM OLAPPORT")
    ecm_aai_msgport: Optional[str] = Field(default="6501", description="ECM MSGPORT")
    ecm_aai_routerport: Optional[str] = Field(default="6502", description="ECM ROUTERPORT")
    ecm_aai_amport: Optional[str] = Field(default="6506", description="ECM AMPORT")
    ecm_aai_https_enable: Optional[str] = Field(default="1", description="ECM HTTPS_ENABLE")
    ecm_aai_web_server_ip: Optional[str] = Field(default=None, description="ECM WEB_SERVER_IP")
    ecm_aai_web_server_port: Optional[str] = Field(default="7002", description="ECM WEB_SERVER_PORT")
    ecm_aai_context_name: Optional[str] = Field(default="FICHOME", description="ECM CONTEXT_NAME")
    ecm_aai_webapp_context_path: Optional[str] = Field(default=None, description="ECM WEBAPP_CONTEXT_PATH")
    ecm_aai_web_local_path: Optional[str] = Field(default="/u01/OFSAA/FTPSHARE", description="ECM WEB_LOCAL_PATH")
    ecm_aai_weblogic_domain_home: Optional[str] = Field(default=None, description="ECM WEBLOGIC_DOMAIN_HOME")
    ecm_aai_ftspshare_path: Optional[str] = Field(default="/u01/OFSAA/FTPSHARE", description="ECM OFSAAI_FTPSHARE_PATH")
    ecm_aai_sftp_user_id: Optional[str] = Field(default="oracle", description="ECM OFSAAI_SFTP_USER_ID")

    # ============== SANC MODULE FIELDS ==============
    # OFS_SANC_SCHEMA_IN.xml fields (mirrors BD Pack schema inputs)
    sanc_schema_jdbc_host: Optional[str] = Field(default=None, description="SANC DB host for JDBC_URL")
    sanc_schema_jdbc_port: Optional[int] = Field(default=1521, description="SANC DB port for JDBC_URL")
    sanc_schema_jdbc_service: Optional[str] = Field(default=None, description="SANC DB service name for JDBC_URL")
    sanc_schema_host: Optional[str] = Field(default=None, description="SANC application hostname")
    sanc_schema_setup_env: Optional[str] = Field(default="DEV", description="SANC SETUPINFO NAME (DEV/UAT/PROD etc.)")
    sanc_schema_apply_same_for_all: Optional[str] = Field(default="Y", description="SANC PASSWORD APPLYSAMEFORALL (Y/N)")
    sanc_schema_default_password: Optional[str] = Field(default=None, description="SANC schema password")
    sanc_schema_datafile_dir: Optional[str] = Field(default=None, description="SANC datafile directory base path")
    sanc_schema_tablespace_autoextend: Optional[str] = Field(default="OFF", description="SANC TABLESPACE AUTOEXTEND (ON/OFF)")
    sanc_schema_external_directory_value: Optional[str] = Field(default=None, description="SANC external DIRECTORY VALUE path")
    sanc_schema_config_schema_name: Optional[str] = Field(default=None, description="SANC CONFIG schema name")
    sanc_schema_atomic_schema_name: Optional[str] = Field(default=None, description="SANC ATOMIC schema name (applies to all ATOMIC schemas)")

    # SANC default.properties fields (CS/TFLT SWIFTINFO only)
    sanc_cs_swiftinfo: Optional[str] = Field(default=None, description="SWIFTINFO value for OFS_CS default.properties")
    sanc_tflt_swiftinfo: Optional[str] = Field(default=None, description="SWIFTINFO value for OFS_TFLT default.properties")

    # SANC OFSAAI_InstallConfig.xml fields (mirrors BD Pack structure)
    sanc_aai_webappservertype: Optional[str] = Field(default="3", description="SANC WEBAPPSERVERTYPE")
    sanc_aai_dbserver_ip: Optional[str] = Field(default=None, description="SANC DBSERVER_IP")
    sanc_aai_oracle_service_name: Optional[str] = Field(default=None, description="SANC ORACLE_SERVICE_NAME")
    sanc_aai_abs_driver_path: Optional[str] = Field(default=None, description="SANC ABS_DRIVER_PATH")
    sanc_aai_olap_server_implementation: Optional[str] = Field(default="0", description="SANC OLAP_SERVER_IMPLEMENTATION")
    sanc_aai_sftp_enable: Optional[str] = Field(default="1", description="SANC SFTP_ENABLE")
    sanc_aai_file_transfer_port: Optional[str] = Field(default="22", description="SANC FILE_TRANSFER_PORT")
    sanc_aai_javaport: Optional[str] = Field(default="9999", description="SANC JAVAPORT")
    sanc_aai_nativeport: Optional[str] = Field(default="6666", description="SANC NATIVEPORT")
    sanc_aai_agentport: Optional[str] = Field(default="6510", description="SANC AGENTPORT")
    sanc_aai_iccport: Optional[str] = Field(default="6507", description="SANC ICCPORT")
    sanc_aai_iccnativeport: Optional[str] = Field(default="6509", description="SANC ICCNATIVEPORT")
    sanc_aai_olapport: Optional[str] = Field(default="10101", description="SANC OLAPPORT")
    sanc_aai_msgport: Optional[str] = Field(default="6501", description="SANC MSGPORT")
    sanc_aai_routerport: Optional[str] = Field(default="6502", description="SANC ROUTERPORT")
    sanc_aai_amport: Optional[str] = Field(default="6506", description="SANC AMPORT")
    sanc_aai_https_enable: Optional[str] = Field(default="1", description="SANC HTTPS_ENABLE")
    sanc_aai_web_server_ip: Optional[str] = Field(default=None, description="SANC WEB_SERVER_IP")
    sanc_aai_web_server_port: Optional[str] = Field(default="7002", description="SANC WEB_SERVER_PORT")
    sanc_aai_context_name: Optional[str] = Field(default="FICHOME", description="SANC CONTEXT_NAME")
    sanc_aai_webapp_context_path: Optional[str] = Field(default=None, description="SANC WEBAPP_CONTEXT_PATH")
    sanc_aai_web_local_path: Optional[str] = Field(default="/u01/OFSAA/FTPSHARE", description="SANC WEB_LOCAL_PATH")
    sanc_aai_weblogic_domain_home: Optional[str] = Field(default=None, description="SANC WEBLOGIC_DOMAIN_HOME")
    sanc_aai_ftspshare_path: Optional[str] = Field(default="/u01/OFSAA/FTPSHARE", description="SANC OFSAAI_FTPSHARE_PATH")
    sanc_aai_sftp_user_id: Optional[str] = Field(default="oracle", description="SANC OFSAAI_SFTP_USER_ID")


class UpgradeRequest(BaseModel):
    """Schema for BD patch upgrade request.

    Isolated from InstallationRequest so the existing install/addon/force flows
    are not affected. Only the /upgrade endpoint uses this model.
    """
    host: str = Field(..., description="Target app server host")
    username: str = Field(..., description="SSH username")
    password: str = Field(..., description="SSH password")

    # Patch location and identity
    patch_id: str = Field(default="37538920", description="Patch folder/name under the kit root")
    patch_zip_name: str = Field(default="p37538920_81200_Generic.zip", description="Patch ZIP file name")
    kit_root: str = Field(
        default="/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK",
        description="OFS_BD_PACK kit root",
    )

    # PatchConfig.xml values
    schema_output_path: str = Field(
        default="/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK/schema_creator/OFS_BD_SCHEMA_OUTPUT.xml",
        description="SCHEMA_OUT_XML_PATH",
    )
    execute_pre_post_scripts: str = Field(default="1", description="EXECUTE_PRE_AND_POST_SCRIPTS")
    fsdf_upload_model: str = Field(default="1", description="FSDF_UPLOAD_MODEL")
    data_cm_tbsp: str = Field(default="DATA_CM_TBSP", description="DATA_CM_TBSP")
    rr_upload_model: str = Field(default="1", description="CRR patches: RR_UPLOAD_MODEL")
    rrs_data_tbsp: str = Field(default="RRS_TABLE_SPACE", description="CRR patches: DATA_TABLE_SPACE")
    rrs_index_tbsp: str = Field(default="RRS_INDEX_TABLE_SPACE", description="CRR patches: INDEX_TABLE_SPACE")
    idx_cm_tbsp: str = Field(default="IDX_CM_TBSP", description="IDX_CM_TBSP")
    big_data_enable: str = Field(default="FALSE", description="BIG_DATA_ENABLE")
    scoring_url: Optional[str] = Field(
        default=None, description="SCORING_URL (host:port); used only when the patch's PatchConfig.xml has it"
    )
    comm_log_path: Optional[str] = Field(
        default=None, description="BD 8.1.2.12: COMM_LOG_PATH (folder for the KYC Onboarding Services logs)"
    )
    webserver_type: str = Field(
        default="WEBLOGIC", description="8.1.2.12: WEBSERVER_TYPE written to the patch's params.conf (WEBLOGIC | TOMCAT | WEBSPHERE)"
    )
    webserver_version: str = Field(
        default="14.1.2", description="8.1.2.12: WEBSERVER_VERSION written to the patch's params.conf (e.g. 14.1.2)"
    )
    installer_java_home: str = Field(
        default="/u01/oracle/Middleware/jdk-17.0.17",
        description="8.1.2.12 installers (AAI, BD, ECM, SANC): run the installer with this Java. WebLogic 14.1.2 "
                    "needs Java 17 but the oracle profile points at Java 11. Empty = keep the profile's Java.",
    )
    patch_config_template_only: bool = Field(
        default=False,
        description="Write only the variables in the patch's own PatchConfig.xml (fill its ## placeholders); add no extra form values",
    )
    restore_tf_bus_dmn_nm: bool = Field(
        default=False,
        description="SANC patch post-install (readme): after install.sh, add KDD_BUS_DMN.TF_BUS_DMN_NM back "
                    "and copy its values from KDD_BUS_DMN_TEMP (needs the DB fields)",
    )

    # CRR environments: patches must follow services/patch_order.py
    crr_base_installed: bool = Field(default=False, description="CRR base is installed: enforce the CRR patch order")
    skip_patch_order_check: bool = Field(
        default=False, description="Continue although earlier CRR patches are not recorded on the server"
    )
    patch_version: Literal["8.1.2.9", "8.1.2.12"] = Field(
        default="8.1.2.9", description="Release whose CRR patch order applies (services/patch_order.py)"
    )

    # Application paths
    fic_home: str = Field(default="/u01/OFSAA/FICHOME", description="FIC_HOME")
    fic_server_bin: str = Field(
        default="/u01/OFSAA/FICHOME/ficapp/common/FICServer/bin",
        description="FICServer bin directory (stopofsaai.sh lives here)",
    )
    ficweb_dir: str = Field(default="/u01/OFSAA/FICHOME/ficweb", description="FICWEB build directory")
    ant_script: str = Field(default="./ant.sh", description="EAR build script inside ficweb")

    # WebLogic
    weblogic_domain_home: str = Field(..., description="WebLogic domain home")
    weblogic_admin_url: str = Field(..., description="AdminServer URL incl. port, e.g. t3://host:<admin_port>")
    weblogic_username: str = Field(..., description="WebLogic admin username")
    weblogic_password: str = Field(..., description="WebLogic admin password")
    admin_server_name: str = Field(default="AdminServer", description="AdminServer name")
    target_server: str = Field(..., min_length=1, description="Managed server that hosts the application")
    app_name: str = Field(default="FICHOME", description="Deployment/app name")
    wlst_path: Optional[str] = Field(default=None, description="Optional explicit wlst.sh path")
    start_services_after_deploy: bool = Field(default=True, description="Run startofsaa.sh/checkofsaa.sh after deploy")

    # Patch type: "bd_patch" = install.sh + PatchConfig.xml, "aai_ml_patch" = OFSAAIUpdate.sh
    patch_type: Literal["bd_patch", "aai_ml_patch"] = Field(default="bd_patch", description="Patch workflow to run")
    patch_installer_script: str = Field(
        default="OFSAAIUpdate.sh", description="AAI ML patch installer script name (found inside the patch zip)"
    )
    # AAI ML patch: jars the patch removes but FICHOME still needs (log4j 1.x for RealTimeFraud.jar).
    # Taken from the Git repo and put back into ficweb/webroot/WEB-INF/lib and the exploded WAR.
    compat_jars: List[str] = Field(
        default_factory=lambda: ["log4j-1.2.17.redhat-3.jar"],
        description="Jar file names (kept in the Git repo) to restore after the AAI ML patch",
    )
    # AAI ML patch: OFSAA homes. Empty = read $FIC_APP_HOME / $FIC_DB_HOME from the oracle .profile.
    fic_app_home: Optional[str] = Field(default=None, description="FIC_APP_HOME override")
    fic_db_home: Optional[str] = Field(default=None, description="FIC_DB_HOME override")
    # Process markers used to confirm services stopped/started (defaults match checkofsaa.sh).
    ficserver_process_pattern: str = Field(default="ficserver.home", description="FICServer process marker")
    icc_process_pattern: str = Field(default="iccserver.ICCServer", description="ICC server process marker")
    agent_process_pattern: Optional[str] = Field(
        default=None, description="Agent process marker; empty = agent status is reported but not enforced"
    )
    service_stop_wait_seconds: int = Field(
        default=30, ge=5, description="Wait for services to stop after their stop scripts (then force stop)"
    )
    service_start_wait_seconds: int = Field(default=180, ge=10, description="Wait for services to be running after startofsaa.sh")
    # Agent (ROUTER / AM / MESSAGE) check after startofsaa.sh, with restart if one is down.
    agent_settle_seconds: int = Field(default=120, ge=10, description="Wait for ROUTER/AM/MESSAGE to come up after a start")
    agent_port_release_seconds: int = Field(
        default=60, ge=5, description="Wait after agentshutdown.sh before restarting (old ports must be released)"
    )
    agent_start_attempts: int = Field(default=2, ge=0, le=5, description="Agent restart attempts if a process is down")
    force_stop_services: bool = Field(
        default=True,
        description="If a service is still running after its stop script, kill its processes (TERM, then KILL)",
    )

    # Timeouts (seconds)
    admin_start_timeout_seconds: int = Field(default=300, ge=30, description="Wait for AdminServer to come up")
    app_health_timeout_seconds: int = Field(default=600, ge=30, description="Wait for the application URL to answer")

    # Pre-patch backup + automatic restore (optional, additive)
    backup_before_patch: bool = Field(default=False, description="Back up application + DB schemas before patching")
    restore_on_failure: bool = Field(default=True, description="Restore the pre-patch backup if patching fails")
    backup_tag: str = Field(default="UPGRADE", description="Tag used in backup file names")
    app_backup_source: Optional[str] = Field(
        default=None, description="Directory to archive (default: parent directory of fic_home)"
    )
    app_backup_dir: Optional[str] = Field(
        default=None, description="Where the application archive is written (default: parent of app_backup_source)"
    )
    db_sys_password: Optional[str] = Field(default=None, description="Oracle SYS password (backup/restore)")
    db_jdbc_service: Optional[str] = Field(default=None, description="PDB / service name (backup/restore)")
    db_oracle_sid: Optional[str] = Field(default=None, description="CDB SID on the DB host (backup/restore)")
    schema_atomic_schema_name: Optional[str] = Field(default=None, description="ATOMIC schema name")
    schema_config_schema_name: Optional[str] = Field(default=None, description="CONFIG schema name")
    schema_password: Optional[str] = Field(default=None, description="Schema password re-applied after restore")
    db_ssh_host: Optional[str] = Field(default=None, description="DB server SSH host")
    db_ssh_username: Optional[str] = Field(default=None, description="DB server SSH username")
    db_ssh_password: Optional[str] = Field(default=None, description="DB server SSH password")

    @field_validator("installer_java_home")
    @classmethod
    def _check_installer_java_home(cls, v: str) -> str:
        v = (v or "").strip()
        if v and (not re.fullmatch(r"/[A-Za-z0-9_./-]+", v) or ".." in v):
            raise ValueError("installer_java_home must be an absolute path such as /u01/oracle/Middleware/jdk-17.0.17")
        return v

    @model_validator(mode="after")
    def _validate_backup_fields(self) -> "UpgradeRequest":
        if not (self.patch_zip_name or "").strip():
            raise ValueError("patch_zip_name is required")
        if self.patch_type == "aai_ml_patch":
            if not (self.patch_installer_script or "").strip():
                raise ValueError("patch_installer_script is required for an AAI ML patch")
            # The AAI patch grants SELECT on V_$PARAMETER as SYS before it starts.
            aai_required = {
                "db_sys_password": self.db_sys_password,
                "db_jdbc_service": self.db_jdbc_service,
                "db_oracle_sid": self.db_oracle_sid,
                "schema_config_schema_name": self.schema_config_schema_name,
                "db_ssh_host": self.db_ssh_host,
                "db_ssh_username": self.db_ssh_username,
                "db_ssh_password": self.db_ssh_password,
            }
            missing = [name for name, value in aai_required.items() if not (value or "").strip()]
            if missing:
                raise ValueError("An AAI ML patch needs these database fields: " + ", ".join(missing))
        if self.backup_before_patch:
            required = {
                "db_sys_password": self.db_sys_password,
                "db_jdbc_service": self.db_jdbc_service,
                "db_oracle_sid": self.db_oracle_sid,
                "schema_atomic_schema_name": self.schema_atomic_schema_name,
                "schema_config_schema_name": self.schema_config_schema_name,
                "db_ssh_host": self.db_ssh_host,
                "db_ssh_username": self.db_ssh_username,
                "db_ssh_password": self.db_ssh_password,
            }
            missing = [name for name, value in required.items() if not (value or "").strip()]
            if missing:
                raise ValueError(
                    "backup_before_patch is enabled but these fields are missing: " + ", ".join(missing)
                )
        return self


class PatchListRequest(BaseModel):
    """SSH login of the app server whose repo clone holds the PATCH/ folder."""
    host: str = Field(..., min_length=1)
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class InstallationResponse(BaseModel):
    """Schema for installation response"""
    task_id: str
    status: str
    message: str

class InstallationStatus(BaseModel):
    """Schema for installation status"""
    task_id: str
    status: str
    current_step: Optional[str] = None
    current_module: Optional[str] = None
    progress: int = 0
    logs: List[str] = []
    error: Optional[str] = None

class ServiceResult(BaseModel):
    """Schema for service operation results"""
    success: bool
    message: str
    logs: List[str] = []
    error: Optional[str] = None

class InteractivePrompt(BaseModel):
    """Schema for interactive command prompts"""
    task_id: str
    prompt_text: str
    timestamp: str

class InteractiveResponse(BaseModel):
    """Schema for interactive command responses"""
    task_id: str
    response_text: str
    check_only: bool = True  # Default to check existing instead of install
    skip_backups: bool = True  # Skip creating backup files
    
class OracleClientResult(BaseModel):
    """Schema for Oracle client operation results"""
    success: bool
    message: str
    logs: List[str] = []
    oracle_home: Optional[str] = None
    tns_admin: Optional[str] = None
    oracle_sid: Optional[str] = None
    validation_passed: bool = False
    error: Optional[str] = None
