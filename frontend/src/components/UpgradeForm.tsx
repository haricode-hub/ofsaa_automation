'use client'
import { SectionChevron } from '@/components/ui/section-chevron'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { motion } from 'framer-motion'
import { getApiUrl } from '@/lib/api'
import {
  ArrowUpTrayIcon,
  ServerIcon,
  Cog6ToothIcon,
  RocketLaunchIcon,
  ExclamationCircleIcon,
  ArrowPathIcon,
} from '@heroicons/react/24/outline'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Select } from '@/components/ui/select'
import { Label } from '@/components/ui/label'
import { FormWorkspace } from '@/components/layout/form-workspace'
import { FormReview } from '@/components/form-review'
import type { NavSection } from '@/components/layout/section-nav'

export type PatchType = 'bd_patch' | 'aai_ml_patch'

export interface UpgradeFormData {
  enabled: boolean
  host: string
  username: string
  password: string

  crr_base_installed: boolean
  skip_patch_order_check: boolean
  patch_version: '8.1.2.9' | '8.1.2.12'

  patch_type: PatchType
  patch_installer_script: string
  fic_app_home: string
  fic_db_home: string
  agent_process_pattern: string

  patch_id: string
  patch_zip_name: string
  kit_root: string
  schema_output_path: string
  execute_pre_post_scripts: string
  fsdf_upload_model: string
  data_cm_tbsp: string
  idx_cm_tbsp: string
  big_data_enable: string
  scoring_url: string
  comm_log_path: string
  webserver_type: string
  webserver_version: string
  installer_java_home: string
  patch_config_template_only: boolean
  restore_tf_bus_dmn_nm: boolean

  fic_home: string
  fic_server_bin: string
  ficweb_dir: string
  ant_script: string

  weblogic_domain_home: string
  weblogic_admin_url: string
  weblogic_username: string
  weblogic_password: string
  admin_server_name: string
  target_server: string
  app_name: string
  start_services_after_deploy: boolean

  backup_before_patch: boolean
  restore_on_failure: boolean
  db_ssh_host: string
  db_ssh_username: string
  db_ssh_password: string
  db_sys_password: string
  db_jdbc_service: string
  db_oracle_sid: string
  schema_atomic_schema_name: string
  schema_config_schema_name: string
  schema_password: string
}

// t3/t3s/http/https URL with an explicit host and port
const ADMIN_URL_PATTERN = /^(t3s?|https?):\/\/[^:/\s]+:\d+\/?$/i

const UPGRADE_FORM_STORAGE_KEY = 'ofsaa_upgrade_form_v1'

const DEFAULT_DATA: UpgradeFormData = {
  enabled: false,
  host: '',
  username: 'root',
  password: '',

  crr_base_installed: false,
  skip_patch_order_check: false,
  patch_version: '8.1.2.9',

  patch_type: 'bd_patch',
  patch_installer_script: 'OFSAAIUpdate.sh',
  fic_app_home: '',
  fic_db_home: '',
  agent_process_pattern: '',

  patch_id: '37538920',
  patch_zip_name: 'p37538920_81200_Generic.zip',
  kit_root: '/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK',
  schema_output_path:
    '/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK/schema_creator/OFS_BD_SCHEMA_OUTPUT.xml',
  execute_pre_post_scripts: '1',
  fsdf_upload_model: '1',
  data_cm_tbsp: 'DATA_CM_TBSP',
  idx_cm_tbsp: 'IDX_CM_TBSP',
  big_data_enable: 'FALSE',
  scoring_url: '',
  comm_log_path: '',
  webserver_type: 'WEBLOGIC',
  webserver_version: '14.1.2',
  installer_java_home: '/u01/oracle/Middleware/jdk-17.0.17',
  patch_config_template_only: false,
  restore_tf_bus_dmn_nm: false,

  fic_home: '/u01/OFSAA/FICHOME',
  fic_server_bin: '/u01/OFSAA/FICHOME/ficapp/common/FICServer/bin',
  ficweb_dir: '/u01/OFSAA/FICHOME/ficweb',
  ant_script: './ant.sh',

  weblogic_domain_home: '',
  weblogic_admin_url: '',
  weblogic_username: 'weblogic',
  weblogic_password: '',
  admin_server_name: 'AdminServer',
  target_server: '',
  app_name: 'FICHOME',
  start_services_after_deploy: true,

  backup_before_patch: true,
  restore_on_failure: true,
  db_ssh_host: '',
  db_ssh_username: '',
  db_ssh_password: '',
  db_sys_password: '',
  db_jdbc_service: '',
  db_oracle_sid: '',
  schema_atomic_schema_name: '',
  schema_config_schema_name: '',
  schema_password: '',
}

const PATCH_TYPE_INFO: Record<PatchType, { label: string; hint: string }> = {
  bd_patch: {
    label: 'BD / ECM Patch (install.sh)',
    hint: 'Application patch: install.sh with PatchConfig.xml (FICServer stays running).',
  },
  aai_ml_patch: {
    label: 'AAI ML Patch',
    hint: 'Infrastructure patch: stops FICServer, ICC and agent, runs the installer script (e.g. OFSAAIUpdate.sh), clears the managed server cache.',
  },
}

interface RepoPatch {
  zip_name: string
  patch_id: string
  size_bytes: number | null
  patch_type: PatchType | null
}

interface PatchPreset {
  key: string
  title: string
  version: string
  patch_type: PatchType
  patch_id: string
  patch_zip_name: string
  patch_installer_script?: string
  kit_root: string
  schema_output_path: string
  patch_type_label?: string  // Custom label override (e.g. 'SANC Patch (install.sh)' instead of 'BD / ECM Patch')
  patch_config_template_only?: boolean
  // SANC readme post-install SQL: add KDD_BUS_DMN.TF_BUS_DMN_NM back + copy from KDD_BUS_DMN_TEMP
  restore_tf_bus_dmn_nm?: boolean
}

const BD_KIT_ROOT = '/u01/Installation_Kit/BD_PACK_INSTALLATION_KIT/OFS_BD_PACK'
const BD_SCHEMA_OUTPUT = `${BD_KIT_ROOT}/schema_creator/OFS_BD_SCHEMA_OUTPUT.xml`
const ECM_KIT_ROOT = '/u01/Installation_Kit/ECM_PACK_INSTALLATION_KIT/OFS_ECM_PACK'
const ECM_SCHEMA_OUTPUT = `${ECM_KIT_ROOT}/schema_creator/OFS_ECM_SCHEMA_OUTPUT.xml`
const SANC_KIT_ROOT = '/u01/Installation_Kit/SANC_PACK_INSTALLATION_KIT/OFS_SANC_PACK'
const SANC_SCHEMA_OUTPUT = `${SANC_KIT_ROOT}/schema_creator/OFS_SANC_SCHEMA_OUTPUT.xml`

