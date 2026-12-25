// PDF field-placement studio for recipients, routing, and self-signing.
import { useEffect, useMemo, useRef, useState, type FormEvent, type PointerEvent } from 'react'
import { Document, Page, pdfjs } from 'react-pdf'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { api } from '../api/client'
import type { DocumentRecipient, DocumentRecord, FieldType, RecipientDispatchResult, RecipientInput, RoutingMode, SignatureFieldInput } from '../api/types'
import { SignaturePad } from '../components/SignaturePad'

pdfjs.GlobalWorkerOptions.workerSrc = new URL('pdfjs-dist/build/pdf.worker.min.mjs', import.meta.url).toString()

interface DragState { pageNumber: number; startX: number; startY: number; currentX: number; currentY: number }
const recipientColors = ['#315d8e', '#7b4fb3', '#23856d', '#b66a27', '#b24d67']
function clamp(value: number, min: number, max: number) { return Math.max(min, Math.min(max, value)) }

function PreparationPage({ pageNumber, width, fields, recipients, fieldType, onCreate, onRemove }: {
  pageNumber: number
  width: number
  fields: SignatureFieldInput[]
  recipients: DocumentRecipient[]
  fieldType: FieldType
  onCreate: (field: SignatureFieldInput) => void
  onRemove: (index: number) => void
}) {
  const layerRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<DragState | null>(null)
  const [preview, setPreview] = useState<DragState | null>(null)
  const pageFields = fields.map((field, index) => ({ field, index })).filter(({ field }) => field.page_number === pageNumber)
  function getPoint(event: PointerEvent<HTMLDivElement>) {
    // Store pointer coordinates as page-relative values so fields survive resize and zoom changes.
    const bounds = event.currentTarget.getBoundingClientRect()
    return { x: clamp((event.clientX - bounds.left) / bounds.width, 0, 1), y: clamp((event.clientY - bounds.top) / bounds.height, 0, 1) }
  }
  function start(event: PointerEvent<HTMLDivElement>) {
    if ((event.target as HTMLElement).closest('[data-field]')) return
    event.currentTarget.setPointerCapture(event.pointerId)
    const point = getPoint(event)
    const next = { pageNumber, startX: point.x, startY: point.y, currentX: point.x, currentY: point.y }
    dragRef.current = next; setPreview(next)
  }
  function move(event: PointerEvent<HTMLDivElement>) {
    if (!dragRef.current) return
    const point = getPoint(event)
    dragRef.current = { ...dragRef.current, currentX: point.x, currentY: point.y }
    setPreview(dragRef.current)
  }
  function finish() {
    const drag = dragRef.current
    dragRef.current = null; setPreview(null)
    if (!drag) return
    const bounds = layerRef.current?.getBoundingClientRect()
    if (!bounds) return
    const enough = Math.abs(drag.currentX - drag.startX) * bounds.width > 8 || Math.abs(drag.currentY - drag.startY) * bounds.height > 8
    const widthNorm = enough ? clamp(Math.abs(drag.currentX - drag.startX), 0.14, 0.55) : 0.28
    const heightNorm = enough ? clamp(Math.abs(drag.currentY - drag.startY), 0.045, 0.2) : 0.075
    const x = enough ? Math.min(drag.startX, drag.currentX) : drag.startX - widthNorm / 2
    const y = enough ? Math.min(drag.startY, drag.currentY) : drag.startY - heightNorm / 2
    onCreate({ page_number: pageNumber, x_norm: clamp(x, 0, 1-widthNorm), y_norm: clamp(y, 0, 1-heightNorm), width_norm: widthNorm, height_norm: heightNorm, label: fieldType, required: true, field_type: fieldType })
  }
  function recipientColor(recipientId?: string | null) {
    const index = recipients.findIndex((recipient) => recipient.id === recipientId)
    return index >= 0 ? recipientColors[index % recipientColors.length] : undefined
  }
  return (
    <div className="pdf-page-wrap">
      <div className="pdf-page-layer" ref={layerRef} onPointerDown={start} onPointerMove={move} onPointerUp={finish} onPointerCancel={finish} style={{ width }}>
        <Page pageNumber={pageNumber} width={width} renderTextLayer={false} renderAnnotationLayer={false} />
        <div className="field-overlay">
          {pageFields.map(({ field, index }) => (
            <div className="signature-field" data-field key={`${field.page_number}-${index}`} style={{ left: `${field.x_norm*100}%`, top: `${field.y_norm*100}%`, width: `${field.width_norm*100}%`, height: `${field.height_norm*100}%`, borderColor: recipientColor(field.recipient_id), color: recipientColor(field.recipient_id) }}>
              <span>{field.label}</span><button type="button" aria-label="Remove signature field" onPointerDown={(event) => event.stopPropagation()} onClick={() => onRemove(index)}>×</button>
            </div>
          ))}
          {preview && <div className="signature-field signature-field-preview" style={{ left: `${Math.min(preview.startX,preview.currentX)*100}%`, top: `${Math.min(preview.startY,preview.currentY)*100}%`, width: `${Math.abs(preview.currentX-preview.startX)*100}%`, height: `${Math.abs(preview.currentY-preview.startY)*100}%` }}><span>Signature</span></div>}
        </div>
      </div>
      <span className="pdf-page-number">Page {pageNumber}</span>
    </div>
  )
}

