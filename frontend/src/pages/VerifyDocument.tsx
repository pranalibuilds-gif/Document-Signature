// Public document-verification page for uploaded PDF hashes.
import { useState } from 'react'
import { api } from '../api/client'
import type { VerifyResponse } from '../api/types'

export function VerifyDocument() {
  const [hash, setHash] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [result, setResult] = useState<VerifyResponse | null>(null)
  const [error, setError] = useState('')

  async function verifyHash() {
    setError('')
    try { setResult(await api.verifyHash(hash.trim())) }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not verify hash') }
  }
  async function verifyFile() {
    if (!file) return
    setError('')
    try { setResult(await api.verifyFile(file)) }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not verify PDF') }
  }

  return (
    <main className="guest-page"><div className="guest-content">
      <section className="guest-heading"><div><p className="eyebrow">PUBLIC INTEGRITY CHECK</p><h1>Verify a document</h1><p className="muted">SHA-256 matching is not legal identity verification or PAdES validation.</p></div></section>
      <div className="panel form-stack">
        <label className="field-label" htmlFor="verify-hash">SHA-256 hash</label>
        <input id="verify-hash" className="text-input" value={hash} onChange={(event) => setHash(event.target.value)} placeholder="64-character hexadecimal digest" />
        <button className="button button-primary" onClick={() => void verifyHash()} disabled={hash.length !== 64}>Verify hash</button>
        <hr />
        <input type="file" accept="application/pdf" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
        <button className="button button-secondary" onClick={() => void verifyFile()} disabled={!file}>Verify PDF</button>
      </div>
      {error && <div className="inline-error" role="alert">{error}</div>}
      {result && <div className="panel detail-panel"><h2>{result.matched ? 'Match found' : 'No match'}</h2><p>{result.match_type}</p>{result.status && <p>Status: {result.status}</p>}<p className="muted">{result.verification_note}</p></div>}
    </div></main>
  )
}
