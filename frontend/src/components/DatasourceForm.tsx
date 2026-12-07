'use client'
import { SectionChevron } from '@/components/ui/section-chevron'

import { useState } from 'react'
import { useRouter } from 'next/navigation'
import { motion } from 'framer-motion'
import { getApiUrl } from '@/lib/api'
import {
  ServerIcon,
  PlusIcon,
  TrashIcon,
  RocketLaunchIcon,
  ExclamationCircleIcon,
  ArrowPathIcon
} from '@heroicons/react/24/outline'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { FormWorkspace } from '@/components/layout/form-workspace'
import { FormReview } from '@/components/form-review'
import type { NavSection } from '@/components/layout/section-nav'

// ─── Types ────────────────────────────────────────────────────────

export interface DatasourceEntry {
  ds_name: string
  jndi_name: string
  db_url: string
  db_user: string
  db_password: string
  targets: string  // comma-separated, split on submit
}

export interface DatasourceFormData {
  host: string
  username: string
  password: string
  admin_url: string
  weblogic_username: string
  weblogic_password: string
  datasources: DatasourceEntry[]
}

const DEFAULT_DATASOURCES: DatasourceEntry[] = [
  {
    ds_name: 'jdbc/ABORACLECLOUD',
    jndi_name: 'jdbc/ABORACLECLOUD',
    db_url: 'jdbc:oracle:thin:@//localhost:1521/FLEXPDB1',
    db_user: 'OFSATOMIC',
    db_password: '',
    targets: 'AdminServer'
  },
  {
    ds_name: 'jdbc/ABORACLEREF',
    jndi_name: 'jdbc/ABOLRACLEREF',
    db_url: 'jdbc:oracle:thin:@//localhost:1521/FLEXPDB1',
    db_user: 'OFSATOMIC',
    db_password: '',
    targets: 'AdminServer'
  },
  {
    ds_name: 'jdbc/CONFREF',
    jndi_name: 'jdbc/CONFREF',
    db_url: 'jdbc:oracle:thin:@//localhost:1521/FLEXPDB1',
    db_user: 'OFSCONFIG',
    db_password: '',
    targets: 'AdminServer'
  },
  {
    ds_name: 'jdbc/FICABORACLECONF',
    jndi_name: 'jdbc/FICABORACLECONF',
    db_url: 'jdbc:oracle:thin:@//localhost:1521/FLEXPDB1',
    db_user: 'OFSCONFIG',
    db_password: '',
    targets: 'AdminServer'
  },
  {
    ds_name: 'jdbc/FICMASTER',
    jndi_name: 'jdbc/FICMASTER',
    db_url: 'jdbc:oracle:thin:@//localhost:1521/FLEXPDB1',
    db_user: 'OFSCONFIG',
    db_password: '',
    targets: 'AdminServer'
  }
]

const DS_FORM_STORAGE_KEY = 'ofsaa_datasource_form_v1'

// ─── Component ────────────────────────────────────────────────────

