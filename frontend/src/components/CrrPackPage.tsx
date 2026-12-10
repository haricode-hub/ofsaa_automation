'use client'

import { useEffect, useMemo, useState } from 'react'
import { CrrPackForm, CrrFormData, createDefaultCrrData, validateCrrData } from '@/components/CrrPackForm'

interface CrrPackPageProps {
  enabled: boolean
  submitted?: boolean
  host: string
  configSchemaName: string
  atomicSchemaName: string
  schemaDatafileDir?: string
  bdSchemaPassword?: string
  bdJdbcPort?: string
  dbHost?: string
  dbService?: string
  initialData?: CrrFormData | null
  onChange: (data: CrrFormData, isValid: boolean) => void
}

export function CrrPackPage({ enabled, submitted, host, configSchemaName, atomicSchemaName, schemaDatafileDir, bdSchemaPassword, bdJdbcPort, dbHost, dbService, initialData, onChange }: CrrPackPageProps) {
  const [data, setData] = useState<CrrFormData>(
    () => ({ ...createDefaultCrrData(configSchemaName, atomicSchemaName, host, dbHost, dbService), ...(initialData || {}) })
  )

  // Sync key fields from BD Pack -> CRR whenever they change
  useEffect(() => {
    setData((prev) => {
      const next = { ...prev, hostname: host || prev.hostname, configSchemaName, atomicSchemaName }
      if (dbHost) next.jdbc_host = dbHost
      if (dbService) next.jdbc_service = dbService
      if (schemaDatafileDir) next.datafileDir = schemaDatafileDir
      if (bdSchemaPassword && !prev.schemaPassword) next.schemaPassword = bdSchemaPassword
      if (bdJdbcPort) next.jdbc_port = bdJdbcPort
      return next
    })
  }, [host, configSchemaName, atomicSchemaName, schemaDatafileDir, bdSchemaPassword, bdJdbcPort, dbHost, dbService])

  const validation = useMemo(() => validateCrrData(data), [data])

  useEffect(() => {
    onChange(data, validation.isValid)
  }, [data, validation.isValid, onChange])

  if (!enabled) return null

  return (
    <section id="section-crr" className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5 space-y-4">
      <div className="text-sm font-bold text-foreground uppercase tracking-wider">CRR Pack Configuration</div>
      <div className="text-xs text-muted-foreground">
        Database &amp; Host, Schema &amp; Password, Tablespaces, RR_UPLOAD_MODEL. Runs after SANC.
      </div>
      <CrrPackForm data={data} errors={submitted ? validation.errors : {}} onChange={setData} />
      {submitted && !validation.isValid && <p className="text-xs text-destructive">Review has blocking validation errors. Resolve highlighted fields before submit.</p>}
    </section>
  )
}
