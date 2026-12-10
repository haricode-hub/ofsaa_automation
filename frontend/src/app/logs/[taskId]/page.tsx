'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useParams, useRouter } from 'next/navigation'
import { BackgroundMatrix } from '@/components/BackgroundMatrix'
import { ThemeToggle } from '@/components/theme-toggle'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/input'
import { getApiUrl, getWebSocketUrl } from '@/lib/api'

type StatusType = 'connecting' | 'running' | 'waiting_input' | 'failed' | 'completed'

type StatusPayload = {
  status: StatusType
  step?: string
  progress?: number
  module?: 'BD_PACK' | 'ECM_PACK' | 'SANC_PACK' | 'CRR_PACK' | 'EAR_CREATION' | 'DATASOURCE_CREATION' | 'BACKUP' | 'RESTORE' | 'UPGRADE' | 'UPGRADE_AAI'
}

const BD_PACK_STEPS = [
  'Creating oracle user and oinstall group',
  'Creating mount point /u01',
  'Installing KSH and git',
  'Creating .profile file',
  'Installing Java and updating profile',
  'Creating OFSAA directory structure',
  'Checking Oracle client and updating profile',
  'Setting up OFSAA installer and running environment check',
  'Applying config XMLs/properties and running osc.sh',
  'Installing BD PACK with /setup.sh SILENT'
]

const ECM_PACK_STEPS = [
  'Downloading and extracting ECM installer kit',
  'Setting ECM kit permissions',
  'Applying ECM configuration files',
  'Running ECM schema creator (osc.sh)',
  'Running ECM setup (setup.sh SILENT)'
]

const SANC_PACK_STEPS = [
  'Downloading and extracting SANC installer kit',
  'Setting SANC kit permissions',
  'Applying SANC configuration files',
  'Running SANC schema creator (osc.sh)',
  'Running SANC setup (setup.sh SILENT)'
]

const CRR_PACK_STEPS = [
  'Downloading and extracting CRR installer kit',
  'Setting CRR kit permissions',
  'Applying CRR configuration files',
  'Running CRR schema creator (osc.sh)',
  'Backing up EXCEL_MAPPING_MASTER in CONFIG schema',
  'Running CRR setup (setup.sh SILENT)'
]

const EAR_CREATION_STEPS = [
  'Initializing EAR creation & exploding',
  'Granting database privileges',
  'Running EAR creation & exploding script',
  'Running startofsaa.sh',
  'Running checkofsaa.sh',
  'Datasources + App Deployment',
  'Deployment completed'
  // Dynamic datasource steps (e.g. "Creating ANALYST") are appended at runtime
]

const DATASOURCE_CREATION_STEPS = [
  'Initializing datasource creation'
  // Dynamic steps like "Creating ANALYST" are added at runtime
]

const BACKUP_STEPS: string[] = []

const RESTORE_STEPS: string[] = []

const UPGRADE_STEPS = [
  'Verifying upgrade prerequisites',
  'Stopping services (FICServer kept running)',
  'Backing up application and DB schemas',
  'Extracting patch and setting permissions',
  'Configuring PatchConfig.xml',
  'Running patch installer',
  'Rebuilding and exploding application EAR (ant.sh)',
  'Starting OFSAA services (startofsaa.sh)',
  'Running service check (checkofsaa.sh)',
  'Starting WebLogic AdminServer',
  'Starting managed server and redeploying application',
  'Verifying application URL',
  'Upgrade completed'
]

const AAI_PATCH_STEPS = [
  'Loading profile and verifying prerequisites',
  'Stopping managed server',
  'Stopping OFSAA services (FICServer, ICC, agent)',
  'Backing up application and DB schemas',
  'Setting permissions on ficapp, ficweb, ficdb',
  'Extracting AAI patch into kit root',
  'Running AAI patch installer',
  'Clearing managed server tmp and cache',
  'Rebuilding and exploding application EAR (ant.sh)',
  'Starting OFSAA services (FICServer, ICC, agent)',
  'Starting managed server and redeploying application',
  'Verifying application URL',
  'AAI patch completed'
]

