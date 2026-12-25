// Pointer-based signature canvas and signature-image encoding component.
import { useEffect, useRef, useState, type ChangeEvent, type PointerEvent } from 'react'

interface SignaturePadProps {
  onCancel: () => void
  onSave: (dataUri: string) => void
}

type Mode = 'draw' | 'type' | 'upload'

export function SignaturePad({ onCancel, onSave }: SignaturePadProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const typeCanvasRef = useRef<HTMLCanvasElement>(null)
  const drawingRef = useRef(false)
  const [mode, setMode] = useState<Mode>('draw')
  const [hasInk, setHasInk] = useState(false)
  const [typedName, setTypedName] = useState('')
  const [uploadedPreview, setUploadedPreview] = useState('')

  useEffect(() => {
    const canvas = canvasRef.current
    const context = canvas?.getContext('2d')
    if (!canvas || !context) return
    const ratio = window.devicePixelRatio || 1
    const width = canvas.clientWidth
    const height = canvas.clientHeight
    canvas.width = width * ratio
    canvas.height = height * ratio
    context.setTransform(ratio, 0, 0, ratio, 0, 0)
    context.lineWidth = 2.4
    context.lineCap = 'round'
    context.lineJoin = 'round'
    context.strokeStyle = '#172d4a'
  }, [mode])

  useEffect(() => {
    const canvas = typeCanvasRef.current
    if (!canvas) return
    const context = canvas.getContext('2d')
    if (!context) return
    canvas.width = 900
    canvas.height = 260
    context.clearRect(0, 0, canvas.width, canvas.height)
    context.fillStyle = '#172d4a'
    context.textAlign = 'center'
    context.textBaseline = 'middle'
    context.font = 'italic 96px "Segoe Script", "Brush Script MT", cursive'
    context.fillText(typedName, canvas.width / 2, canvas.height / 2)
  }, [typedName, mode])

  function point(event: PointerEvent<HTMLCanvasElement>) {
    const bounds = event.currentTarget.getBoundingClientRect()
    return { x: event.clientX - bounds.left, y: event.clientY - bounds.top }
  }

  function start(event: PointerEvent<HTMLCanvasElement>) {
    event.currentTarget.setPointerCapture(event.pointerId)
    const context = event.currentTarget.getContext('2d')
    const { x, y } = point(event)
    context?.beginPath()
    context?.moveTo(x, y)
    drawingRef.current = true
  }

  function draw(event: PointerEvent<HTMLCanvasElement>) {
    if (!drawingRef.current) return
    const context = event.currentTarget.getContext('2d')
    const { x, y } = point(event)
    context?.lineTo(x, y)
    context?.stroke()
    setHasInk(true)
  }

  function stop() { drawingRef.current = false }

  function clear() {
    const canvas = canvasRef.current
    const context = canvas?.getContext('2d')
    if (canvas && context) context.clearRect(0, 0, canvas.width, canvas.height)
    setHasInk(false)
  }

  async function upload(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0]
    if (!file) return
    if (!['image/png', 'image/jpeg'].includes(file.type)) return
    const bitmap = await createImageBitmap(file)
    const scale = Math.min(1, 1200 / Math.max(bitmap.width, bitmap.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    const context = canvas.getContext('2d')
    if (!context) return
    context.clearRect(0, 0, canvas.width, canvas.height)
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    let quality = 0.92
    let dataUri = canvas.toDataURL('image/png')
    while (dataUri.length > 700_000 && quality > 0.45) {
      quality -= 0.1
      dataUri = canvas.toDataURL('image/jpeg', quality)
      if (dataUri.startsWith('data:image/jpeg')) {
        const pngCanvas = document.createElement('canvas')
        pngCanvas.width = canvas.width
        pngCanvas.height = canvas.height
        const pngContext = pngCanvas.getContext('2d')
        if (pngContext) {
          pngContext.fillStyle = '#fff'
          pngContext.fillRect(0, 0, pngCanvas.width, pngCanvas.height)
          const jpegImage = new Image()
          jpegImage.src = dataUri
          await jpegImage.decode()
          pngContext.drawImage(jpegImage, 0, 0)
          dataUri = pngCanvas.toDataURL('image/png')
        }
      }
    }
    setUploadedPreview(dataUri)
  }

  function save() {
    if (mode === 'draw' && hasInk) onSave(canvasRef.current?.toDataURL('image/png') ?? '')
    if (mode === 'type' && typedName.trim()) onSave(typeCanvasRef.current?.toDataURL('image/png') ?? '')
    if (mode === 'upload' && uploadedPreview) onSave(uploadedPreview)
  }

  const canSave = mode === 'draw' ? hasInk : mode === 'type' ? Boolean(typedName.trim()) : Boolean(uploadedPreview)

  return (
    <div className="modal-backdrop">
      <section className="modal-card signature-modal" role="dialog" aria-modal="true" aria-labelledby="signature-title">
        <div className="modal-heading">
          <div><p className="eyebrow">YOUR SIGNATURE</p><h2 id="signature-title">Create your signature</h2></div>
          <button className="icon-button" aria-label="Close signature dialog" onClick={onCancel}>×</button>
        </div>
        <div className="signature-tabs" role="tablist">
          {(['draw', 'type', 'upload'] as Mode[]).map((item) => (
            <button key={item} className={mode === item ? 'active' : ''} onClick={() => setMode(item)}>{item[0].toUpperCase() + item.slice(1)}</button>
          ))}
        </div>
        {mode === 'draw' && (
          <div className="signature-canvas-wrap">
            <canvas ref={canvasRef} className="signature-canvas" onPointerDown={start} onPointerMove={draw} onPointerUp={stop} onPointerCancel={stop} onLostPointerCapture={stop} />
            <span className="signature-baseline" />
          </div>
        )}
        {mode === 'type' && (
          <div>
            <input className="text-input" value={typedName} onChange={(event) => setTypedName(event.target.value)} placeholder="Type your full name" />
            <canvas ref={typeCanvasRef} className="typed-signature-canvas" />
          </div>
        )}
        {mode === 'upload' && (
          <div className="signature-upload">
            <input type="file" accept="image/png,image/jpeg" onChange={(event) => void upload(event)} />
            {uploadedPreview && <img src={uploadedPreview} alt="Uploaded signature preview" />}
          </div>
        )}
        <div className="modal-actions">
          {mode === 'draw' && <button className="button button-quiet" onClick={clear}>Clear</button>}
          <span className="action-spacer" />
          <button className="button button-quiet" onClick={onCancel}>Cancel</button>
          <button className="button button-primary" disabled={!canSave} onClick={save}>Use signature</button>
        </div>
      </section>
    </div>
  )
}
