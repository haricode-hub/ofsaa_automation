import { clsx, type ClassValue } from 'clsx'

/**
 * Merge conditional class names. Mirrors the shadcn `cn()` helper.
 * Note: tailwind-merge is not installed in this project, so class
 * conflicts resolve by CSS source order rather than last-wins.
 */
export function cn(...inputs: ClassValue[]) {
  return clsx(inputs)
}
