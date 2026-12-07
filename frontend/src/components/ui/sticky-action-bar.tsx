'use client'

import * as React from 'react'
import { cn } from '@/lib/utils'

export type ActionStatusTone = 'default' | 'success' | 'error' | 'warning'

const toneClass: Record<ActionStatusTone, string> = {
  default: 'text-muted-foreground',
  success: 'text-success',
  error: 'text-destructive',
  warning: 'text-warning',
}

interface StickyActionBarProps {
  statusText: string
  statusTone?: ActionStatusTone
  action: React.ReactNode
  reset?: React.ReactNode
}

export function StickyActionBar({
  statusText,
  statusTone = 'default',
  action,
  reset,
}: StickyActionBarProps) {
  return (
    <div className="sticky bottom-4 z-20 mt-8 w-full">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-background/90 px-4 py-3 shadow-lg backdrop-blur">
        <div className={cn('text-xs font-medium', toneClass[statusTone])}>{statusText}</div>
        <div className="flex items-center gap-2">
          {reset}
          {action}
        </div>
      </div>
    </div>
  )
}