// The patches in order. Picking one fills the fields below (incl. kit root); they stay editable.
const PATCH_PRESETS: PatchPreset[] = [
  {
    key: 'patch1',
    title: 'Patch 1',
    version: 'BD 8.1.2.0.23',
    patch_type: 'bd_patch',
    patch_id: '37538920',
    patch_zip_name: 'p37538920_81200_Generic.zip',
    kit_root: BD_KIT_ROOT,
    schema_output_path: BD_SCHEMA_OUTPUT,
    patch_type_label: 'BD Patch (install.sh)',
  },
  {
    key: 'patch2',
    title: 'Patch 2',
    version: 'AAI 8.1.2.5.0',
    patch_type: 'aai_ml_patch',
    patch_id: '36420089',
    patch_zip_name: 'p36420089_81200_Linux-x86-64.zip',
    patch_installer_script: 'OFSAAIUpdate.sh',
    kit_root: BD_KIT_ROOT,
    schema_output_path: BD_SCHEMA_OUTPUT,
  },
  {
    key: 'patch3',
    title: 'Patch 3',
    version: 'BD 8.1.2.9.0',
    patch_type: 'bd_patch',
    patch_id: '37025880',
    patch_zip_name: 'p37025880_81200_Linux-x86-64.zip',
    kit_root: BD_KIT_ROOT,
    schema_output_path: BD_SCHEMA_OUTPUT,
    patch_type_label: 'BD Patch (install.sh)',
  },
  {
    key: 'patch4',
    title: 'Patch 4',
    version: 'ECM 8.1.2.9.0',
    patch_type: 'bd_patch',
    patch_id: '37013828',
    patch_zip_name: 'p37013828_81200_Generic.zip',
    kit_root: ECM_KIT_ROOT,
    schema_output_path: ECM_SCHEMA_OUTPUT,
    patch_type_label: 'ECM Patch (install.sh)',
    // Write exactly the patch's own PatchConfig.xml variables (fill its ## placeholders only).
    patch_config_template_only: true,
  },
  {
    key: 'patch5',
    title: 'Patch 5',
    version: 'SANC 8.1.2.9.0',
    patch_type: 'bd_patch',
    patch_id: '37586943',
    patch_zip_name: 'p37586943_81200_Generic.zip',
    kit_root: SANC_KIT_ROOT,
    schema_output_path: SANC_SCHEMA_OUTPUT,
    patch_type_label: 'SANC Patch (install.sh)',
    patch_config_template_only: true,
    restore_tf_bus_dmn_nm: true,
  },
]

const CRR_KIT_ROOT = '/u01/Installation_Kit/CRR_PACK_INSTALLATION_KIT/OFS_CRR_PACK'
const CRR_SCHEMA_OUTPUT = `${CRR_KIT_ROOT}/schema_creator/OFS_CRR_SCHEMA_OUTPUT.xml`

const bdPreset = (patch_id: string, version: string) => ({
  key: patch_id,
  version,
  patch_type: 'bd_patch' as const,
  patch_id,
  patch_zip_name: `p${patch_id}_81200_Generic.zip`,
  kit_root: BD_KIT_ROOT,
  schema_output_path: BD_SCHEMA_OUTPUT,
  patch_type_label: 'BD Patch (install.sh)',
  // Write only the variables in the patch's own PatchConfig.xml.
  patch_config_template_only: true,
})

const crrPreset = (patch_id: string, version: string) => ({
  ...bdPreset(patch_id, version),
  kit_root: CRR_KIT_ROOT,
  schema_output_path: CRR_SCHEMA_OUTPUT,
  patch_type_label: 'CRR Patch (install.sh)',
})

const existingPreset = (patchId: string) => PATCH_PRESETS.find((p) => p.patch_id === patchId) as PatchPreset

// Order when the CRR base is installed (no 37538920). Keep in step with backend/services/patch_order.py.
const CRR_PATCH_PRESETS: PatchPreset[] = [
  bdPreset('38708811', 'BD Prescript'),
  bdPreset('37515870', 'BD 8.1.2.0.22 CRR'),
  existingPreset('36420089'),
  existingPreset('37025880'),
  existingPreset('37013828'),
  existingPreset('37586943'),
  crrPreset('37529329', 'CRR 8.1.2.0.2'),
  crrPreset('37529337', 'CRR 8.1.2.0.3'),
  crrPreset('37344204', 'CRR 8.1.2.9.0'),
].map((preset, index) => ({ ...preset, title: `Patch ${index + 1}` }))

// 8.1.2.12 order (BFA installation document). Keep in step with CRR_PATCH_ORDER_81212 in backend/services/patch_order.py.
const CRR_PATCH_PRESETS_81212: PatchPreset[] = [
  bdPreset('38708811', 'BD Prescript'),
  bdPreset('37515870', 'BD 8.1.2.0.22 CRR'),
  crrPreset('37529329', 'CRR 8.1.2.0.2'),
  crrPreset('37529337', 'CRR 8.1.2.0.3'),
  {
    key: 'p38681161',
    title: '',
    version: 'AAI 8.1.2.6.0',
    patch_type: 'aai_ml_patch' as const,
    patch_id: '38681161',
    patch_zip_name: 'p38681161_81200_Linux-x86-64.zip',
    patch_installer_script: 'OFSAAIUpdate.sh',
    kit_root: BD_KIT_ROOT,
    schema_output_path: BD_SCHEMA_OUTPUT,
  },
  {
    ...bdPreset('39073828', 'BD 8.1.2.12.0'),
    patch_zip_name: 'p39073828_81200_Linux-x86-64.zip',
  },
  {
    ...bdPreset('39025972', 'ECM 8.1.2.12.0'),
    kit_root: ECM_KIT_ROOT,
    schema_output_path: ECM_SCHEMA_OUTPUT,
    patch_type_label: 'ECM Patch (install.sh)',
  },
  {
    ...bdPreset('39107415', 'SANC 8.1.2.12.0'),
    kit_root: SANC_KIT_ROOT,
    schema_output_path: SANC_SCHEMA_OUTPUT,
    patch_type_label: 'SANC Patch (install.sh)',
    restore_tf_bus_dmn_nm: true,
  },
  crrPreset('39694032', 'CRR 8.1.2.12.0'),
].map((preset, index) => ({ ...preset, title: `Patch ${index + 1}` }))

