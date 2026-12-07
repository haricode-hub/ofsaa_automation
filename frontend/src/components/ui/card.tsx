import * as React from 'react'
import { cn } from '@/lib/utils'

type Size = 'default' | 'sm'

interface CardProps extends React.HTMLAttributes<HTMLDivElement> {
  size?: Size
}

export function Card({ className, size = 'default', ...props }: CardProps) {
  return (
    <div
      className={cn(
        'flex flex-col rounded-xl bg-card text-card-foreground ring-1 ring-foreground/10',
        size === 'sm' ? 'gap-3 py-3' : 'gap-4 py-4',
        className
      )}
      {...props}
    />
  )
}

export function CardHeader({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return <div className={cn('grid gap-1 px-4', className)} {...props} />
}

export function CardTitle({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn('text-sm font-medium leading-none', className)}
      {...props}
    />
  )
}

export function CardDescription({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn('text-sm text-muted-foreground', className)}
      {...props}
    />
  )
}

export function CardAction({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn('col-start-2 row-span-2 row-start-1 self-start justify-self-end', className)}
      {...props}
    />
  )
}

export function CardContent({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return <div className={cn('px-4', className)} {...props} />
}

export function CardFooter({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn('flex items-center gap-2 px-4', className)}
      {...props}
    />
  )
}
