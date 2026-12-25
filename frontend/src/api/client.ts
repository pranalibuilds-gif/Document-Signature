// Central HTTP client for authenticated and guest API calls.
import type {
  AuditEvent,
  BulkSendBatch,
  DocumentRecipient,
  DocumentRecord,
  DocumentStatus,
  GuestDocument,
  RecipientDispatchResult,
  RecipientInput,
  ReminderResponse,
  RoutingMode,
  SelfSignResponse,
  SendDocumentResponse,
  SignatureField,
  SignatureFieldInput,
  TokenResponse,
  User,
  VoidDocumentResponse,
  TemplateRecord,
  TemplateRole,
  TemplateField,
  WebhookEndpoint,
  WebhookDelivery,
  VerifyResponse,
  RichFieldSubmission,
} from './types'

const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? '/api').replace(/\/$/, '')
const TOKEN_KEY = 'document-signature.access-token'

export class ApiError extends Error {
  readonly status: number

  constructor(
    message: string,
    status: number,
  ) {
    super(message)
    this.status = status
    this.name = 'ApiError'
  }
}

export function getStoredToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function storeToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token)
  } else {
    localStorage.removeItem(TOKEN_KEY)
  }
}

function getErrorMessage(body: unknown, fallback: string): string {
  if (typeof body === 'object' && body !== null && 'detail' in body) {
    const detail = body.detail
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) {
      return detail
        .map((item) =>
          typeof item === 'object' && item !== null && 'msg' in item
            ? String(item.msg)
            : String(item),
        )
        .join('; ')
    }
  }
  return fallback
}

async function requestAt<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  const token = getStoredToken()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  const response = await fetch(url, { ...init, headers })
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    throw new ApiError(
      getErrorMessage(body, `Request failed (${response.status})`),
      response.status,
    )
  }
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

async function guestRequestAt<T>(
  path: string,
  token: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers)
  headers.set('X-Signing-Token', token)
  if (init.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  const response = await fetch(`${API_BASE}${path}`, { ...init, headers })
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    throw new ApiError(
      getErrorMessage(body, `Request failed (${response.status})`),
      response.status,
    )
  }
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

async function guestBlob(path: string, token: string): Promise<Blob> {
  const response = await fetch(`${API_BASE}${path}`, {
    headers: { 'X-Signing-Token': token },
  })
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    throw new ApiError(
      getErrorMessage(body, `Could not load PDF (${response.status})`),
      response.status,
    )
  }
  return response.blob()
}

function apiRequest<T>(path: string, init?: RequestInit): Promise<T> {
  return requestAt<T>(`${API_BASE}${path}`, init)
}

async function apiBlob(path: string): Promise<Blob> {
  const headers = new Headers()
  const token = getStoredToken()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const response = await fetch(`${API_BASE}${path}`, { headers })
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    throw new ApiError(
      getErrorMessage(body, `Could not load PDF (${response.status})`),
      response.status,
    )
  }
  return response.blob()
}

