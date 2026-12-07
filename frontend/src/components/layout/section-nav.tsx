'use client'

import { useEffect, useState } from 'react'
import { cn } from '@/lib/utils'
import { SectionStatus, sectionStatusDot } from '@/components/ui/form-section'

export interface NavSection {
  id: string
  label: string
  status?: SectionStatus
}

interface SectionNavProps {
  sections: NavSection[]
  className?: string
}

export function SectionNav({ sections, className }: SectionNavProps) {
  const [activeId, setActiveId] = useState<string | undefined>(sections[0]?.id)
  const ids = sections.map((section) => section.id).join(',')

  useEffect(() => {
    if (!ids) return
    const elements = sections
      .map((section) => document.getElementById(section.id))
      .filter((el): el is HTMLElement => Boolean(el))

    if (elements.length === 0) return

    const observer = new IntersectionObserver(
      (entries) => {
        const visible = entries
          .filter((entry) => entry.isIntersecting)
          .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)
        if (visible[0]) setActiveId(visible[0].target.id)
      },
      { rootMargin: '-96px 0px -55% 0px', threshold: 0 }
    )

    elements.forEach((el) => observer.observe(el))
    return () => observer.disconnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ids])

  const scrollTo = (id: string) => {
    const el = document.getElementById(id)
    if (!el) return
    setActiveId(id)

    // Open any collapsed <details> ancestors (and the target itself) so the
    // destination actually has height before we scroll to it.
    const opened: HTMLDetailsElement[] = []
    let node: HTMLElement | null = el
    while (node) {
      if (node instanceof HTMLDetailsElement && !node.open) {
        node.open = true
        opened.push(node)
      }
      node = node.parentElement
    }
    if (el instanceof HTMLDetailsElement && !el.open) {
      el.open = true
      opened.push(el)
    }

    const doScroll = () =>
      el.scrollIntoView({ behavior: 'smooth', block: 'start' })

    if (opened.length > 0) {
      // wait for the details to expand before measuring the scroll position
      requestAnimationFrame(() => requestAnimationFrame(doScroll))
    } else {
      doScroll()
    }
  }

  return (
    <nav aria-label="Form sections" className={cn('text-sm', className)}>
      <div className="mb-2 px-2 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
        Contents
      </div>
      <ul className="space-y-0.5">
        {sections.map((section) => {
          const active = activeId === section.id
          return (
            <li key={section.id}>
              <button
                type="button"
                onClick={() => scrollTo(section.id)}
                className={cn(
                  'flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left transition-colors',
                  active
                    ? 'bg-muted font-medium text-foreground'
                    : 'text-muted-foreground hover:bg-muted/60 hover:text-foreground'
                )}
              >
                <span
                  className={cn(
                    'size-2 shrink-0 rounded-full',
                    sectionStatusDot[section.status ?? 'idle']
                  )}
                />
                <span className="truncate">{section.label}</span>
              </button>
            </li>
          )
        })}
      </ul>
    </nav>
  )
}
