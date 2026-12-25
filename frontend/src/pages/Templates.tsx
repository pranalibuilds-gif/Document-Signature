// Template library UI for creating and starting reusable documents.
import { useEffect, useState, type FormEvent } from 'react'
import { api } from '../api/client'
import type { TemplateRecord } from '../api/types'

export function Templates() {
  const [templates, setTemplates] = useState<TemplateRecord[]>([])
  const [selected, setSelected] = useState<TemplateRecord | null>(null)
  const [file, setFile] = useState<File | null>(null)
  const [name, setName] = useState('')
  const [error, setError] = useState('')

  async function refresh() {
    setTemplates(await api.listTemplates())
  }
  useEffect(() => {
    let cancelled = false
    void api.listTemplates()
      .then((items) => { if (!cancelled) setTemplates(items) })
      .catch((reason) => { if (!cancelled) setError(String(reason)) })
    return () => { cancelled = true }
  }, [])

  async function create(event: FormEvent) {
    event.preventDefault()
    if (!file) return
    setError('')
    try {
      await api.createTemplate(file, name || file.name)
      setFile(null); setName(''); await refresh()
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not create template') }
  }

  async function remove(id: string) {
    await api.deleteTemplate(id)
    await refresh()
    setSelected(null)
  }

  return (
    <section>
      <div className="dashboard-heading"><div><p className="eyebrow">REUSABLE AGREEMENTS</p><h1>Templates</h1></div></div>
      {error && <div className="inline-error" role="alert">{error}</div>}
      <form className="panel form-stack" onSubmit={create}>
        <input className="text-input" value={name} onChange={(event) => setName(event.target.value)} placeholder="Template name" />
        <input type="file" accept="application/pdf" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
        <button className="button button-primary">Upload template</button>
      </form>
      <div className="dashboard-grid">
        <section className="panel document-panel">{templates.map((template) => (
          <button className="document-row" key={template.id} onClick={() => void api.getTemplate(template.id).then(setSelected)}>
            <span className="file-icon">PDF</span><span className="document-main"><strong>{template.name}</strong><span>{template.roles.length} roles · {template.fields.length} fields</span></span>
          </button>
        ))}</section>
        <aside className="panel detail-panel">{selected ? <>
          <h2>{selected.name}</h2><p className="muted">{selected.original_filename}</p>
          <p><strong>Roles:</strong> {selected.roles.map((role) => role.role_name).join(', ') || 'None'}</p>
          <button className="button button-danger" onClick={() => void remove(selected.id)}>Delete template</button>
        </> : <p className="muted">Select a template.</p>}</aside>
      </div>
    </section>
  )
}