export const api = {
  register: (payload: { name: string; email: string; password: string }) =>
    apiRequest<User>('/auth/register', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  login: (payload: { email: string; password: string }) =>
    apiRequest<TokenResponse>('/auth/login', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  me: () => apiRequest<User>('/auth/me'),

  listDocuments: (status?: string) =>
    apiRequest<DocumentRecord[]>(
      `/docs${status ? `?status=${encodeURIComponent(status)}` : ''}`,
    ),

  getDocument: (id: string) =>
    apiRequest<DocumentRecord>(`/docs/${encodeURIComponent(id)}`),

  uploadDocument: (file: File, title: string) => {
    const formData = new FormData()
    formData.append('file', file)
    if (title.trim()) formData.append('title', title.trim())
    return apiRequest<DocumentRecord>('/docs/upload', {
      method: 'POST',
      body: formData,
    })
  },

  getDocumentPdf: (id: string, version: 'original' | 'signed' = 'original') =>
    apiBlob(`/docs/${encodeURIComponent(id)}/file?version=${version}`),

  getAudit: (id: string) =>
    apiRequest<AuditEvent[]>(`/audit/${encodeURIComponent(id)}`),

  getFields: (id: string) =>
    apiRequest<SignatureField[]>(`/docs/${encodeURIComponent(id)}/fields`),

  saveFields: (id: string, fields: SignatureFieldInput[]) =>
    apiRequest<SignatureField[]>(`/docs/${encodeURIComponent(id)}/fields`, {
      method: 'PUT',
      body: JSON.stringify({ fields }),
    }),

  getRecipients: (id: string) =>
    apiRequest<DocumentRecipient[]>(`/docs/${encodeURIComponent(id)}/recipients`),

  saveRecipients: (id: string, routingMode: RoutingMode, recipients: RecipientInput[]) =>
    apiRequest<DocumentRecipient[]>(`/docs/${encodeURIComponent(id)}/recipients`, {
      method: 'PUT',
      body: JSON.stringify({ routing_mode: routingMode, recipients }),
    }),

  sendRecipients: (id: string) =>
    apiRequest<{ document_id: string; status: DocumentStatus; routing_mode: RoutingMode; dispatched_recipients: RecipientDispatchResult[] }>(
      `/docs/${encodeURIComponent(id)}/send`,
      { method: 'POST', body: '{}' },
    ),

  remindDocument: (id: string) =>
    apiRequest<ReminderResponse>(`/docs/${encodeURIComponent(id)}/remind`, { method: 'POST', body: '{}' }),

  voidDocument: (id: string, reason?: string) =>
    apiRequest<VoidDocumentResponse>(`/docs/${encodeURIComponent(id)}/void`, {
      method: 'POST',
      body: JSON.stringify({ reason: reason?.trim() || null }),
    }),

  reissueRecipient: (id: string, recipientId: string, payload: { name?: string; email?: string }) =>
    apiRequest<RecipientDispatchResult>(
      `/docs/${encodeURIComponent(id)}/recipients/${encodeURIComponent(recipientId)}/reissue`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  selfSignDocument: (
    id: string,
    signatures: { field_id: string; signature_image_base64: string }[],
  ) =>
    apiRequest<SelfSignResponse>(`/docs/${encodeURIComponent(id)}/self-sign`, {
      method: 'POST',
      body: JSON.stringify({ signatures }),
    }),

  sendDocument: (id: string, recipient_name: string, recipient_email: string) =>
    apiRequest<SendDocumentResponse>(`/docs/${encodeURIComponent(id)}/send`, {
      method: 'POST',
      body: JSON.stringify({ recipient_name, recipient_email }),
    }),

  getGuestDocument: (token: string) =>
    guestRequestAt<GuestDocument>('/public/sign', token),

  getGuestPdf: (token: string) => guestBlob('/public/sign/file', token),

  completeSigning: (
    token: string,
    signatures: RichFieldSubmission[],
  ) =>
    guestRequestAt<{ document_id: string; status: string; signed_sha256: string }>(
      '/public/sign/complete',
      token,
      { method: 'POST', body: JSON.stringify({ signatures }) },
    ),

  rejectSigning: (token: string, reason: string) =>
    guestRequestAt<{ document_id: string; status: string; rejection_reason: string }>(
      '/public/sign/reject',
      token,
      { method: 'POST', body: JSON.stringify({ reason }) },
    ),

  listTemplates: () => apiRequest<TemplateRecord[]>('/templates'),
  getTemplate: (id: string) => apiRequest<TemplateRecord>(`/templates/${encodeURIComponent(id)}`),
  createTemplate: (file: File, name: string, description?: string, routingMode = 'PARALLEL') => {
    const form = new FormData()
    form.append('file', file)
    form.append('name', name)
    if (description) form.append('description', description)
    form.append('routing_mode', routingMode)
    return apiRequest<TemplateRecord>('/templates', { method: 'POST', body: form })
  },
  saveTemplateRoles: (id: string, roles: { role_name: string; signing_order: number }[]) =>
    apiRequest<TemplateRole[]>(`/templates/${encodeURIComponent(id)}/roles`, { method: 'PUT', body: JSON.stringify({ roles }) }),
  saveTemplateFields: (id: string, fields: unknown[]) =>
    apiRequest<TemplateField[]>(`/templates/${encodeURIComponent(id)}/fields`, { method: 'PUT', body: JSON.stringify({ fields }) }),
  deleteTemplate: (id: string) => apiRequest<void>(`/templates/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  createEnvelopeFromTemplate: (id: string, payload: { title?: string; role_assignments: { role_name: string; name: string; email: string }[]; dispatch?: boolean }) =>
    apiRequest<{ document_id: string; status: string }>(`/templates/${encodeURIComponent(id)}/envelopes`, { method: 'POST', body: JSON.stringify(payload) }),

  listWebhooks: () => apiRequest<WebhookEndpoint[]>('/webhooks'),
  createWebhook: (payload: { url: string; signing_secret: string; events: string[]; is_active?: boolean }) =>
    apiRequest<WebhookEndpoint>('/webhooks', { method: 'POST', body: JSON.stringify(payload) }),
  updateWebhook: (id: string, payload: Partial<{ url: string; signing_secret: string; events: string[]; is_active: boolean }>) =>
    apiRequest<WebhookEndpoint>(`/webhooks/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteWebhook: (id: string) => apiRequest<void>(`/webhooks/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  listWebhookDeliveries: (id: string) => apiRequest<WebhookDelivery[]>(`/webhooks/${encodeURIComponent(id)}/deliveries`),

  listBulkBatches: () => apiRequest<BulkSendBatch[]>('/bulk-send'),
  getBulkBatch: (id: string) => apiRequest<BulkSendBatch>(`/bulk-send/${encodeURIComponent(id)}`),
  createBulkSend: async (templateId: string, file: File, titlePrefix?: string) => {
    const form = new FormData()
    form.append('file', file)
    if (titlePrefix) form.append('title_prefix', titlePrefix)
    return apiRequest<BulkSendBatch>(`/bulk-send/${encodeURIComponent(templateId)}`, { method: 'POST', body: form })
  },

  verifyHash: (sha256: string) =>
    requestAt<VerifyResponse>(`${API_BASE}/public/verify`, { method: 'POST', body: JSON.stringify({ sha256 }) }),
  verifyFile: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return requestAt<VerifyResponse>(`${API_BASE}/public/verify/file`, { method: 'POST', body: form })
  },
  exportAuditTrail: async (documentId: string, format: 'json' | 'csv') => {
    const token = getStoredToken()
    const headers = new Headers()
    if (token) headers.set('Authorization', `Bearer ${token}`)
    const response = await fetch(`${API_BASE}/docs/${encodeURIComponent(documentId)}/audit/export?format=${format}`, { headers })
    if (!response.ok) throw new ApiError('Could not export audit trail', response.status)
    return { blob: await response.blob(), filename: `audit.${format}` }
  },
}
