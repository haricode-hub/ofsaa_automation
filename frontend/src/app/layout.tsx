import type { Metadata } from 'next'
import './globals.css'

export const metadata: Metadata = {
  title: 'SensAi - OFSAA FCCM Automation',
  description: 'Installation, upgrade and deployment for Oracle Financial Services',
}

const themeScript = `(function(){try{var t=localStorage.getItem('ofsaa-theme');var d=t==='dark';document.documentElement.classList.toggle('dark',d);document.documentElement.style.colorScheme=d?'dark':'light';}catch(e){}})();`

export default function RootLayout({
  children,
}: {
  children: React.ReactNode
}) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
      </head>
      <body className="antialiased">
        {children}
      </body>
    </html>
  )
}
