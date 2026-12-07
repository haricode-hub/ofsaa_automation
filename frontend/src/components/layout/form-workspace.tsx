'use client'

import * as React from 'react'
import { SectionChevron } from '@/components/ui/section-chevron'
import { SectionNav, NavSection } from '@/components/layout/section-nav'
import { StickyActionBar, ActionStatusTone } from '@/components/ui/sticky-action-bar'

interface FormWorkspaceProps {
  sections: NavSection[]
  statusText: string
  statusTone?: ActionStatusTone
  action: React.ReactNode
  reset?: React.ReactNode
  children: React.ReactNode
}

export function FormWorkspace({
  sections,
  statusText,
  statusTone,
  action,
  reset,
  children,
}: FormWorkspaceProps) {
  return (
    <div className="w-full lg:grid lg:grid-cols-[210px_minmax(0,1fr)] lg:gap-8">
      {/* Desktop section nav */}
      <aside className="hidden lg:block">
        <div className="sticky top-24 max-h-[calc(100vh-7rem)] overflow-y-auto pr-2">
          <SectionNav sections={sections} />
        </div>
      </aside>

      <div className="min-w-0">
        {/* Mobile contents */}
        <details className="group mb-4 rounded-lg border border-border bg-card/40 p-3 lg:hidden">
          <summary className="flex cursor-pointer list-none items-center justify-between gap-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground [&::-webkit-details-marker]:hidden">
            Contents
            <SectionChevron />
          </summary>
          <div className="mt-3">
            <SectionNav sections={sections} />
          </div>
        </details>

        <div className="w-full">{children}</div>

        <StickyActionBar
          statusText={statusText}
          statusTone={statusTone}
          action={action}
          reset={reset}
        />
      </div>
    </div>
  )
}
