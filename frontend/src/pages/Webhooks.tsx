// Webhook endpoint configuration and delivery-monitoring UI.
import { useEffect, useState, type FormEvent } from 'react'
import { api } from '../api/client'
import type { WebhookEndpoint } from '../api/types'

const events = ['envelope.sent', 'recipient.signed', 'envelope.completed', 'envelope.declined', 'envelope.voided']

export function Webhooks() {
  const [endpoints, setEndpoints] = useState<WebhookEndpoint[]>([])
  const [url, setUrl] = useState('')
  const [secret, setSecret] = useState('')
  const [selectedEvents, setSelectedEvents] = useState<string[]>([events[0]])
  const [error, setError] = useState('')

  async function refresh() { setEndpoints(await api.listWebhooks()) }
  useEffect(() => {
    let cancelled = false
    void api.listWebhooks()
      .then((items) => { if (!cancelled) setEndpoints(items) })
      .catch((reason) => { if (!cancelled) setError(String(reason)) })
    return () => { cancelled = true }
  }, [])
  async function create(event: FormEvent) {
    event.preventDefault()
    try { await api.createWebhook({ url, signing_secret: secret, events: selectedEvents }); setUrl(''); setSecret(''); await refresh() }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not create webhook') }
  }

  return (
    <section>
      <div className="dashboard-heading"><div><p className="eyebrow">INTEGRATIONS</p><h1>Webhooks</h1></div></div>
      {error && <div className="inline-error" role="alert">{error}</div>}
      <form className="panel form-stack" onSubmit={create}>
        <input className="text-input" type="url" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="https://example.com/hook" required />
        <input className="text-input" value={secret} onChange={(event) => setSecret(event.target.value)} placeholder="Signing secret (16+ chars)" required />
        {events.map((item) => <label key={item}><input type="checkbox" checked={selectedEvents.includes(item)} onChange={(event) => setSelectedEvents((current) => event.target.checked ? [...current, item] : current.filter((value) => value !== item))} /> {item}</label>)}
        <button className="button button-primary">Create webhook</button>
      </form>
      <div className="panel document-panel">{endpoints.map((endpoint) => (
        <div className="document-row" key={endpoint.id}><span className="document-main"><strong>{endpoint.url}</strong><span>{endpoint.events.join(', ')}</span></span><button className="button button-danger button-small" onClick={() => void api.deleteWebhook(endpoint.id).then(refresh)}>Delete</button></div>
      ))}</div>
    </section>
  )
}
