'use client'

import * as React from 'react'
import { ExclamationTriangleIcon, CheckCircleIcon } from '@heroicons/react/24/outline'
import { cn } from '@/lib/utils'

export interface ReviewRow {
  label: string
  value: React.ReactNode
  mono?: boolean
}

export interface ReviewIssue {
  label: string
  sectionId: string
}

interface FormReviewProps {
  rows: ReviewRow[]
  issues?: ReviewIssue[]
}

export function FormReview({ rows, issues = [] }: FormReviewProps) {
  const jump = (sectionId: string) => {
    document.getElementById(sectionId)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        {rows.map((row) => (
          <div
            key={row.label}
            className="rounded-lg border border-border bg-card/40 px-3 py-2"
          >
            <div className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
              {row.label}
            </div>
            <div
              className={cn(
                'mt-0.5 truncate text-sm text-foreground',
                row.mono && 'font-mono'
              )}
              title={typeof row.value === 'string' ? row.value : undefined}
            >
              {row.value || '—'}
            </div>
          </div>
        ))}
      </div>

      {issues.length > 0 ? (
        <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-3">
          <div className="mb-2 flex items-center gap-2 text-sm font-semibold text-destructive">
            <ExclamationTriangleIcon className="size-4" />
            {issues.length} issue{issues.length === 1 ? '' : 's'} to resolve
          </div>
          <ul className="space-y-1">
            {issues.map((issue) => (
              <li key={issue.label}>
                <button
                  type="button"
                  onClick={() => jump(issue.sectionId)}
                  className="text-left text-xs text-destructive underline-offset-2 hover:underline"
                >
                  {issue.label}
                </button>
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <div className="flex items-center gap-2 rounded-lg border border-success/30 bg-success/5 p-3 text-sm text-success">
          <CheckCircleIcon className="size-4" />
          No blocking issues detected. Ready to deploy.
        </div>
      )}
    </div>
  )
}