export function PrepareDocument() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const viewerRef = useRef<HTMLDivElement>(null)
  const [viewerWidth, setViewerWidth] = useState(720)
  const [document, setDocument] = useState<DocumentRecord | null>(null)
  const [pdfUrl, setPdfUrl] = useState('')
  const [fields, setFields] = useState<SignatureFieldInput[]>([])
  const [recipients, setRecipients] = useState<DocumentRecipient[]>([])
  const [routingMode, setRoutingMode] = useState<RoutingMode>('PARALLEL')
  const [mode, setMode] = useState<'others'|'myself'>('others')
  const [activeRecipientId, setActiveRecipientId] = useState('')
  const [recipientDraft, setRecipientDraft] = useState<RecipientInput[]>([{ name: '', email: '', signing_order: 1 }])
  const [pageCount, setPageCount] = useState(0)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [dispatched, setDispatched] = useState<RecipientDispatchResult[]>([])
  const [signaturePadField, setSignaturePadField] = useState<string | null>(null)
  const [signatures, setSignatures] = useState<Record<string,string>>({})
  const [fieldType, setFieldType] = useState<FieldType>('SIGNATURE')

  useEffect(() => {
    const element = viewerRef.current
    if (!element) return
    const observer = new ResizeObserver(([entry]) => setViewerWidth(Math.max(180, Math.min(720, entry.contentRect.width-32))))
    observer.observe(element); return () => observer.disconnect()
  }, [])

  useEffect(() => {
    let active = true
    let objectUrl = ''
    Promise.all([api.getDocument(id), api.getFields(id), api.getRecipients(id), api.getDocumentPdf(id, 'original')])
      .then(([doc, currentFields, currentRecipients, pdf]) => {
        if (!active) return
        setDocument(doc); setRoutingMode(doc.routing_mode)
        setFields(currentFields.map(({recipient_id,page_number,x_norm,y_norm,width_norm,height_norm,label,required}) => ({recipient_id: recipient_id ?? null,page_number,x_norm,y_norm,width_norm,height_norm,label,required})))
        setRecipients(currentRecipients)
        setRecipientDraft(currentRecipients.length ? currentRecipients.map((recipient) => ({name:recipient.name,email:recipient.email,signing_order:recipient.signing_order})) : [{name:'',email:'',signing_order:1}])
        setActiveRecipientId(currentRecipients[0]?.id ?? '')
        objectUrl = URL.createObjectURL(pdf); setPdfUrl(objectUrl)
      })
      .catch((reason) => setError(reason instanceof Error ? reason.message : 'Could not load document'))
      .finally(() => { if (active) setLoading(false) })
    return () => { active=false; if(objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [id])

  const requiredCount = useMemo(() => fields.filter((field) => field.required).length, [fields])

  function removeField(index: number) { setFields((current) => current.filter((_, i) => i !== index)) }

  async function saveRecipients(event: FormEvent) {
    event.preventDefault()
    if (mode !== 'others') return
    setBusy(true); setError('')
    try {
      const normalized = recipientDraft.map((recipient,index) => ({...recipient,name:recipient.name.trim(),email:recipient.email.trim(),signing_order:routingMode==='SEQUENTIAL'?index+1:1}))
      const saved = await api.saveRecipients(id,routingMode,normalized)
      setRecipients(saved); setActiveRecipientId(saved[0]?.id ?? '')
      setRecipientDraft(saved.map((recipient)=>({name:recipient.name,email:recipient.email,signing_order:recipient.signing_order})))
    } catch(reason) { setError(reason instanceof Error ? reason.message : 'Could not save recipients') } finally { setBusy(false) }
  }

  async function saveAndSend() {
    setBusy(true); setError('')
    try {
      if (!fields.length) throw new Error('Add at least one signature field.')
      if (mode==='others' && recipients.length) {
        if (routingMode==='SEQUENTIAL' && recipients.some((recipient,index)=>recipient.signing_order!==index+1)) throw new Error('Sequential recipient orders must be 1..N.')
        await api.saveFields(id, fields)
      }
      if (mode==='others') setDispatched((await api.sendRecipients(id)).dispatched_recipients)
      else {
        const savedFields = await api.saveFields(id, fields)
        const entries = Object.entries(signatures)
          .map(([index, signature_image_base64]) => ({ field_id: savedFields[Number(index)]?.id, signature_image_base64 }))
          .filter((entry): entry is { field_id: string; signature_image_base64: string } => Boolean(entry.field_id))
        if (!entries.length) throw new Error('Complete at least one signature field.')
        await api.selfSignDocument(id, entries)
        setDocument((current)=>current ? {...current,status:'SIGNED',is_self_signed:true} : current)
      }
    } catch(reason) { setError(reason instanceof Error ? reason.message : 'Could not complete request') } finally { setBusy(false) }
  }

  async function saveFieldsOnly() {
    setBusy(true); setError('')
    try { const saved=await api.saveFields(id,fields); setFields(saved.map(({recipient_id,page_number,x_norm,y_norm,width_norm,height_norm,label,required})=>({recipient_id:recipient_id??null,page_number,x_norm,y_norm,width_norm,height_norm,label,required}))) } catch(reason) { setError(reason instanceof Error ? reason.message : 'Could not save fields') } finally { setBusy(false) }
  }

  if (loading) return <div className="loading-state centered"><span className="spinner"/>Loading document…</div>
  if (!document) return <div className="page-error"><p role="alert">{error}</p><Link to="/dashboard">Back</Link></div>

  return (
    <div className="studio-page">
      <header className="studio-topbar">
        <Link className="back-link" to="/dashboard">← Documents</Link>
        <div className="studio-document-title"><strong>{document.title}</strong><span className="status-badge status-draft"><i/>Draft</span></div>
        <div className="studio-actions"><button className="button button-secondary button-small" onClick={()=>void saveFieldsOnly()} disabled={busy}>Save fields</button><button className="button button-quiet button-small" onClick={()=>navigate('/dashboard')}>Exit</button></div>
      </header>
      <div className="studio-layout">
        <section className="studio-viewer" ref={viewerRef}>
          <div className="viewer-intro"><div><p className="eyebrow">FIELD PREPARATION</p><h1>Place signature fields</h1><p className="muted">Click or drag on the PDF. Fields scale with the page.</p></div><span className="field-count">{fields.length} fields</span></div>
          {error && <div className="inline-error" role="alert">{error}</div>}
          <div className="pdf-pages">
            {pdfUrl && <Document file={pdfUrl} onLoadSuccess={({numPages})=>setPageCount(numPages)} onLoadError={(reason)=>setError(reason.message)}>
              {Array.from({length:pageCount},(_,index)=><PreparationPage key={index+1} pageNumber={index+1} width={viewerWidth} fields={fields} recipients={recipients} fieldType={fieldType} onCreate={(field)=>{
                const assigned={...field,recipient_id:mode==='others'?(activeRecipientId||null):null}
                setFields((current)=>[...current,assigned])
              }} onRemove={removeField}/>)}
            </Document>}
          </div>
        </section>
        <aside className="studio-sidebar">
          <div className="studio-mode-toggle"><button className={mode==='others'?'active':''} onClick={()=>setMode('others')}>Send to others</button><button className={mode==='myself'?'active':''} onClick={()=>setMode('myself')}>Sign myself</button></div>
          <div className="sidebar-card form-stack"><label className="field-label">Field type</label><select className="select-input" value={fieldType} onChange={(event)=>setFieldType(event.target.value as FieldType)}>{(['SIGNATURE','INITIALS','DATE_SIGNED','FULL_NAME','EMAIL','TEXT','CHECKBOX'] as FieldType[]).map((type)=><option key={type} value={type}>{type}</option>)}</select></div>
          {mode==='others' ? (
            <form className="sidebar-card form-stack" onSubmit={saveRecipients}>
              <p className="eyebrow">RECIPIENTS</p><h2>Routing</h2>
              <label className="field-label">Routing mode</label><select className="select-input" value={routingMode} onChange={(event)=>setRoutingMode(event.target.value as RoutingMode)}><option value="PARALLEL">Parallel</option><option value="SEQUENTIAL">Sequential</option></select>
              {recipientDraft.map((recipient,index)=>(
                <div className="recipient-editor" key={index}>
                  <div className="recipient-chip" style={{background:recipientColors[index%recipientColors.length]}}>{routingMode==='SEQUENTIAL'?`${index+1}. `:''}{recipient.name||`Recipient ${index+1}`}</div>
                  <input className="text-input" required placeholder="Name" value={recipient.name} onChange={(event)=>setRecipientDraft((current)=>current.map((item,i)=>i===index?{...item,name:event.target.value}:item))}/>
                  <input className="text-input" type="email" required placeholder="Email" value={recipient.email} onChange={(event)=>setRecipientDraft((current)=>current.map((item,i)=>i===index?{...item,email:event.target.value}:item))}/>
                  {routingMode==='SEQUENTIAL' && <div className="recipient-reorder"><button type="button" disabled={index===0} onClick={()=>setRecipientDraft((current)=>{const next=[...current];[next[index-1],next[index]]=[next[index],next[index-1]];return next})}>↑</button><button type="button" disabled={index===recipientDraft.length-1} onClick={()=>setRecipientDraft((current)=>{const next=[...current];[next[index+1],next[index]]=[next[index],next[index+1]];return next})}>↓</button></div>}
                </div>
              ))}
              <button type="button" className="button button-secondary button-full" onClick={()=>setRecipientDraft((current)=>[...current,{name:'',email:'',signing_order:current.length+1}])}>Add recipient</button>
              <button className="button button-primary button-full" disabled={busy}>{busy?'Saving…':'Save recipients'}</button>
              {recipients.length>0 && <div className="recipient-list">{recipients.map((recipient,index)=><button type="button" key={recipient.id} className={`recipient-select ${activeRecipientId===recipient.id?'active':''}`} onClick={()=>setActiveRecipientId(recipient.id)}><i style={{background:recipientColors[index%recipientColors.length]}}/> {recipient.name}<small>{recipient.email}</small></button>)}</div>}
              {recipients.length>0 && <button type="button" className="button button-primary button-full" onClick={()=>void saveAndSend()} disabled={busy}>Save fields & send</button>}
              {dispatched.length>0 && <div className="dispatch-results">{dispatched.map((item)=><div key={item.recipient_id}><strong>{item.recipient_name}</strong><span className={`delivery-${item.delivery_status.toLowerCase()}`}>{item.delivery_status}</span>{item.signing_url && <div className="copy-link-row"><input readOnly value={item.signing_url}/><button type="button" onClick={()=>void navigator.clipboard.writeText(item.signing_url)}>Copy</button></div>}</div>)}</div>}
            </form>
          ) : (
            <div className="sidebar-card form-stack">
              <p className="eyebrow">SELF-SIGN</p><h2>Sign as sender</h2>
              <p className="muted">{fields.length} fields placed · {requiredCount} required</p>
              {fields.map((field,index)=><div className="field-sign-row" key={`${field.page_number}-${index}`}><span>Field {index+1} · Page {field.page_number}</span><button className="button button-secondary button-small" onClick={()=>setSignaturePadField(`${index}`)}>{signatures[String(index)]?'Redo':'Sign'}</button></div>)}
              <button className="button button-primary button-full" disabled={busy || !fields.length} onClick={()=>void saveAndSend()}>{busy?'Signing…':'Apply signatures & download'}</button>
              {document.status==='SIGNED' && document.signed_sha256 && <a className="button button-secondary button-full" href={`/api/docs/${id}/file?version=signed`}>Download signed PDF</a>}
            </div>
          )}
        </aside>
      </div>
      {signaturePadField!==null && <SignaturePad onCancel={()=>setSignaturePadField(null)} onSave={(image)=>{
        const index=Number(signaturePadField)
        setSignatures((current)=>({...current,[String(index)]:image}))
        setFields((current)=>current.map((field,i)=>i===index?{...field}:field))
        setSignaturePadField(null)
      }}/>}
    </div>
  )
}
