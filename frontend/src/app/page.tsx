'use client'

import { useState } from 'react'
import { ShieldCheckIcon } from '@heroicons/react/24/outline'
import { BackgroundMatrix } from '@/components/BackgroundMatrix'
import { InstallationForm } from '@/components/InstallationForm'
import { DeploymentForm } from '@/components/DeploymentForm'
import { UpgradeForm } from '@/components/UpgradeForm'
import { Badge } from '@/components/ui/badge'
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs'
import { ThemeToggle } from '@/components/theme-toggle'

const TABS = [
  { id: 'installation', label: 'Installation' },
  { id: 'upgrade', label: 'Upgrade' },
  { id: 'deployment', label: 'Deployment' },
] as const

type TabId = (typeof TABS)[number]['id']

export default function HomePage() {
  const [activeTab, setActiveTab] = useState<TabId>('installation')

  return (
    <div className="relative min-h-screen bg-background text-foreground">
      <BackgroundMatrix />

      {/* Ambient purple glow */}
      <div
        aria-hidden
        className="pointer-events-none fixed inset-0 z-0 bg-[radial-gradient(60%_50%_at_50%_0%,oklch(0.606_0.25_292.717_/_0.18),transparent_70%)]"
      />

      {/* Full-width page frame: content column + decorative vertical lines */}
      <div className="page-frame relative z-10 mx-auto min-h-screen w-full max-w-[1800px] px-6 lg:px-10">
        <Tabs value={activeTab} onValueChange={(value) => setActiveTab(value as TabId)} className="gap-0">
          {/* Sticky top bar */}
          <header className="sticky top-0 z-30 -mx-6 mb-6 border-b border-border bg-background/85 px-6 py-3 backdrop-blur lg:-mx-10 lg:px-10">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <span className="text-xl font-black tracking-tighter">SensAi</span>
                <Badge
                  variant="outline"
                  className="hidden gap-1.5 border-primary/30 bg-primary/10 text-primary sm:inline-flex"
                >
                  <span className="size-1.5 animate-pulse rounded-full bg-primary" />
                  Secure
                </Badge>
              </div>

              <div className="flex items-center gap-2">
                <TabsList className="w-full max-w-[320px]">
                  {TABS.map((tab) => (
                    <TabsTrigger key={tab.id} value={tab.id}>
                      {tab.label}
                    </TabsTrigger>
                  ))}
                </TabsList>
                <ThemeToggle />
              </div>
            </div>
          </header>

          <main className="pb-16">
            <div className="mb-6">
              <h1 className="text-2xl font-black tracking-tight md:text-3xl">
                OFSAA FCCM Installation
              </h1>
              <p className="mt-1 text-sm text-muted-foreground">
                Configure the target environment, select modules, review, and deploy.
              </p>
            </div>

            <TabsContent value="installation">
              <InstallationForm />
            </TabsContent>
            <TabsContent value="upgrade">
              <UpgradeForm />
            </TabsContent>
            <TabsContent value="deployment">
              <DeploymentForm />
            </TabsContent>
          </main>
        </Tabs>

        {/* Footer */}
        <footer className="flex items-center justify-center gap-2 border-t border-border py-8 text-xs text-muted-foreground">
          <ShieldCheckIcon className="size-4 text-primary" />
          <span className="font-mono tracking-wider">SECURE CONNECTION</span>
        </footer>
      </div>
    </div>
  )
}