const BACKUP_REQUIRED_FIELDS: Array<[keyof UpgradeFormData, string]> = [
  ['db_ssh_host', 'DB SSH host'],
  ['db_ssh_username', 'DB SSH username'],
  ['db_ssh_password', 'DB SSH password'],
  ['db_sys_password', 'SYS password'],
  ['db_jdbc_service', 'PDB / service name'],
  ['db_oracle_sid', 'Oracle SID'],
  ['schema_atomic_schema_name', 'ATOMIC schema'],
  ['schema_config_schema_name', 'CONFIG schema'],
]

// AAI patch: SYS grants SELECT on V_$PARAMETER to the CONFIG schema before patching.
const AAI_DB_REQUIRED_FIELDS = BACKUP_REQUIRED_FIELDS.filter(([key]) => key !== 'schema_atomic_schema_name')

export function UpgradeForm() {
  const router = useRouter()

  const [formData, setFormData] = useState<UpgradeFormData>(() => {
    if (typeof window !== 'undefined') {
      try {
        const saved = localStorage.getItem(UPGRADE_FORM_STORAGE_KEY)
        if (saved) return { ...DEFAULT_DATA, ...JSON.parse(saved) }
      } catch {
        /* ignore */
      }
    }
    return DEFAULT_DATA
  })

  const [isLoading, setIsLoading] = useState(false)
  const [status, setStatus] = useState<'idle' | 'success' | 'error'>('idle')
  const [errorMsg, setErrorMsg] = useState('')

  const updateForm = (next: UpgradeFormData) => {
    setFormData(next)
    try {
      localStorage.setItem(UPGRADE_FORM_STORAGE_KEY, JSON.stringify(next))
    } catch {
      /* ignore */
    }
  }

  const setField = <K extends keyof UpgradeFormData>(field: K, value: UpgradeFormData[K]) => {
    updateForm({ ...formData, [field]: value })
  }

  const isAai = formData.patch_type === 'aai_ml_patch'

  const crrPresets = formData.patch_version === '8.1.2.12' ? CRR_PATCH_PRESETS_81212 : CRR_PATCH_PRESETS
  const presets = formData.crr_base_installed ? crrPresets : PATCH_PRESETS

  // The zip name GitLab actually has for this patch wins over the preset's.
  const repoZipName = (patchId: string) => repoPatches.find((p) => p.patch_id === patchId)?.zip_name

  const applyPreset = (preset: PatchPreset, base: UpgradeFormData = formData) => {
    updateForm({
      ...base,
      patch_type: preset.patch_type,
      patch_id: preset.patch_id,
      patch_zip_name: repoZipName(preset.patch_id) ?? preset.patch_zip_name,
      patch_installer_script: preset.patch_installer_script ?? formData.patch_installer_script,
      kit_root: preset.kit_root,
      schema_output_path: preset.schema_output_path,
      patch_config_template_only: preset.patch_config_template_only ?? false,
      restore_tf_bus_dmn_nm: preset.restore_tf_bus_dmn_nm ?? false,
    })
  }
  const [repoPatches, setRepoPatches] = useState<RepoPatch[]>([])
  const selectablePatches = formData.crr_base_installed
    ? repoPatches.filter((p) => p.patch_id !== '37538920')
    : repoPatches

  const setCrrBase = (installed: boolean) => {
    const first = (installed ? crrPresets : PATCH_PRESETS)[0]
    applyPreset(first, { ...formData, crr_base_installed: installed, skip_patch_order_check: false })
  }

  const setPatchVersion = (version: '8.1.2.9' | '8.1.2.12') => {
    const first = (version === '8.1.2.12' ? CRR_PATCH_PRESETS_81212 : CRR_PATCH_PRESETS)[0]
    applyPreset(first, {
      ...formData,
      patch_version: version,
      skip_patch_order_check: false,
      ...(version === '8.1.2.12' ? { backup_before_patch: true, restore_on_failure: true } : {}),
    })
  }

  // Load the GitLab PATCH/ list automatically once the connection is filled in.
  // Silent: if it cannot load, the Patch ID / ZIP fields stay plain text inputs.
  useEffect(() => {
    if (!formData.enabled || !formData.host || !formData.username || !formData.password) return
    let cancelled = false
    const timer = setTimeout(async () => {
      try {
        const response = await fetch(`${getApiUrl()}/api/installation/patches`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ host: formData.host, username: formData.username, password: formData.password }),
        })
        if (!response.ok) return
        const body = await response.json().catch(() => ({}))
        if (!cancelled && Array.isArray(body.patches)) setRepoPatches(body.patches)
      } catch {
        /* keep text inputs */
      }
    }, 800)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [formData.enabled, formData.host, formData.username, formData.password])

  const selectRepoPatch = (patch: RepoPatch | undefined) => {
    if (!patch) return
    // A known patch: apply its card (kit root, schema path, PatchConfig mode) too.
    const preset = presets.find((p) => p.patch_id === patch.patch_id)
    if (preset) {
      applyPreset(preset)
      return
    }
    updateForm({
      ...formData,
      patch_zip_name: patch.zip_name,
      patch_id: patch.patch_id,
      patch_type: patch.patch_type ?? formData.patch_type,
    })
  }
  const typeLabel = (t: PatchType | null) => (t ? PATCH_TYPE_INFO[t].label : 'type unknown')

  const getPatchLabel = (patchId: string) => {
    const preset = presets.find((p) => p.patch_id === patchId)
    return preset?.patch_type_label || null
  }

  const selectedPreset = presets.find(
    (preset) =>
      preset.patch_id === formData.patch_id.trim() &&
      [preset.patch_zip_name, repoZipName(preset.patch_id)].includes(formData.patch_zip_name.trim())
  )

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrorMsg('')

    if (!formData.enabled) {
      setStatus('error')
      setErrorMsg('Enable the upgrade option before starting.')
      return
    }
    if (!formData.host || !formData.username || !formData.password) {
      setStatus('error')
      setErrorMsg('SSH connection fields are required.')
      return
    }
    if (!formData.weblogic_domain_home || !formData.weblogic_admin_url) {
      setStatus('error')
      setErrorMsg('WebLogic domain home and admin URL are required.')
      return
    }
    if (!ADMIN_URL_PATTERN.test(formData.weblogic_admin_url.trim())) {
      setStatus('error')
      setErrorMsg('Admin URL must be t3://<host>:<AdminServer port> — use the AdminServer port, not the managed server port.')
      return
    }
    if (
      formData.weblogic_domain_home.trim().toLowerCase().endsWith('.ear') ||
      formData.weblogic_domain_home.includes('/applications/')
    ) {
      setStatus('error')
      setErrorMsg(
        'Domain Home must be the domain root (e.g. .../domains/Flex_Domain), not the FICHOME.ear path.'
      )
      return
    }
    if (!formData.weblogic_username || !formData.weblogic_password) {
      setStatus('error')
      setErrorMsg('WebLogic admin credentials are required.')
      return
    }
    if (!formData.target_server.trim()) {
      setStatus('error')
      setErrorMsg('Target Server is required (e.g. OFSAA_MS1).')
      return
    }
    if (!formData.patch_id.trim() || !formData.patch_zip_name.trim() || !formData.kit_root.trim()) {
      setStatus('error')
      setErrorMsg('Patch ID, Patch ZIP name and Kit Root are required.')
      return
    }
    if (isAai && !formData.patch_installer_script.trim()) {
      setStatus('error')
      setErrorMsg('Installer Script is required for an AAI ML patch (e.g. OFSAAIUpdate.sh).')
      return
    }
    if (formData.backup_before_patch || isAai || formData.restore_tf_bus_dmn_nm) {
      const required =
        formData.backup_before_patch || formData.restore_tf_bus_dmn_nm ? BACKUP_REQUIRED_FIELDS : AAI_DB_REQUIRED_FIELDS
      const missing = required.filter(([key]) => !String(formData[key] ?? '').trim()).map(([, label]) => label)
      if (missing.length) {
        setStatus('error')
        setErrorMsg(
          `${
            formData.backup_before_patch
              ? 'Backup is enabled'
              : formData.restore_tf_bus_dmn_nm
                ? 'The SANC patch needs database access (TF_BUS_DMN_NM step)'
                : 'The AAI patch needs database access'
          } — fill in: ${missing.join(', ')}`
        )
        return
      }
    }

    setIsLoading(true)
    try {
      const payload = {
        ...formData,
        weblogic_admin_url: formData.weblogic_admin_url.trim(),
        target_server: formData.target_server.trim(),
        patch_id: formData.patch_id.trim(),
        patch_zip_name: formData.patch_zip_name.trim(),
        patch_installer_script: formData.patch_installer_script.trim(),
        schema_password: formData.schema_password || null,
        scoring_url: formData.scoring_url.trim() || null,
        comm_log_path: formData.comm_log_path.trim() || null,
        webserver_type: formData.webserver_type.trim().toUpperCase() || 'WEBLOGIC',
        webserver_version: formData.webserver_version.trim() || '14.1.2',
        installer_java_home: formData.installer_java_home.trim(),
        fic_app_home: formData.fic_app_home.trim() || null,
        fic_db_home: formData.fic_db_home.trim() || null,
        agent_process_pattern: formData.agent_process_pattern.trim() || null,
      }
      const response = await fetch(`${getApiUrl()}/api/installation/upgrade`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })

      if (!response.ok) {
        const err = await response.json().catch(() => ({}))
        // FastAPI validation errors come back as a list of { msg, loc }
        const detail = Array.isArray(err.detail)
          ? err.detail.map((d: { msg?: string }) => d.msg).filter(Boolean).join('; ')
          : err.detail
        throw new Error(detail || `HTTP ${response.status}`)
      }

      const result = await response.json()
      router.push(`/logs/${result.task_id}`)
    } catch (error) {
      console.error('Upgrade failed to start:', error)
      setStatus('error')
      setErrorMsg(error instanceof Error ? error.message : 'Unknown error')
      setIsLoading(false)
      setTimeout(() => setStatus('idle'), 5000)
    }
  }

  const labelClass = 'mb-1.5 block text-xs font-semibold uppercase tracking-wider text-muted-foreground'
  // 8.1.2.12: these installers read the web server from the patch's params.conf and stop if it is blank.
  const needsWebserver = formData.patch_version === '8.1.2.12' &&
    ['38681161', '39073828', '39025972', '39107415'].includes(formData.patch_id)
  const disabled = !formData.enabled

  const navSections: NavSection[] = [
    {
      id: 'section-upgrade-enable',
      label: 'Enable Upgrade',
      status: formData.enabled ? 'complete' : 'idle',
    },
    {
      id: 'section-upgrade-connection',
      label: 'Connection',
      status: formData.host && formData.username && formData.password ? 'complete' : 'idle',
    },
    {
      id: 'section-upgrade-patch',
      label: 'Patch',
      status:
        formData.patch_id && formData.patch_zip_name && formData.kit_root && (!isAai || formData.patch_installer_script)
          ? 'complete'
          : 'idle',
    },
    {
      id: 'section-upgrade-paths',
      label: 'Paths',
      status: formData.ficweb_dir && (isAai || formData.fic_server_bin) ? 'complete' : 'idle',
    },
    {
      id: 'section-upgrade-weblogic',
      label: 'WebLogic',
      status:
        formData.weblogic_domain_home && formData.weblogic_admin_url && formData.weblogic_username
          ? 'complete'
          : 'idle',
    },
    {
      id: 'section-upgrade-backup',
      label: 'Backup',
      status: !(formData.backup_before_patch || isAai || formData.restore_tf_bus_dmn_nm)
        ? 'idle'
        : (formData.backup_before_patch || formData.restore_tf_bus_dmn_nm
              ? BACKUP_REQUIRED_FIELDS
              : AAI_DB_REQUIRED_FIELDS
          ).every(([key]) =>
              String(formData[key] ?? '').trim()
            )
          ? 'complete'
          : 'idle',
    },
    { id: 'section-upgrade-review', label: 'Review & Upgrade', status: errorMsg ? 'error' : 'idle' },
  ]

  const reviewRows = [
    { label: 'Upgrade Enabled', value: formData.enabled ? 'Yes' : 'No' },
    { label: 'Target Host', value: formData.host, mono: true },
    { label: 'CRR Base Installed', value: formData.crr_base_installed ? 'Yes' : 'No' },
    { label: 'Patch', value: selectedPreset ? `${selectedPreset.title} — ${selectedPreset.version}` : 'Custom' },
    { label: 'Patch Type', value: selectedPreset?.patch_type_label || PATCH_TYPE_INFO[formData.patch_type].label },
    { label: 'Patch ID', value: formData.patch_id, mono: true },
    ...(isAai ? [{ label: 'Installer Script', value: formData.patch_installer_script, mono: true }] : []),
    { label: 'Patch ZIP', value: formData.patch_zip_name, mono: true },
    { label: 'Kit Root', value: formData.kit_root, mono: true },
    ...(formData.restore_tf_bus_dmn_nm
      ? [{ label: 'Post-install SQL', value: 'Add KDD_BUS_DMN.TF_BUS_DMN_NM + copy from KDD_BUS_DMN_TEMP' }]
      : []),
    { label: 'FICWEB Dir', value: formData.ficweb_dir, mono: true },
    { label: 'WebLogic Domain', value: formData.weblogic_domain_home, mono: true },
    { label: 'Admin URL', value: formData.weblogic_admin_url, mono: true },
    { label: 'Target Server', value: formData.target_server, mono: true },
    { label: 'App Name', value: formData.app_name, mono: true },
    { label: 'Pre-patch Backup', value: formData.backup_before_patch ? 'Yes' : 'No' },
    {
      label: 'Restore on Failure',
      value: formData.backup_before_patch && formData.restore_on_failure ? 'Yes' : 'No',
    },
  ]

  const issues = errorMsg ? [{ label: errorMsg, sectionId: 'section-upgrade-enable' }] : []
  const statusText = isLoading
    ? 'Starting upgrade…'
    : status === 'error'
      ? 'Upgrade could not start'
      : formData.enabled
        ? 'Ready to upgrade'
        : 'Upgrade disabled — enable to continue'
  const statusTone = status === 'error' || errorMsg ? 'error' : 'default'

  return (
    <FormWorkspace
      sections={navSections}
      statusText={statusText}
      statusTone={statusTone}
      action={
        <Button
          type="submit"
          form="upgrade-form"
          size="lg"
          disabled={isLoading || disabled}
          className="h-10 gap-2"
        >
          {isLoading ? (
            <>
              <ArrowPathIcon className="size-5 animate-spin" />
              <span>Starting...</span>
            </>
          ) : (
            <>
              <RocketLaunchIcon className="size-5" />
              <span>Start Upgrade</span>
            </>
          )}
        </Button>
      }
    >
      <form id="upgrade-form" onSubmit={handleSubmit} className="w-full space-y-6">
        {/* ── Enable Upgrade ── */}
        <motion.div
          id="section-upgrade-enable"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.3 }}
        >
          <div className="flex flex-col gap-4 md:flex-row md:items-center md:justify-between">
            <div>
              <div className="text-sm font-bold uppercase tracking-wider text-foreground">
                <ArrowUpTrayIcon className="mr-1 -mt-0.5 inline h-4 w-4" />
                Patch Upgrade
              </div>
              <div className="mt-1 text-xs text-muted-foreground">
                Enable this option to run a patch workflow (one patch per run). Installation and addon flows are
                unaffected.
              </div>
            </div>
            <button
              type="button"
              role="switch"
              aria-checked={formData.enabled}
              onClick={() => setField('enabled', !formData.enabled)}
              className={`relative inline-flex h-7 w-14 shrink-0 items-center rounded-full border transition-colors ${
                formData.enabled ? 'border-primary bg-primary' : 'border-border bg-muted'
              }`}
            >
              <span
                className={`inline-block h-5 w-5 transform rounded-full bg-background shadow transition-transform ${
                  formData.enabled ? 'translate-x-8' : 'translate-x-1'
                }`}
              />
            </button>
          </div>
          {!formData.enabled && (
            <p className="mt-3 text-xs text-muted-foreground">
              Upgrade is disabled. Turn it on to configure and submit.
            </p>
          )}
        </motion.div>

        {/* ── Connection ── */}
        <motion.div
          id="section-upgrade-connection"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.3, delay: 0.05 }}
        >
          <details open className="group">
            <summary className="flex cursor-pointer list-none select-none items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold uppercase tracking-wider text-foreground">
                  <ServerIcon className="mr-1 -mt-0.5 inline h-4 w-4" />
                  App Server Connection
                </div>
                <div className="mt-1 text-xs text-muted-foreground">SSH credentials for the target app server</div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 grid grid-cols-1 gap-4 md:grid-cols-3">
              <div>
                <Label className={labelClass}>Host / IP</Label>
                <Input
                  value={formData.host}
                  onChange={(e) => setField('host', e.target.value)}
                  placeholder="192.168.1.100"
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>Username</Label>
                <Input
                  value={formData.username}
                  onChange={(e) => setField('username', e.target.value)}
                  placeholder="root"
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>Password</Label>
                <Input
                  type="password"
                  value={formData.password}
                  onChange={(e) => setField('password', e.target.value)}
                  placeholder="••••••"
                  disabled={disabled}
                />
              </div>
            </div>
          </details>
        </motion.div>

        {/* ── Patch ── */}
        <motion.div
          id="section-upgrade-patch"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.3, delay: 0.1 }}
        >
          <details open className="group">
            <summary className="flex cursor-pointer list-none select-none items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold uppercase tracking-wider text-foreground">
                  <Cog6ToothIcon className="mr-1 -mt-0.5 inline h-4 w-4" />
                  Patch
                </div>
                <div className="mt-1 text-xs text-muted-foreground">
                  Patch type, patch zip (from the GitLab PATCH/ folder) and installer settings
                </div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 flex flex-col gap-2">
              <label className="flex cursor-pointer items-center gap-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                <input
                  type="checkbox"
                  checked={formData.crr_base_installed}
                  onChange={(e) => setCrrBase(e.target.checked)}
                  disabled={disabled}
                  className="h-4 w-4 rounded border-border"
                />
                CRR base installed (use the CRR patch order)
              </label>
              {formData.crr_base_installed && (
                <div className="flex items-center gap-4 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Release
                  {(['8.1.2.9', '8.1.2.12'] as const).map((version) => (
                    <label key={version} className="flex cursor-pointer items-center gap-2">
                      <input
                        type="radio"
                        name="patch_version"
                        checked={formData.patch_version === version}
                        onChange={() => setPatchVersion(version)}
                        disabled={disabled}
                        className="h-4 w-4 border-border"
                      />
                      {version}
                    </label>
                  ))}
                </div>
              )}
              {formData.crr_base_installed && (
                <label className="flex cursor-pointer items-center gap-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={formData.skip_patch_order_check}
                    onChange={(e) => setField('skip_patch_order_check', e.target.checked)}
                    disabled={disabled}
                    className="h-4 w-4 rounded border-border"
                  />
                  Skip patch order check (earlier patches were applied outside this tool)
                </label>
              )}
            </div>
            <div className="mt-5">
              <Label className={labelClass}>Patch</Label>
              <div className="grid grid-cols-1 gap-2 md:grid-cols-3 xl:grid-cols-5" role="radiogroup">
                {presets.map((preset) => {
                  const selected = selectedPreset?.key === preset.key
                  return (
                    <button
                      key={preset.key}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      disabled={disabled}
                      onClick={() => applyPreset(preset)}
                      className={`rounded-lg border p-3 text-left transition-colors disabled:opacity-50 ${
                        selected ? 'border-primary bg-primary/10' : 'border-border hover:bg-muted/50'
                      }`}
                    >
                      <div className="flex items-baseline justify-between gap-2">
                        <span className="text-sm font-semibold text-foreground">{preset.title}</span>
                        <span className="font-mono text-xs text-muted-foreground">{preset.patch_id}</span>
                      </div>
                      <div className="mt-1 text-xs font-medium text-foreground">{preset.version}</div>
                      <div className="mt-1 text-xs text-muted-foreground">{PATCH_TYPE_INFO[preset.patch_type].hint}</div>
                    </button>
                  )
                })}
              </div>
              <p className="mt-2 text-xs text-muted-foreground">
                Installer flow: <span className="font-medium text-foreground">{selectedPreset?.patch_type_label || PATCH_TYPE_INFO[formData.patch_type].label}</span>
                {!selectedPreset && ' (custom patch values below)'}
              </p>
            </div>
            <div className="mt-5 grid grid-cols-1 gap-4 md:grid-cols-2">
              <div>
                <Label className={labelClass}>Patch ID / Folder</Label>
                {selectablePatches.length > 0 ? (
                  <Select
                    value={repoPatches.some((p) => p.patch_id === formData.patch_id) ? formData.patch_id : ''}
                    onChange={(e) => selectRepoPatch(repoPatches.find((p) => p.patch_id === e.target.value))}
                    disabled={disabled}
                  >
                    <option value="" disabled>
                      {formData.patch_id ? `${formData.patch_id} (not in GitLab)` : 'Select a patch…'}
                    </option>
                    {selectablePatches.map((p) => (
                      <option key={p.zip_name} value={p.patch_id}>
                        {p.patch_id} — {getPatchLabel(p.patch_id) || typeLabel(p.patch_type)}
                      </option>
                    ))}
                  </Select>
                ) : (
                  <Input value={formData.patch_id} onChange={(e) => setField('patch_id', e.target.value)} disabled={disabled} />
                )}
              </div>
              <div>
                <Label className={labelClass}>Patch ZIP Name</Label>
                {selectablePatches.length > 0 ? (
                  <Select
                    value={repoPatches.some((p) => p.zip_name === formData.patch_zip_name) ? formData.patch_zip_name : ''}
                    onChange={(e) => selectRepoPatch(repoPatches.find((p) => p.zip_name === e.target.value))}
                    disabled={disabled}
                  >
                    <option value="" disabled>
                      {formData.patch_zip_name ? `${formData.patch_zip_name} (not in GitLab)` : 'Select a zip…'}
                    </option>
                    {selectablePatches.map((p) => (
                      <option key={p.zip_name} value={p.zip_name}>
                        {p.zip_name}
                        {p.size_bytes ? ` (${Math.round(p.size_bytes / 1048576)} MB)` : ''}
                      </option>
                    ))}
                  </Select>
                ) : (
                  <Input
                    value={formData.patch_zip_name}
                    onChange={(e) => setField('patch_zip_name', e.target.value)}
                    disabled={disabled}
                  />
                )}
              </div>
              <div className="md:col-span-2">
                <Label className={labelClass}>Kit Root</Label>
                <Input value={formData.kit_root} onChange={(e) => setField('kit_root', e.target.value)} disabled={disabled} />
                {isAai && (
                  <p className="mt-1 text-xs text-muted-foreground">The AAI patch zip is unzipped directly into this folder.</p>
                )}
              </div>
              {isAai && (
                <div className="md:col-span-2">
                  <Label className={labelClass}>Installer Script</Label>
                  <Input
                    value={formData.patch_installer_script}
                    onChange={(e) => setField('patch_installer_script', e.target.value)}
                    placeholder="OFSAAIUpdate.sh"
                    disabled={disabled}
                  />
                  <p className="mt-1 text-xs text-muted-foreground">
                    Script name inside the patch zip. Runs as oracle after loading .profile; questions it asks appear on
                    the log page.
                  </p>
                </div>
              )}
              {!isAai && (
              <>
              <div className="md:col-span-2">
                <Label className={labelClass}>Schema Output XML Path</Label>
                <Input
                  value={formData.schema_output_path}
                  onChange={(e) => setField('schema_output_path', e.target.value)}
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>EXECUTE_PRE_AND_POST_SCRIPTS</Label>
                <Input
                  value={formData.execute_pre_post_scripts}
                  onChange={(e) => setField('execute_pre_post_scripts', e.target.value)}
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>FSDF_UPLOAD_MODEL</Label>
                <Input
                  value={formData.fsdf_upload_model}
                  onChange={(e) => setField('fsdf_upload_model', e.target.value)}
                  disabled={disabled}
                />
              </div>
              {/* DATA_CM_TBSP and IDX_CM_TBSP are only in BD patch template, not in ECM/SANC template-only patches */}
              {!formData.patch_config_template_only && (
              <>
              <div>
                <Label className={labelClass}>DATA_CM_TBSP</Label>
                <Input value={formData.data_cm_tbsp} onChange={(e) => setField('data_cm_tbsp', e.target.value)} disabled={disabled} />
              </div>
              <div>
                <Label className={labelClass}>IDX_CM_TBSP</Label>
                <Input value={formData.idx_cm_tbsp} onChange={(e) => setField('idx_cm_tbsp', e.target.value)} disabled={disabled} />
              </div>
              </>
              )}
              <div>
                <Label className={labelClass}>BIG_DATA_ENABLE</Label>
                <Input
                  value={formData.big_data_enable}
                  onChange={(e) => setField('big_data_enable', e.target.value)}
                  disabled={disabled}
                />
              </div>
              {/* Hidden for template-only patches (ECM 37013828): their PatchConfig.xml has no SCORING_URL.
                  BD 8.1.2.12 (39073828) asks for SCORING_PROTOCOL_SERVER_PORT (same host:port) and COMM_LOG_PATH. */}
              {formData.patch_id === '39073828' && (
                <div>
                  <Label className={labelClass}>SCORING_PROTOCOL_SERVER_PORT</Label>
                  <Input
                    value={formData.scoring_url}
                    onChange={(e) => setField('scoring_url', e.target.value)}
                    placeholder="hostIP:port"
                    disabled={disabled}
                  />
                  <Label className={`${labelClass} mt-3`}>COMM_LOG_PATH</Label>
                  <Input
                    value={formData.comm_log_path}
                    onChange={(e) => setField('comm_log_path', e.target.value)}
                    placeholder="/u01/OFSAA/logs/kyc"
                    disabled={disabled}
                  />
                  <p className="mt-1 text-xs text-muted-foreground">
                    BD 8.1.2.12: folder for the KYC Onboarding Services logs.
                  </p>
                </div>
              )}
              {!formData.patch_config_template_only && (
                <div>
                  <Label className={labelClass}>SCORING_URL</Label>
                  <Input
                    value={formData.scoring_url}
                    onChange={(e) => setField('scoring_url', e.target.value)}
                    placeholder="host:port"
                    disabled={disabled}
                  />
                  <p className="mt-1 text-xs text-muted-foreground">
                    Only used when the patch&apos;s PatchConfig.xml asks for SCORING_URL.
                  </p>
                </div>
              )}
              </>
              )}
            </div>
          </details>
        </motion.div>

        {/* ── Paths ── */}
        <motion.div
          id="section-upgrade-paths"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.3, delay: 0.15 }}
        >
          <details open className="group">
            <summary className="flex cursor-pointer list-none select-none items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold uppercase tracking-wider text-foreground">Application Paths</div>
                <div className="mt-1 text-xs text-muted-foreground">
                  {isAai
                    ? 'FIC paths and EAR build location. FIC_APP_HOME / FIC_DB_HOME are read from the oracle .profile when left empty.'
                    : 'FIC paths, FICServer bin, and EAR build location'}
                </div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 grid grid-cols-1 gap-4 md:grid-cols-2">
              <div>
                <Label className={labelClass}>FIC_HOME</Label>
                <Input value={formData.fic_home} onChange={(e) => setField('fic_home', e.target.value)} disabled={disabled} />
              </div>
              {isAai ? (
                <>
                  <div>
                    <Label className={labelClass}>FIC_APP_HOME (optional)</Label>
                    <Input
                      value={formData.fic_app_home}
                      onChange={(e) => setField('fic_app_home', e.target.value)}
                      placeholder="from oracle .profile"
                      disabled={disabled}
                    />
                  </div>
                  <div>
                    <Label className={labelClass}>FIC_DB_HOME (optional)</Label>
                    <Input
                      value={formData.fic_db_home}
                      onChange={(e) => setField('fic_db_home', e.target.value)}
                      placeholder="from oracle .profile"
                      disabled={disabled}
                    />
                  </div>
                  <div>
                    <Label className={labelClass}>Agent Process Marker (optional)</Label>
                    <Input
                      value={formData.agent_process_pattern}
                      onChange={(e) => setField('agent_process_pattern', e.target.value)}
                      placeholder="text in the agent's command line"
                      disabled={disabled}
                    />
                    <p className="mt-1 text-xs text-muted-foreground">
                      When set, the agent must stop before patching and be running afterwards.
                    </p>
                  </div>
                </>
              ) : (
                <div>
                  <Label className={labelClass}>FICServer Bin</Label>
                  <Input
                    value={formData.fic_server_bin}
                    onChange={(e) => setField('fic_server_bin', e.target.value)}
                    disabled={disabled}
                  />
                </div>
              )}
              <div>
                <Label className={labelClass}>FICWEB Build Dir</Label>
                <Input value={formData.ficweb_dir} onChange={(e) => setField('ficweb_dir', e.target.value)} disabled={disabled} />
              </div>
              <div>
                <Label className={labelClass}>Ant Script</Label>
                <Input value={formData.ant_script} onChange={(e) => setField('ant_script', e.target.value)} disabled={disabled} />
              </div>
            </div>
          </details>
        </motion.div>

        {/* ── WebLogic ── */}
        <motion.div
          id="section-upgrade-weblogic"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.3, delay: 0.2 }}
        >
          <details open className="group">
            <summary className="flex cursor-pointer list-none select-none items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold uppercase tracking-wider text-foreground">WebLogic Redeploy</div>
                <div className="mt-1 text-xs text-muted-foreground">
                  Domain Home is the domain root (not the EAR path). Admin URL must use the AdminServer port. The
                  target server is stopped before patching and started again afterwards; it loads the rebuilt
                  application, which must reach ACTIVE and answer on its URL.
                </div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
              <div className="md:col-span-2">
                <Label className={labelClass}>Domain Home</Label>
                <Input
                  value={formData.weblogic_domain_home}
                  onChange={(e) => setField('weblogic_domain_home', e.target.value)}
                  placeholder="/u01/OFSAA/domains/ofsaa_domain"
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>Admin URL</Label>
                <Input
                  value={formData.weblogic_admin_url}
                  onChange={(e) => setField('weblogic_admin_url', e.target.value)}
                  placeholder="t3://<admin-host>:<admin-port>"
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>WebLogic Username</Label>
                <Input
                  value={formData.weblogic_username}
                  onChange={(e) => setField('weblogic_username', e.target.value)}
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>WebLogic Password</Label>
                <Input
                  type="password"
                  value={formData.weblogic_password}
                  onChange={(e) => setField('weblogic_password', e.target.value)}
                  placeholder="••••••"
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>AdminServer Name</Label>
                <Input
                  value={formData.admin_server_name}
                  onChange={(e) => setField('admin_server_name', e.target.value)}
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>Target Server</Label>
                <Input
                  value={formData.target_server}
                  onChange={(e) => setField('target_server', e.target.value)}
                  placeholder="e.g. OFSAA_MS1"
                  disabled={disabled}
                />
              </div>
              <div>
                <Label className={labelClass}>App Name</Label>
                <Input value={formData.app_name} onChange={(e) => setField('app_name', e.target.value)} disabled={disabled} />
              </div>
            </div>

            {!isAai && (
            <label className="mt-5 flex cursor-pointer items-center gap-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              <input
                type="checkbox"
                checked={formData.start_services_after_deploy}
                onChange={(e) => setField('start_services_after_deploy', e.target.checked)}
                disabled={disabled}
                className="h-4 w-4 rounded border-border"
              />
              Run startofsaa.sh and checkofsaa.sh after patching (before redeploy)
            </label>
            )}
          </details>
        </motion.div>

        {/* ── Backup ── */}
        <motion.div
          id="section-upgrade-backup"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.3, delay: 0.25 }}
        >
          <details open className="group">
            <summary className="flex cursor-pointer list-none select-none items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold uppercase tracking-wider text-foreground">Pre-patch Backup</div>
                <div className="mt-1 text-xs text-muted-foreground">
                  Archives the OFSAA application folder (parent of FIC_HOME) and exports the ATOMIC/CONFIG schemas
                  before the patch runs. If the patch or EAR rebuild fails, both are restored automatically.
                </div>
              </div>
              <SectionChevron />
            </summary>

            <div className="mt-5 flex flex-col gap-2">
              <label className="flex cursor-pointer items-center gap-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                <input
                  type="checkbox"
                  checked={formData.backup_before_patch}
                  onChange={(e) => setField('backup_before_patch', e.target.checked)}
                  disabled={disabled}
                  className="h-4 w-4 rounded border-border"
                />
                Back up application and DB schemas before patching
              </label>
              <label className="flex cursor-pointer items-center gap-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                <input
                  type="checkbox"
                  checked={formData.restore_on_failure}
                  onChange={(e) => setField('restore_on_failure', e.target.checked)}
                  disabled={disabled || !formData.backup_before_patch}
                  className="h-4 w-4 rounded border-border"
                />
                Restore the backup automatically if patching fails
              </label>
            </div>

            {needsWebserver && (
              <div className="mt-5 grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <Label className={labelClass}>WEBSERVER_TYPE</Label>
                  <Input
                    value={formData.webserver_type}
                    onChange={(e) => setField('webserver_type', e.target.value)}
                    placeholder="WEBLOGIC"
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>WEBSERVER_VERSION</Label>
                  <Input
                    value={formData.webserver_version}
                    onChange={(e) => setField('webserver_version', e.target.value)}
                    placeholder="14.1.2"
                    disabled={disabled}
                  />
                </div>
                <p className="text-xs text-muted-foreground sm:col-span-2">
                  Written to the patch&apos;s params.conf before its installer runs (WEBLOGIC | TOMCAT | WEBSPHERE;
                  version e.g. 14.1.2).
                </p>
                <div className="sm:col-span-2">
                  <Label className={labelClass}>Installer Java home</Label>
                  <Input
                    value={formData.installer_java_home}
                    onChange={(e) => setField('installer_java_home', e.target.value)}
                    placeholder="/u01/oracle/Middleware/jdk-17.0.17"
                    disabled={disabled}
                  />
                  <p className="mt-1 text-xs text-muted-foreground">
                    The installer runs with this Java (WebLogic 14.1.2 needs Java 17; the oracle profile still
                    points at Java 11). Only the installer is affected. Leave empty to keep the profile&apos;s Java.
                  </p>
                </div>
              </div>
            )}

            {isAai && (
              <p className="mt-4 text-xs text-muted-foreground">
                AAI ML patch: the DB server login, SYS password, Oracle SID, PDB and CONFIG schema are always needed —
                the run grants SELECT on SYS.V_$PARAMETER to the CONFIG schema as SYS before anything is stopped.
              </p>
            )}
            {(formData.backup_before_patch || isAai) && (
              <div className="mt-5 grid grid-cols-1 gap-4 md:grid-cols-3">
                <div>
                  <Label className={labelClass}>DB SSH Host</Label>
                  <Input
                    value={formData.db_ssh_host}
                    onChange={(e) => setField('db_ssh_host', e.target.value)}
                    placeholder="DB server IP"
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>DB SSH Username</Label>
                  <Input
                    value={formData.db_ssh_username}
                    onChange={(e) => setField('db_ssh_username', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>DB SSH Password</Label>
                  <Input
                    type="password"
                    value={formData.db_ssh_password}
                    onChange={(e) => setField('db_ssh_password', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>SYS Password</Label>
                  <Input
                    type="password"
                    value={formData.db_sys_password}
                    onChange={(e) => setField('db_sys_password', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>PDB / Service Name</Label>
                  <Input
                    value={formData.db_jdbc_service}
                    onChange={(e) => setField('db_jdbc_service', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>Oracle SID (CDB)</Label>
                  <Input
                    value={formData.db_oracle_sid}
                    onChange={(e) => setField('db_oracle_sid', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>ATOMIC Schema</Label>
                  <Input
                    value={formData.schema_atomic_schema_name}
                    onChange={(e) => setField('schema_atomic_schema_name', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>CONFIG Schema</Label>
                  <Input
                    value={formData.schema_config_schema_name}
                    onChange={(e) => setField('schema_config_schema_name', e.target.value)}
                    disabled={disabled}
                  />
                </div>
                <div>
                  <Label className={labelClass}>Schema Password (optional)</Label>
                  <Input
                    type="password"
                    value={formData.schema_password}
                    onChange={(e) => setField('schema_password', e.target.value)}
                    placeholder="Re-applied after restore"
                    disabled={disabled}
                  />
                </div>
              </div>
            )}
          </details>
        </motion.div>

        {errorMsg && (
          <p className="flex items-center gap-1 text-xs text-destructive">
            <ExclamationCircleIcon className="h-4 w-4" />
            {errorMsg}
          </p>
        )}

        <section id="section-upgrade-review" className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5">
          <div className="mb-3 text-sm font-bold uppercase tracking-wider text-foreground">Review &amp; Upgrade</div>
          <FormReview rows={reviewRows} issues={issues} />
        </section>
      </form>
    </FormWorkspace>
  )
}
