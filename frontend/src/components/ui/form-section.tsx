'use client'

import * as React from 'react'
import { cn } from '@/lib/utils'
import { SectionChevron } from '@/components/ui/section-chevron'

export type SectionStatus = 'idle' | 'complete' | 'error' | 'optional'

export const sectionStatusDot: Record<SectionStatus, string> = {
  idle: 'bg-border',
  complete: 'bg-success',
  error: 'bg-destructive',
  optional: 'bg-muted-foreground/40',
}

const statusBadge: Record<SectionStatus, { label: string; className: string }> = {
  idle: { label: 'Pending', className: 'border-border text-muted-foreground' },
  complete: { label: 'Complete', className: 'border-success/40 text-success' },
  error: { label: 'Needs attention', className: 'border-destructive/40 text-destructive' },
  optional: { label: 'Optional', className: 'border-border text-muted-foreground' },
}

interface FormSectionProps {
  id: string
  index?: number
  title: string
  description?: React.ReactNode
  status?: SectionStatus
  defaultOpen?: boolean
  className?: string
  children: React.ReactNode
}

export function FormSection({
  id,
  index,
  title,
  description,
  status = 'idle',
  defaultOpen = true,
  className,
  children,
}: FormSectionProps) {
  const badge = statusBadge[status]

  return (
    <section
      id={id}
      className={cn('scroll-mt-24 rounded-xl border border-border bg-card/50', className)}
    >
      <details open={defaultOpen} className="group">
        <summary className="flex cursor-pointer list-none items-center justify-between gap-3 p-4 [&::-webkit-details-marker]:hidden lg:p-5">
          <div className="flex min-w-0 items-start gap-3">
            {typeof index === 'number' && (
              <span className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-md bg-muted text-xs font-semibold text-muted-foreground">
                {String(index).padStart(2, '0')}
              </span>
            )}
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-sm font-bold uppercase tracking-wider text-foreground">
                  {title}
                </span>
                <span className={cn('rounded-4xl border px-2 py-0.5 text-[10px] font-medium', badge.className)}>
                  {badge.label}
                </span>
              </div>
              {description && (
                <div className="mt-1 text-xs text-muted-foreground">{description}</div>
              )}
            </div>
          </div>
          <SectionChevron />
        </summary>
        <div className="px-4 pb-4 lg:px-5 lg:pb-5">{children}</div>
      </details>
    </section>
  )
}