export function DatasourceForm() {
  const router = useRouter()

  const [formData, setFormData] = useState<DatasourceFormData>(() => {
    if (typeof window !== 'undefined') {
      try {
        const saved = localStorage.getItem(DS_FORM_STORAGE_KEY)
        if (saved) return JSON.parse(saved)
      } catch { /* ignore */ }
    }
    return {
      host: '',
      username: 'root',
      password: '',
      admin_url: 't3://localhost:7001',
      weblogic_username: 'weblogic',
      weblogic_password: '',
      datasources: DEFAULT_DATASOURCES.map(ds => ({ ...ds }))
    }
  })

  const [isLoading, setIsLoading] = useState(false)
  const [status, setStatus] = useState<'idle' | 'success' | 'error'>('idle')
  const [errorMsg, setErrorMsg] = useState('')

  // Persist to localStorage on every change
  const updateForm = (next: DatasourceFormData) => {
    setFormData(next)
    try { localStorage.setItem(DS_FORM_STORAGE_KEY, JSON.stringify(next)) } catch { /* ignore */ }
  }

  const handleFieldChange = (field: keyof Omit<DatasourceFormData, 'datasources'>, value: string) => {
    updateForm({ ...formData, [field]: value })
  }

  // ── Datasource row helpers ──

  const addDatasource = () => {
    updateForm({ ...formData, datasources: [...formData.datasources, { ds_name: '', jndi_name: '', db_url: '', db_user: '', db_password: '', targets: '' }] })
  }

  const removeDatasource = (idx: number) => {
    if (formData.datasources.length <= 1) return
    updateForm({ ...formData, datasources: formData.datasources.filter((_, i) => i !== idx) })
  }

  const updateDatasource = (idx: number, field: keyof DatasourceEntry, value: string) => {
    const updated = formData.datasources.map((ds, i) => i === idx ? { ...ds, [field]: value } : ds)
    updateForm({ ...formData, datasources: updated })
  }

  // ── Submit ──

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setErrorMsg('')

    // Basic validation
    if (!formData.host || !formData.username || !formData.password) {
      setStatus('error'); setErrorMsg('SSH connection fields are required.'); return
    }
    if (!formData.admin_url || !formData.weblogic_username || !formData.weblogic_password) {
      setStatus('error'); setErrorMsg('WebLogic admin credentials are required.'); return
    }
    const validDs = formData.datasources.filter(ds => ds.ds_name && ds.jndi_name && ds.db_url && ds.db_user && ds.db_password)
    if (validDs.length === 0) {
      setStatus('error'); setErrorMsg('At least one complete datasource is required.'); return
    }

    setIsLoading(true)
    try {
      const response = await fetch(`${getApiUrl()}/api/installation/create-datasources`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          host: formData.host,
          username: formData.username,
          password: formData.password,
          admin_url: formData.admin_url,
          weblogic_username: formData.weblogic_username,
          weblogic_password: formData.weblogic_password,
          datasources: validDs.map(ds => ({
            ds_name: ds.ds_name,
            jndi_name: ds.jndi_name,
            db_url: ds.db_url,
            db_user: ds.db_user,
            db_password: ds.db_password,
            targets: ds.targets.split(',').map(t => t.trim()).filter(Boolean)
          }))
        })
      })

      if (!response.ok) {
        const err = await response.json().catch(() => ({}))
        throw new Error(err.detail || `HTTP ${response.status}`)
      }

      const result = await response.json()
      router.push(`/logs/${result.task_id}`)
    } catch (error) {
      console.error('Datasource creation failed:', error)
      setStatus('error')
      setErrorMsg(error instanceof Error ? error.message : 'Unknown error')
      setIsLoading(false)
      setTimeout(() => setStatus('idle'), 5000)
    }
  }

  // ── Render helpers ──

  const labelClass = 'mb-1.5 block text-xs font-semibold uppercase tracking-wider text-muted-foreground'

  const navSections: NavSection[] = [
    {
      id: 'section-ds-connection',
      label: 'Connection',
      status: formData.host && formData.username && formData.password ? 'complete' : 'idle',
    },
    {
      id: 'section-ds-admin',
      label: 'WebLogic Admin',
      status:
        formData.admin_url && formData.weblogic_username && formData.weblogic_password ? 'complete' : 'idle',
    },
    {
      id: 'section-ds-list',
      label: 'Datasources',
      status: formData.datasources.some((ds) => ds.ds_name && ds.jndi_name && ds.db_url) ? 'complete' : 'idle',
    },
    { id: 'section-ds-review', label: 'Review & Deploy', status: errorMsg ? 'error' : 'idle' },
  ]

  const dsReviewRows = [
    { label: 'Target Host', value: formData.host, mono: true },
    { label: 'SSH User', value: formData.username, mono: true },
    { label: 'Admin URL', value: formData.admin_url, mono: true },
    { label: 'WebLogic User', value: formData.weblogic_username },
    { label: 'Datasources', value: `${formData.datasources.length} configured` },
  ]

  const dsIssues = errorMsg ? [{ label: errorMsg, sectionId: 'section-ds-connection' }] : []
  const statusText = isLoading
    ? 'Creating datasources…'
    : status === 'error'
      ? 'Datasource creation failed'
      : errorMsg || 'Ready to deploy'
  const statusTone = status === 'error' || errorMsg ? 'error' : 'default'

  return (
    <FormWorkspace
      sections={navSections}
      statusText={statusText}
      statusTone={statusTone}
      action={
        <Button
          type="submit"
          form="datasource-form"
          size="lg"
          disabled={isLoading}
          className="h-10 gap-2"
        >
          {isLoading ? (
            <><ArrowPathIcon className="size-5 animate-spin" /><span>Creating...</span></>
          ) : (
            <><RocketLaunchIcon className="size-5" /><span>Create Datasources</span></>
          )}
        </Button>
      }
    >
      <form id="datasource-form" onSubmit={handleSubmit} className="w-full space-y-6">

        {/* ── SSH Connection ── */}
        <motion.div
          id="section-ds-connection"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.3 }}
        >
          <details open className="group">
            <summary className="list-none cursor-pointer select-none flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold text-foreground uppercase tracking-wider">
                  <ServerIcon className="inline h-4 w-4 mr-1 -mt-0.5" />
                  App Server Connection
                </div>
                <div className="text-xs text-muted-foreground mt-1">SSH credentials for the target app server</div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 grid grid-cols-1 md:grid-cols-3 gap-4">
              <div>
                <Label className={labelClass}>Host / IP</Label>
                <Input value={formData.host} onChange={e => handleFieldChange('host', e.target.value)} placeholder="192.168.1.100" required />
              </div>
              <div>
                <Label className={labelClass}>Username</Label>
                <Input value={formData.username} onChange={e => handleFieldChange('username', e.target.value)} placeholder="root" required />
              </div>
              <div>
                <Label className={labelClass}>Password</Label>
                <Input type="password" value={formData.password} onChange={e => handleFieldChange('password', e.target.value)} placeholder="••••••" required />
              </div>
            </div>
          </details>
        </motion.div>

        {/* ── WebLogic Admin ── */}
        <motion.div
          id="section-ds-admin"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.3, delay: 0.1 }}
        >
          <details open className="group">
            <summary className="list-none cursor-pointer select-none flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold text-foreground uppercase tracking-wider">WebLogic Admin</div>
                <div className="text-xs text-muted-foreground mt-1">Admin server URL and credentials for WLST connection</div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 grid grid-cols-1 md:grid-cols-3 gap-4">
              <div>
                <Label className={labelClass}>Admin URL</Label>
                <Input value={formData.admin_url} onChange={e => handleFieldChange('admin_url', e.target.value)} placeholder="t3://localhost:7001" required />
              </div>
              <div>
                <Label className={labelClass}>WebLogic Username</Label>
                <Input value={formData.weblogic_username} onChange={e => handleFieldChange('weblogic_username', e.target.value)} placeholder="weblogic" required />
              </div>
              <div>
                <Label className={labelClass}>WebLogic Password</Label>
                <Input type="password" value={formData.weblogic_password} onChange={e => handleFieldChange('weblogic_password', e.target.value)} placeholder="••••••" required />
              </div>
            </div>
          </details>
        </motion.div>

        {/* ── Datasources ── */}
        <motion.div
          id="section-ds-list"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
          initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.3, delay: 0.2 }}
        >
          <details open className="group">
            <summary className="list-none cursor-pointer select-none flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-bold text-foreground uppercase tracking-wider">Datasources</div>
                <div className="text-xs text-muted-foreground mt-1">
                  Define JDBC datasources to create in WebLogic ({formData.datasources.length} configured)
                </div>
              </div>
              <SectionChevron />
            </summary>
            <div className="mt-5 space-y-5">
              {formData.datasources.map((ds, idx) => (
                <div key={idx} className="rounded-lg border border-border/60 bg-background/30 p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold text-primary uppercase tracking-wider">
                      Datasource #{idx + 1}
                    </span>
                    {formData.datasources.length > 1 && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => removeDatasource(idx)}
                        className="h-6 gap-1 px-2 text-xs text-destructive hover:bg-destructive/10 hover:text-destructive"
                      >
                        <TrashIcon className="size-3.5" />
                        Remove
                      </Button>
                    )}
                  </div>

                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
                    <div>
                      <Label className={labelClass}>Datasource Name</Label>
                      <Input value={ds.ds_name} onChange={e => updateDatasource(idx, 'ds_name', e.target.value)} placeholder="OFSAADataSource" />
                    </div>
                    <div>
                      <Label className={labelClass}>JNDI Name</Label>
                      <Input value={ds.jndi_name} onChange={e => updateDatasource(idx, 'jndi_name', e.target.value)} placeholder="jdbc/OFSAADataSource" />
                    </div>
                    <div>
                      <Label className={labelClass}>DB URL</Label>
                      <Input value={ds.db_url} onChange={e => updateDatasource(idx, 'db_url', e.target.value)} placeholder="jdbc:oracle:thin:@//host:1521/service" />
                    </div>
                    <div>
                      <Label className={labelClass}>DB Username</Label>
                      <Input value={ds.db_user} onChange={e => updateDatasource(idx, 'db_user', e.target.value)} placeholder="OFSCONFIG" />
                    </div>
                    <div>
                      <Label className={labelClass}>DB Password</Label>
                      <Input type="password" value={ds.db_password} onChange={e => updateDatasource(idx, 'db_password', e.target.value)} placeholder="••••••" />
                    </div>
                    <div>
                      <Label className={labelClass}>Targets (comma-separated)</Label>
                      <Input value={ds.targets} onChange={e => updateDatasource(idx, 'targets', e.target.value)} placeholder="AdminServer, ofsaa_server1" />
                    </div>
                  </div>
                </div>
              ))}

              <Button
                type="button"
                variant="link"
                size="sm"
                onClick={addDatasource}
                className="gap-2 px-0 text-xs font-semibold uppercase tracking-wider"
              >
                <PlusIcon className="size-4" />
                Add Datasource
              </Button>
            </div>
          </details>
        </motion.div>

        {/* Error */}
        {errorMsg && (
          <p className="text-xs text-destructive flex items-center gap-1">
            <ExclamationCircleIcon className="h-4 w-4" />
            {errorMsg}
          </p>
        )}

        {/* Review & Deploy */}
        <section
          id="section-ds-review"
          className="scroll-mt-24 rounded-xl border border-border bg-card/50 p-4 lg:p-5"
        >
          <div className="mb-3 text-sm font-bold uppercase tracking-wider text-foreground">
            Review &amp; Deploy
          </div>
          <FormReview rows={dsReviewRows} issues={dsIssues} />
        </section>
      </form>
    </FormWorkspace>
  )
}
