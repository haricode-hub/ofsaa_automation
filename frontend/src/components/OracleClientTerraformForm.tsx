'use client'

import { useState } from 'react'
import { useRouter } from 'next/navigation'
import { motion } from 'framer-motion'
import { getApiUrl } from '@/lib/api'
import {
  ServerIcon,
  UserIcon,
  KeyIcon,
  CheckCircleIcon,
  ExclamationCircleIcon,
  ArrowPathIcon,
  CloudIcon
} from '@heroicons/react/24/outline'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Field } from '@/components/ui/field'
import { cn } from '@/lib/utils'

interface OracleClientTerraformData {
  host: string
  username: string
  password: string
  target_host_ip: string
}

export function OracleClientTerraformForm() {
  const router = useRouter()
  const [formData, setFormData] = useState<OracleClientTerraformData>({
    host: '',
    username: '',
    password: '',
    target_host_ip: ''
  })
  const [isLoading, setIsLoading] = useState(false)
  const [status, setStatus] = useState<'idle' | 'success' | 'error'>('idle')

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setIsLoading(true)

    try {
      const response = await fetch(`${getApiUrl()}/api/installation/oracle-client-terraform`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          host: formData.host,
          username: formData.username,
          password: formData.password,
          target_host_ip: formData.target_host_ip
        })
      })

      if (!response.ok) {
        throw new Error(`HTTP error! status: ${response.status}`)
      }

      const result = await response.json()
      console.log('Oracle Client Terraform installation started:', result)

      router.push(`/logs/${result.task_id}`)

    } catch (error) {
      console.error('Oracle Client Terraform installation failed:', error)
      setStatus('error')
      setIsLoading(false)

      setTimeout(() => {
        setStatus('idle')
      }, 5000)
    }
  }

  const handleInputChange = (field: keyof OracleClientTerraformData) => (
    e: React.ChangeEvent<HTMLInputElement>
  ) => {
    setFormData(prev => ({ ...prev, [field]: e.target.value }))
  }

  const getButtonText = () => {
    if (isLoading) return 'Deploying Oracle Client...'
    if (status === 'success') return 'Deployment Complete'
    if (status === 'error') return 'Deployment Failed'
    return 'Deploy Oracle Client with Terraform'
  }

  const getButtonIcon = () => {
    if (isLoading) return <ArrowPathIcon className="size-4 animate-spin" />
    if (status === 'success') return <CheckCircleIcon className="size-4" />
    if (status === 'error') return <ExclamationCircleIcon className="size-4" />
    return <CloudIcon className="size-4" />
  }

  return (
    <div className="mx-auto w-full max-w-md">
      <form onSubmit={handleSubmit} className="space-y-6">
        {/* Header */}
        <motion.div
          initial={{ opacity: 0, y: -10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4 }}
          className="mb-8 space-y-2 text-center"
        >
          <div className="mb-3 inline-flex size-12 items-center justify-center rounded-xl bg-primary/15">
            <CloudIcon className="size-6 text-primary" />
          </div>
          <h2 className="text-xl font-bold text-foreground">Oracle Client Terraform</h2>
          <p className="text-sm text-muted-foreground">Deploy Oracle Client using Infrastructure as Code</p>
        </motion.div>

        {/* Form Fields */}
        <motion.div
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.1 }}
          className="space-y-4"
        >
          <Field
            label="Control Server Host"
            htmlFor="terraform-host"
            icon={<ServerIcon className="size-3" />}
            description="Server where Terraform will run"
          >
            <Input
              id="terraform-host"
              type="text"
              value={formData.host}
              onChange={handleInputChange('host')}
              placeholder="192.168.1.100"
              required
            />
          </Field>

          <Field
            label="Username"
            htmlFor="terraform-username"
            icon={<UserIcon className="size-3" />}
          >
            <Input
              id="terraform-username"
              type="text"
              value={formData.username}
              onChange={handleInputChange('username')}
              placeholder="root"
              required
            />
          </Field>

          <Field
            label="Password"
            htmlFor="terraform-password"
            icon={<KeyIcon className="size-3" />}
          >
            <Input
              id="terraform-password"
              type="password"
              value={formData.password}
              onChange={handleInputChange('password')}
              placeholder="••••••••••••"
              required
            />
          </Field>

          <Field
            label="Target Host IP"
            htmlFor="terraform-target"
            icon={<ServerIcon className="size-3" />}
            description="IP where Oracle Client will be installed"
          >
            <Input
              id="terraform-target"
              type="text"
              value={formData.target_host_ip}
              onChange={handleInputChange('target_host_ip')}
              placeholder="192.168.1.101"
              required
            />
          </Field>
        </motion.div>

        {/* Installation Info */}
        <motion.div
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.3 }}
          className="rounded-lg border border-primary/20 bg-primary/5 p-4"
        >
          <h4 className="mb-2 text-sm font-semibold text-primary">Terraform Deployment</h4>
          <ul className="space-y-1 text-xs text-muted-foreground">
            <li>• Clones Oracle client terraform repository</li>
            <li>• Updates terraform.tfvars with target host IP</li>
            <li>• Executes terraform apply --auto-approve</li>
            <li>• Deploys Oracle 19c client to target host</li>
          </ul>
        </motion.div>

        {/* Submit Button */}
        <motion.div
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.4 }}
        >
          <Button
            type="submit"
            size="lg"
            disabled={isLoading}
            variant={status === 'error' ? 'destructive' : 'default'}
            className={cn(
              'h-11 w-full gap-2 text-sm uppercase tracking-wider',
              status === 'success' && 'bg-success text-white hover:bg-success/90'
            )}
          >
            {getButtonIcon()}
            <span>{getButtonText()}</span>
          </Button>
        </motion.div>
      </form>
    </div>
  )
}
