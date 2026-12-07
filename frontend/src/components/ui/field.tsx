import * as React from 'react'
import { cn } from '@/lib/utils'
import { Label } from '@/components/ui/label'

export interface FieldProps extends React.HTMLAttributes<HTMLDivElement> {
  label?: React.ReactNode
  htmlFor?: string
  description?: React.ReactNode
  error?: React.ReactNode
  icon?: React.ReactNode
}

export function Field({
  label,
  htmlFor,
  description,
  error,
  icon,
  className,
  children,
  ...props
}: FieldProps) {
  return (
    <div className={cn('space-y-2', className)} {...props}>
      {label && (
        <Label
          htmlFor={htmlFor}
          className="flex items-center gap-2 text-xs font-bold uppercase tracking-wider"
        >
          {icon}
          {label}
        </Label>
      )}
      {children}
      {description && (
        <p className="text-xs text-muted-foreground">{description}</p>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
    </div>
  )
}
