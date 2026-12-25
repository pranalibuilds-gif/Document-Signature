// Campaign UI for uploading recipient CSV data and sending documents in bulk.
import { useEffect, useState } from 'react'
import { api } from '../api/client'
import type { BulkSendBatch, TemplateRecord } from '../api/types'

export function BulkSend() {
  const [templates, setTemplates] = useState<TemplateRecord[]>([])
  const [templateId, setTemplateId] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [batches, setBatches] = useState<BulkSendBatch[]>([])
  const [error, setError] = useState('')

  async function refresh() {
    setTemplates(await api.listTemplates())
    setBatches(await api.listBulkBatches())
  }
  useEffect(() => {
    let cancelled = false
    void Promise.all([api.listTemplates(), api.listBulkBatches()])
      .then(([templateItems, batchItems]) => {
        if (cancelled) return
        setTemplates(templateItems)
        setBatches(batchItems)
      })
      .catch((reason) => { if (!cancelled) setError(String(reason)) })
    return () => { cancelled = true }
  }, [])

  async function dispatch() {
    if (!templateId || !file) return
    setError('')
    try { await api.createBulkSend(templateId, file); await refresh() }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not dispatch CSV') }
  }

  return (
    <section>
      <div className="dashboard-heading"><div><p className="eyebrow">CSV WORKFLOW</p><h1>Bulk Send</h1></div></div>
      {error && <div className="inline-error" role="alert">{error}</div>}
      <div className="panel form-stack">
        <select className="select-input" value={templateId} onChange={(event) => setTemplateId(event.target.value)}><option value="">Select template</option>{templates.map((template) => <option key={template.id} value={template.id}>{template.name}</option>)}</select>
        {templateId && templates.find((template) => template.id === templateId)?.roles.map((role) => <p className="muted small-copy" key={role.id}>Required: {role.role_name.replaceAll(' ', '_').toLowerCase()}_name, {role.role_name.replaceAll(' ', '_').toLowerCase()}_email</p>)}
        <input type="file" accept=".csv,text/csv" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
        <button className="button button-primary" disabled={!templateId || !file} onClick={() => void dispatch()}>Dispatch batch</button>
      </div>
      <div className="panel document-panel">{batches.map((batch) => <div className="document-row" key={batch.id}><span className="document-main"><strong>{batch.status}</strong><span>{batch.succeeded_rows} succeeded · {batch.failed_rows} failed</span></span></div>)}</div>
    </section>
  )
}