// Shown in the patch trackers only when a restore actually runs.
const PATCH_RESTORE_STEP = 'Restoring pre-upgrade backup'

function withPatchRestoreStep(steps: string[], restoreSeen: boolean): string[] {
  if (!restoreSeen) return steps
  // Insert just before the final "completed" entry.
  return [...steps.slice(0, -1), PATCH_RESTORE_STEP, steps[steps.length - 1]]
}

function buildBackupTrackerSteps(step: string, previousSteps: string[]): string[] {
  const normalized = step.trim()
  if (!normalized) return previousSteps

  if (normalized.startsWith('Validating backup before ')) {
    return [normalized]
  }

  const taggedAppMatch = normalized.match(/^Taking application backup \(tar\)(?: \[(.+)\])?$/)
  const taggedDbMatch = normalized.match(/^Taking DB schema backup(?: \[(.+)\])?$/)
  if (taggedAppMatch || taggedDbMatch) {
    const existingValidation = previousSteps.find(item => item.startsWith('Validating backup before '))
    const backupTag = (taggedAppMatch?.[1] || taggedDbMatch?.[1] || '').trim()
    const appStep = backupTag ? `Taking application backup (tar) [${backupTag}]` : 'Taking application backup (tar)'
    const dbStep = backupTag ? `Taking DB schema backup [${backupTag}]` : 'Taking DB schema backup'
    return existingValidation ? [existingValidation, appStep, dbStep] : [appStep, dbStep]
  }

  if (previousSteps.includes(normalized)) return previousSteps
  return [...previousSteps, normalized]
}

function buildRestoreTrackerSteps(step: string, previousSteps: string[]): string[] {
  const normalized = step.trim()
  if (!normalized) return previousSteps

  if (normalized.startsWith('Restoring to ') && normalized.includes(' state after ')) {
    return [normalized, 'Restoring application', 'Restoring DB schemas']
  }

  if (normalized === 'Restoring application' || normalized === 'Restoring DB schemas') {
    const restoreHeader = previousSteps.find(item => item.startsWith('Restoring to '))
    return restoreHeader
      ? [restoreHeader, 'Restoring application', 'Restoring DB schemas']
      : ['Restoring application', 'Restoring DB schemas']
  }

  if (previousSteps.includes(normalized)) return previousSteps
  return [...previousSteps, normalized]
}

