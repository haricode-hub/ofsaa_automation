'use client'
import { SectionChevron } from '@/components/ui/section-chevron'

import { Input } from '@/components/ui/input'
import { Field } from '@/components/ui/field'
import { Select } from '@/components/ui/select'

export interface CrrFormData {
  // OFS_CRR_SCHEMA_IN.xml
  jdbc_host: string
  jdbc_port: string
  jdbc_service: string
  hostname: string
  setupInfoName: string
  isTcps: 'TRUE' | 'FALSE'
  prefixSchemaName: 'Y' | 'N'
  applySameForAll: 'Y' | 'N'
  schemaPassword: string
  datafileDir: string
  tablespaceAutoextend: '' | 'ON' | 'OFF'
  configSchemaName: string
  atomicSchemaName: string
  // OFS_RRS default.properties
  rrUploadModel: string
}

export interface CrrValidationResult {
  isValid: boolean
  errors: Record<string, string>
}

const REQUIRED_FIELDS: Array<keyof CrrFormData> = [
  'jdbc_host',
  'jdbc_port',
  'jdbc_service',
  'hostname',
  'schemaPassword',
  'configSchemaName',
  'atomicSchemaName',
  'rrUploadModel',
]

export function createDefaultCrrData(
  configSchemaName: string,
  atomicSchemaName: string,
  host: string,
  dbHost = '',
  dbService = ''
): CrrFormData {
  return {
    jdbc_host: dbHost,
    jdbc_port: '1521',
    jdbc_service: dbService,
    hostname: host || '',
    setupInfoName: 'DEV',
    isTcps: 'FALSE',
    prefixSchemaName: 'N',
    applySameForAll: 'Y',
    schemaPassword: '',
    datafileDir: '/u01/app/oracle/oradata/OFSAA/OFSAADB',
    tablespaceAutoextend: '',
    configSchemaName,
    atomicSchemaName,
    rrUploadModel: '1',
  }
}

export function validateCrrData(data: CrrFormData): CrrValidationResult {
  const errors: Record<string, string> = {}
  REQUIRED_FIELDS.forEach((field) => {
    const value = data[field]
    if (!value || `${value}`.trim() === '') {
      errors[field] = 'This field is required.'
    }
  })
  return { isValid: Object.keys(errors).length === 0, errors }
}

interface CrrPackFormProps {
  data: CrrFormData
  errors: Record<string, string>
  onChange: (next: CrrFormData) => void
}

export function CrrPackForm({ data, errors, onChange }: CrrPackFormProps) {
  const update = <K extends keyof CrrFormData>(field: K, value: CrrFormData[K]) => {
    onChange({ ...data, [field]: value })
  }

  const input = (label: string, field: keyof CrrFormData, placeholder = '', type: 'text' | 'password' = 'text') => (
    <Field label={label} error={errors[field]}>
      <Input
        type={type}
        value={String(data[field] ?? '')}
        onChange={(e) => update(field, e.target.value as CrrFormData[typeof field])}
        placeholder={placeholder}
        aria-invalid={errors[field] ? true : undefined}
      />
    </Field>
  )

  return (
    <div className="space-y-6">
      <details id="section-crr-schema" open className="group scroll-mt-24 rounded-xl border border-border bg-card/40 p-4">
        <summary className="list-none cursor-pointer select-none flex items-center justify-between gap-3">
          <div>
            <div className="text-sm font-bold text-foreground uppercase tracking-wider">Schema Creator (OFS_CRR_SCHEMA_IN.xml)</div>
            <div className="text-xs text-muted-foreground mt-1">JDBC, tablespace paths, schema names, and password. Saved to git (CRR_PACK) before the install.</div>
          </div>
          <SectionChevron />
        </summary>
        <div className="mt-5 space-y-4">
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            {input('JDBC Host (DB IP)', 'jdbc_host', '192.168.3.206')}
            {input('JDBC Port', 'jdbc_port', '1521')}
            {input('JDBC Service Name', 'jdbc_service', 'FCCMDB.jmrinfotechblr.com')}
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {input('Application IP (HOST)', 'hostname', '192.168.3.207')}
            {input('SETUPINFO NAME', 'setupInfoName', 'DEV')}
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Field label="IS_TCPS">
              <Select value={data.isTcps} onChange={(e) => update('isTcps', e.target.value as 'TRUE' | 'FALSE')}>
                <option value="FALSE">FALSE</option>
                <option value="TRUE">TRUE</option>
              </Select>
            </Field>
            <Field label="PREFIX_SCHEMA_NAME">
              <Select value={data.prefixSchemaName} onChange={(e) => update('prefixSchemaName', e.target.value as 'Y' | 'N')}>
                <option value="N">N</option>
                <option value="Y">Y</option>
              </Select>
            </Field>
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <Field label="ApplySameForAll">
              <Select value={data.applySameForAll} onChange={(e) => update('applySameForAll', e.target.value as 'Y' | 'N')}>
                <option value="Y">Y</option>
                <option value="N">N</option>
              </Select>
            </Field>
            {input('Schema Password', 'schemaPassword', '', 'password')}
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {input('CONFIG Schema Name', 'configSchemaName', 'FCCMCONFIG')}
            {input('ATOMIC Schema Name', 'atomicSchemaName', 'FCCMATOMIC')}
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {input('Datafile Directory', 'datafileDir', '/u01/app/oracle/oradata/HFOFSAAD/FCCMDB')}
            <Field label="Tablespace AUTOEXTEND">
              <Select value={data.tablespaceAutoextend} onChange={(e) => update('tablespaceAutoextend', e.target.value as '' | 'ON' | 'OFF')}>
                <option value="">Keep value from kit</option>
                <option value="ON">ON</option>
                <option value="OFF">OFF</option>
              </Select>
            </Field>
          </div>
        </div>
      </details>

      <details id="section-crr-properties" open className="group scroll-mt-24 rounded-xl border border-border bg-card/40 p-4">
        <summary className="list-none cursor-pointer select-none flex items-center justify-between gap-3">
          <div>
            <div className="text-sm font-bold text-foreground uppercase tracking-wider">default.properties (OFS_RRS)</div>
            <div className="text-xs text-muted-foreground mt-1">Only RR_UPLOAD_MODEL is changed; every other line stays as shipped.</div>
          </div>
          <SectionChevron />
        </summary>
        <div className="mt-5 grid grid-cols-1 lg:grid-cols-2 gap-4">
          {input('RR_UPLOAD_MODEL', 'rrUploadModel', '1')}
        </div>
      </details>

      <div className="text-xs text-muted-foreground rounded-xl border border-border bg-card/40 p-4">
        OFSAAI_InstallConfig.xml for CRR uses the values from the BD Pack &quot;OFSAAI InstallConfig&quot; section above, and is saved to git with them.
        The post-osc.sh step runs <code>CREATE TABLE EXCEL_MAPPING_MASTER_BKP AS SELECT * FROM EXCEL_MAPPING_MASTER</code> in the CONFIG schema.
      </div>
    </div>
  )
}
