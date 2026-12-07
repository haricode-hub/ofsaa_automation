import { ChevronDownIcon } from '@heroicons/react/24/outline'
import { cn } from '@/lib/utils'

export function SectionChevron({ className }: { className?: string }) {
  return (
    <ChevronDownIcon
      aria-hidden="true"
      className={cn(
        'size-4 shrink-0 text-muted-foreground transition-transform group-open:rotate-180',
        className
      )}
    />
  )
}
