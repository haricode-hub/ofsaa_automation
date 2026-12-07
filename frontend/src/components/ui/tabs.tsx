'use client'

import * as React from 'react'
import { cn } from '@/lib/utils'

interface TabsContextValue {
  value: string
  onValueChange?: (value: string) => void
}

const TabsContext = React.createContext<TabsContextValue | null>(null)

function useTabs() {
  const ctx = React.useContext(TabsContext)
  if (!ctx) throw new Error('Tabs components must be used within <Tabs>')
  return ctx
}

interface TabsProps extends React.HTMLAttributes<HTMLDivElement> {
  value: string
  onValueChange?: (value: string) => void
}

export function Tabs({ value, onValueChange, className, ...props }: TabsProps) {
  return (
    <TabsContext.Provider value={{ value, onValueChange }}>
      <div className={cn('flex flex-col gap-3', className)} {...props} />
    </TabsContext.Provider>
  )
}

type Variant = 'default' | 'line'

interface TabsListProps extends React.HTMLAttributes<HTMLDivElement> {
  variant?: Variant
}

export function TabsList({ variant = 'default', className, ...props }: TabsListProps) {
  return (
    <div
      role="tablist"
      className={cn(
        'flex items-center justify-center gap-1',
        variant === 'default'
          ? 'rounded-lg bg-muted p-1'
          : 'border-b border-border bg-transparent',
        className
      )}
      {...props}
    />
  )
}

interface TabsTriggerProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  value: string
  variant?: Variant
}

export function TabsTrigger({
  value,
  variant = 'default',
  className,
  ...props
}: TabsTriggerProps) {
  const { value: active, onValueChange } = useTabs()
  const isActive = active === value

  return (
    <button
      role="tab"
      type="button"
      data-state={isActive ? 'active' : 'inactive'}
      aria-selected={isActive}
      onClick={() => onValueChange?.(value)}
      className={cn(
        'inline-flex flex-1 items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium whitespace-nowrap transition-all outline-none',
        'focus-visible:ring-3 focus-visible:ring-ring/50 disabled:pointer-events-none disabled:opacity-50',
        variant === 'default'
          ? isActive
            ? 'bg-background text-foreground shadow-sm'
            : 'text-muted-foreground hover:text-foreground'
          : isActive
            ? 'rounded-none border-b-2 border-primary text-foreground'
            : 'rounded-none border-b-2 border-transparent text-muted-foreground hover:text-foreground',
        className
      )}
      {...props}
    />
  )
}

interface TabsContentProps extends React.HTMLAttributes<HTMLDivElement> {
  value: string
}

export function TabsContent({ value, className, ...props }: TabsContentProps) {
  const { value: active } = useTabs()
  if (active !== value) return null

  return (
    <div
      role="tabpanel"
      className={cn('outline-none', className)}
      {...props}
    />
  )
}