export default function LogsPage() {
  const params = useParams()
  const router = useRouter()
  const taskId = String(params?.taskId || '')
  const redirectDelaySec = 120
  const [status, setStatus] = useState<StatusType>('connecting')
  const [currentStep, setCurrentStep] = useState<string>('Initializing connection')
  const [progress, setProgress] = useState<number>(0)
  const [prompt, setPrompt] = useState<string>('')
  const [promptQueue, setPromptQueue] = useState<string[]>([])
  const [inputText, setInputText] = useState('')
  const [outputLines, setOutputLines] = useState<string[]>([])
  const [autoFollowOutput, setAutoFollowOutput] = useState(true)
  const [redirectCountdown, setRedirectCountdown] = useState<number>(redirectDelaySec)
  const [currentModule, setCurrentModule] = useState<'BD_PACK' | 'ECM_PACK' | 'SANC_PACK' | 'CRR_PACK' | 'EAR_CREATION' | 'DATASOURCE_CREATION' | 'BACKUP' | 'RESTORE' | 'UPGRADE' | 'UPGRADE_AAI'>('BD_PACK')
  const [dynamicDsSteps, setDynamicDsSteps] = useState<string[]>([...DATASOURCE_CREATION_STEPS])
  const [dynamicEarSteps, setDynamicEarSteps] = useState<string[]>([...EAR_CREATION_STEPS])
  const [dynamicBackupSteps, setDynamicBackupSteps] = useState<string[]>([...BACKUP_STEPS])
  const [dynamicRestoreSteps, setDynamicRestoreSteps] = useState<string[]>([...RESTORE_STEPS])
  const [maxStepReached, setMaxStepReached] = useState<number>(-1)
  const [patchRestoreSeen, setPatchRestoreSeen] = useState(false)
  const [isCancelling, setIsCancelling] = useState(false)
  const [previousModule, setPreviousModule] = useState<string>('')
  const socketRef = useRef<WebSocket | null>(null)
  const outputEndRef = useRef<HTMLDivElement>(null)
  const outputContainerRef = useRef<HTMLDivElement>(null)
  const pendingLinesRef = useRef<string[]>([])
  const rafIdRef = useRef<number | null>(null)
  const lineCounterRef = useRef(0)

  // Determine which module is active based on current step
  const activeSteps = useMemo(() => {
    if (currentModule === 'ECM_PACK') return ECM_PACK_STEPS
    if (currentModule === 'SANC_PACK') return SANC_PACK_STEPS
    if (currentModule === 'CRR_PACK') return CRR_PACK_STEPS
    if (currentModule === 'EAR_CREATION') return dynamicEarSteps
    if (currentModule === 'DATASOURCE_CREATION') return dynamicDsSteps
    if (currentModule === 'BACKUP') return dynamicBackupSteps
    if (currentModule === 'RESTORE') return dynamicRestoreSteps
    if (currentModule === 'UPGRADE') return withPatchRestoreStep(UPGRADE_STEPS, patchRestoreSeen)
    if (currentModule === 'UPGRADE_AAI') return withPatchRestoreStep(AAI_PATCH_STEPS, patchRestoreSeen)
    return BD_PACK_STEPS
  }, [currentModule, dynamicDsSteps, dynamicEarSteps, dynamicBackupSteps, dynamicRestoreSteps, patchRestoreSeen])

  // Reset maxStepReached when module changes
  useEffect(() => {
    setMaxStepReached(-1)
  }, [currentModule])

  // Track highest step index reached in the current module
  useEffect(() => {
    const idx = activeSteps.indexOf(currentStep)
    if (idx >= 0) {
      setMaxStepReached(prev => Math.max(prev, idx))
    }
  }, [currentStep, activeSteps])

  const moduleLabel = useMemo(() => {
    if (currentModule === 'ECM_PACK') return 'ECM Pack'
    if (currentModule === 'SANC_PACK') return 'SANC Pack'
    if (currentModule === 'CRR_PACK') return 'CRR Pack'
    if (currentModule === 'EAR_CREATION') return 'Deployment'
    if (currentModule === 'DATASOURCE_CREATION') return 'Datasource Creation'
    if (currentModule === 'BACKUP') return 'Backup'
    if (currentModule === 'RESTORE') return 'Restore'
    if (currentModule === 'UPGRADE') return 'BD Patch Upgrade'
    if (currentModule === 'UPGRADE_AAI') return 'AAI ML Patch'
    return 'BD Pack'
  }, [currentModule])

  const statusLabel = useMemo(() => {
    if (status === 'waiting_input') return 'waiting for input'
    if (status === 'connecting') return 'connecting'
    return status
  }, [status])

  useEffect(() => {
    if (!taskId) return

    // Auto-reconnect: if the socket drops (idle network, backend reload, module switch),
    // reopen it; the backend resends the full log history and the current status.
    let disposed = false
    let retryTimer: ReturnType<typeof setTimeout> | null = null
    let pingTimer: ReturnType<typeof setInterval> | null = null
    let attempt = 0

    const connect = () => {
    if (disposed) return
    const ws = new WebSocket(`${getWebSocketUrl()}/ws/${taskId}`)
    socketRef.current = ws

    ws.onopen = () => {
      attempt = 0
      setStatus(prev => (prev === 'completed' || prev === 'failed' ? prev : 'running'))
      if (pingTimer) clearInterval(pingTimer)
      pingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'ping' }))
      }, 20000)
    }

    ws.onmessage = event => {
      try {
        const message = JSON.parse(event.data)
        if (message.type === 'historical_logs') {
          // On reconnect/refresh: load all previous logs from disk
          const logs = Array.isArray(message.data) ? message.data : [message.data]
          const lines = logs
            .flatMap((line: string) => String(line || '').split(/\r?\n/))
            .filter((l: string) => l.length > 0)
          if (lines.length) {
            // Full history replaces what we had; drop any not-yet-flushed live lines
            pendingLinesRef.current = []
            lineCounterRef.current = lines.length
            setOutputLines(lines.length > 2000 ? lines.slice(-2000) : lines)
            if (lines.some((l: string) => l.includes(`[STEP] ${PATCH_RESTORE_STEP}`))) setPatchRestoreSeen(true)
          }
        }
        if (message.type === 'output') {
          const chunk = String(message.data || '')
          const lines = chunk.split(/\r?\n/).filter(l => l.length > 0)
          if (lines.length) {
            // Batch into a pending buffer and flush once per animation frame
            pendingLinesRef.current.push(...lines)
            if (rafIdRef.current === null) {
              rafIdRef.current = requestAnimationFrame(() => {
                const batch = pendingLinesRef.current
                pendingLinesRef.current = []
                rafIdRef.current = null
                if (batch.length) {
                  lineCounterRef.current += batch.length
                  setOutputLines(prev => {
                    const merged = prev.concat(batch)
                    // Keep only the last 2000 lines in state to prevent memory bloat
                    return merged.length > 2000 ? merged.slice(-2000) : merged
                  })
                }
              })
            }
          }
        }
        if (message.type === 'prompt') {
          const promptText = String(message.data || '')
          const lines = promptText.split(/\r?\n/).map(l => l.trim()).filter(Boolean)
          if (lines.length <= 1) {
            setPrompt(lines[0] || promptText)
            setStatus('waiting_input')
          } else {
            setPrompt(lines[0])
            setPromptQueue(lines.slice(1))
            setStatus('waiting_input')
          }
        }
        if (message.type === 'status') {
          const data = message.data as StatusPayload
          if (data?.status) setStatus(data.status)
          if (data?.step) {
            setCurrentStep(data.step)
            if (data.step === PATCH_RESTORE_STEP) setPatchRestoreSeen(true)
          }
          // Use authoritative module from backend if available, fallback to heuristic
          if (data?.module) {
            // Remember the module before BACKUP/RESTORE so we can return to it
            if (data.module !== 'BACKUP' && data.module !== 'RESTORE') {
              setPreviousModule(data.module)
            }
            setCurrentModule(data.module)
          } else if (data?.step) {
            if (EAR_CREATION_STEPS.some(s => s === data.step)) {
              setCurrentModule('EAR_CREATION')
            } else if (CRR_PACK_STEPS.some(s => s === data.step) || data.step.toLowerCase().includes('crr')) {
              setCurrentModule('CRR_PACK')
            } else if (data.step.toLowerCase().includes('sanc')) {
              setCurrentModule('SANC_PACK')
            } else if (SANC_PACK_STEPS.some(s => s === data.step)) {
              setCurrentModule('SANC_PACK')
            } else if (data.step.toLowerCase().includes('ecm')) {
              setCurrentModule('ECM_PACK')
            } else if (ECM_PACK_STEPS.some(s => s === data.step)) {
              setCurrentModule('ECM_PACK')
            } else if (BD_PACK_STEPS.some(s => s === data.step)) {
              setCurrentModule('BD_PACK')
            } else if (UPGRADE_STEPS.some(s => s === data.step)) {
              setCurrentModule('UPGRADE')
            } else if (AAI_PATCH_STEPS.some(s => s === data.step)) {
              setCurrentModule('UPGRADE_AAI')
            }
          }
          // For datasource creation, dynamically add step names (e.g. "Creating ANALYST")
          if (data?.module === 'DATASOURCE_CREATION' && data?.step) {
            setDynamicDsSteps(prev => {
              if (prev.includes(data.step!)) return prev
              return [...prev, data.step!]
            })
          }
          // For BACKUP module, dynamically add step names (tag varies)
          if (data?.module === 'BACKUP' && data?.step) {
            setDynamicBackupSteps(prev => buildBackupTrackerSteps(data.step!, prev))
          }
          // For RESTORE module, dynamically add step names
          if (data?.module === 'RESTORE' && data?.step) {
            setDynamicRestoreSteps(prev => buildRestoreTrackerSteps(data.step!, prev))
          }
          // For EAR_CREATION module, dynamically add datasource steps (e.g. "Creating ANALYST")
          if (data?.module === 'EAR_CREATION' && data?.step) {
            const step = data.step
            // Add datasource steps that aren't in the base EAR list
            if (step.startsWith('Creating ') || step === 'Initializing datasource creation' || step === 'Deployment completed' || step.startsWith('Completed with')) {
              setDynamicEarSteps(prev => {
                if (prev.includes(step)) return prev
                // Insert before the last "completed" step, or append
                const completedIdx = prev.indexOf('EAR creation & exploding completed')
                if (completedIdx >= 0) {
                  const updated = [...prev]
                  updated.splice(completedIdx + 1, 0, step)
                  return updated
                }
                return [...prev, step]
              })
            }
          }
          if (typeof data?.progress === 'number') setProgress(data.progress)
        }
      } catch {
        // Ignore malformed frames
      }
    }

    ws.onclose = () => {
      if (pingTimer) {
        clearInterval(pingTimer)
        pingTimer = null
      }
      if (disposed || socketRef.current !== ws) return
      setStatus(prev => (prev === 'completed' || prev === 'failed' ? prev : 'connecting'))
      attempt += 1
      const delay = Math.min(1000 * attempt, 5000)
      retryTimer = setTimeout(connect, delay)
    }
    }

    connect()

    return () => {
      disposed = true
      if (retryTimer) clearTimeout(retryTimer)
      if (pingTimer) clearInterval(pingTimer)
      socketRef.current?.close()
      if (rafIdRef.current !== null) cancelAnimationFrame(rafIdRef.current)
    }
  }, [taskId])

  useEffect(() => {
    // Only auto-scroll if user is at the bottom (autoFollowOutput is true)
    if (autoFollowOutput && outputContainerRef.current) {
      // Defer scroll until DOM is updated
      requestAnimationFrame(() => {
        if (outputContainerRef.current) {
          outputContainerRef.current.scrollTop = outputContainerRef.current.scrollHeight
        }
      })
    }
  }, [outputLines, autoFollowOutput])

  useEffect(() => {
    if (status !== 'failed') return
    setRedirectCountdown(redirectDelaySec)
    const tick = setInterval(() => {
      setRedirectCountdown(prev => (prev > 0 ? prev - 1 : 0))
    }, 1000)
    const timer = setTimeout(() => {
      router.push('/')
    }, redirectDelaySec * 1000)
    return () => {
      clearTimeout(timer)
      clearInterval(tick)
    }
  }, [status, router, redirectDelaySec])

  const handleOutputScroll = () => {
    const el = outputContainerRef.current
    if (!el) return
    const threshold = 80
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= threshold
    setAutoFollowOutput(atBottom)
  }

  const handleSendInput = () => {
    if (!inputText || !socketRef.current) return
    socketRef.current.send(JSON.stringify({ type: 'user_input', input: inputText }))
    setOutputLines(prev => prev.concat(`> ${inputText}`))
    setInputText('')
    if (promptQueue.length > 0) {
      const [nextPrompt, ...rest] = promptQueue
      setPrompt(nextPrompt)
      setPromptQueue(rest)
      setStatus('waiting_input')
    } else {
      setPrompt('')
      setStatus('running')
    }
  }

  const handleDownloadLogs = useCallback(async () => {
    // Try to fetch full logs from backend (disk-persisted, not capped)
    try {
      const resp = await fetch(`${getApiUrl()}/api/installation/logs/${taskId}/full`)
      if (resp.ok) {
        const blob = await resp.blob()
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = `installation-logs-${taskId.slice(0, 8)}.txt`
        a.click()
        URL.revokeObjectURL(url)
        return
      }
    } catch { /* fallback to local lines */ }
    // Fallback: use in-memory lines (may be capped)
    const content = outputLines.join('\n')
    const blob = new Blob([content], { type: 'text/plain' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `installation-logs-${taskId.slice(0, 8)}.txt`
    a.click()
    URL.revokeObjectURL(url)
  }, [taskId, outputLines])

  // Auto-download logs on completion or failure (including restore-then-fail scenarios)
  const autoDownloadedRef = useRef(false)
  useEffect(() => {
    if ((status === 'completed' || status === 'failed') && outputLines.length > 0 && !autoDownloadedRef.current) {
      autoDownloadedRef.current = true
      // Small delay to ensure final log lines are captured
      const timer = setTimeout(() => handleDownloadLogs(), 1500)
      return () => clearTimeout(timer)
    }
  }, [status, outputLines.length, handleDownloadLogs])

  // Warn user before leaving if task is running (browser close triggers backend grace timer)
  useEffect(() => {
    const isRunning = status === 'running' || status === 'waiting_input' || status === 'connecting'
    if (!isRunning) return
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ''
    }
    window.addEventListener('beforeunload', handler)
    return () => window.removeEventListener('beforeunload', handler)
  }, [status])

  const handleCancelTask = async () => {
    if (!confirm('Are you sure you want to stop this process? This will kill all running commands on the remote server.')) return
    setIsCancelling(true)
    try {
      const resp = await fetch(`${getApiUrl()}/api/installation/tasks/${taskId}/cancel`, { method: 'DELETE' })
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}))
        alert(err.detail || 'Failed to cancel task')
      }
    } catch (e) {
      alert('Failed to cancel: ' + (e instanceof Error ? e.message : 'unknown error'))
    } finally {
      setIsCancelling(false)
    }
  }

  const statusColor = (() => {
    if (status === 'failed') return 'text-destructive'
    if (status === 'completed') return 'text-success'
    if (status === 'waiting_input') return 'text-warning'
    return 'text-primary'
  })()

  const statusDotColor = (() => {
    if (status === 'failed') return 'bg-destructive'
    if (status === 'completed') return 'bg-success'
    if (status === 'waiting_input') return 'bg-warning'
    return 'bg-primary'
  })()

  const statusBadgeClass = (() => {
    if (status === 'failed') return 'border-destructive/40 text-destructive'
    if (status === 'completed') return 'border-success/40 text-success'
    if (status === 'waiting_input') return 'border-warning/40 text-warning'
    return 'border-primary/40 text-primary'
  })()

  return (
    <div className="relative min-h-screen bg-background text-foreground">
      <BackgroundMatrix />

      <div className="page-frame relative z-10 mx-auto flex min-h-screen w-full max-w-[1800px] flex-col px-6 lg:px-10">
        <header className="sticky top-0 z-30 -mx-6 mb-6 border-b border-border bg-background/85 px-6 py-3 backdrop-blur lg:-mx-10 lg:px-10">
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-center gap-3">
              <a href="/" className="text-xl font-black tracking-tighter">SensAi</a>
              <Badge variant="outline" className={`gap-1.5 ${statusBadgeClass}`}>
                <span className={`size-1.5 rounded-full ${statusDotColor}`} />
                {statusLabel}
              </Badge>
              <span className="hidden text-xs text-muted-foreground sm:inline">
                Task: {taskId.slice(0, 8)}...
              </span>
            </div>
            <div className="flex items-center gap-2">
              {(status === 'running' || status === 'waiting_input' || status === 'connecting') && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleCancelTask}
                  disabled={isCancelling}
                  className="border-destructive/60 text-destructive hover:bg-destructive/10 hover:text-destructive"
                >
                  {isCancelling ? 'Stopping...' : 'Stop Process'}
                </Button>
              )}
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={handleDownloadLogs}
                disabled={outputLines.length === 0}
              >
                Download Logs
              </Button>
              <ThemeToggle />
            </div>
          </div>
        </header>

        <main className="min-h-0 flex-1 pb-6">
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-[280px_minmax(0,1fr)] lg:gap-6">
            {/* Steps */}
            <aside className="h-[56vh] overflow-y-auto rounded-xl border border-border bg-card/50 p-4 lg:h-[calc(100vh-11rem)] lg:p-5">
              <div className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                {moduleLabel}
              </div>
              <div className="mt-1 text-xs text-muted-foreground">Step Tracker</div>
              <div className="mt-4 space-y-3 text-sm">
                {activeSteps.map((step, idx) => {
                  const isActive = currentStep === step
                  const isCompleted =
                    status === 'completed' || (maxStepReached >= 0 && idx < maxStepReached)
                  return (
                    <div
                      key={step}
                      className={`flex items-start gap-3 ${
                        isActive
                          ? 'font-medium text-primary'
                          : isCompleted
                            ? 'text-secondary-foreground'
                            : 'text-muted-foreground'
                      }`}
                    >
                      <div
                        className={`mt-1 h-2 w-2 shrink-0 rounded-full ${
                          isActive ? 'bg-primary' : isCompleted ? 'bg-success' : 'bg-border'
                        }`}
                      />
                      <div className="leading-snug">{step}</div>
                    </div>
                  )
                })}
              </div>
            </aside>

            {/* Terminal */}
            <section className="flex h-[70vh] flex-col overflow-hidden rounded-xl border border-border bg-card/50 lg:h-[calc(100vh-11rem)]">
              <div className="border-b border-border px-4 py-3">
                <div className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Live Terminal Output
                </div>
                <div className="mt-1 text-sm text-foreground">{currentStep}</div>
              </div>
              <div
                ref={outputContainerRef}
                onScroll={handleOutputScroll}
                className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden bg-muted/30 p-4 font-mono text-sm"
              >
                {outputLines.map((line, idx) => (
                  <div key={idx} className="whitespace-pre-wrap break-words leading-relaxed">
                    {line}
                  </div>
                ))}
                <div ref={outputEndRef} />
              </div>

              <div className="border-t border-border bg-card/60 px-4 py-3">
                <div className="mb-2 text-xs text-secondary-foreground">
                  {prompt ? `Prompt: ${prompt}` : 'Waiting for prompt...'}
                </div>
                {status === 'failed' && (
                  <div className="mb-2 text-xs text-warning">
                    Returning to form with saved inputs in {redirectCountdown}s...
                  </div>
                )}
                <div className="flex gap-3">
                  <Textarea
                    value={inputText}
                    onChange={e => setInputText(e.target.value)}
                    onKeyDown={e => {
                      if (e.key === 'Enter' && !e.shiftKey) {
                        e.preventDefault()
                        handleSendInput()
                      }
                    }}
                    placeholder="Type response. Use Shift+Enter for multi-line. Press Enter to send."
                    rows={2}
                    className="flex-1 resize-none bg-muted text-sm"
                    disabled={status !== 'waiting_input'}
                  />
                  <Button
                    type="button"
                    size="lg"
                    onClick={handleSendInput}
                    disabled={status !== 'waiting_input' || !inputText}
                    className="self-end"
                  >
                    Send
                  </Button>
                </div>
              </div>
            </section>
          </div>
        </main>
      </div>
    </div>
  )
}