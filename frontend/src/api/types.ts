export type DocumentStatus = 'DRAFT' | 'PENDING' | 'ACTION_REQUIRED' | 'SIGNED' | 'REJECTED' | 'VOIDED'
export type RoutingMode = 'PARALLEL' | 'SEQUENTIAL'
export type RecipientStatus = 'WAITING' | 'PENDING' | 'SIGNED' | 'DECLINED'
export type DeliveryStatus = 'PENDING' | 'SENT' | 'FAILED'

export interface User {
  id: string
  name: string
  email: string
  created_at: string
}

export interface TokenResponse {
  access_token: string
  token_type: 'bearer'
  expires_in: number
  user: User
}

export interface DocumentRecord {
  id: string
  title: string
  original_filename: string
  original_sha256: string
  signed_sha256: string | null
  pre_certificate_sha256: string | null
  routing_mode: RoutingMode
  is_self_signed: boolean
  page_count: number
  file_size_bytes: number
  status: DocumentStatus
  rejection_reason: string | null
  completed_at: string | null
  created_at: string
  updated_at: string
}

export interface SignatureFieldInput {
  recipient_id?: string | null
  page_number: number
  x_norm: number
  y_norm: number
  width_norm: number
  height_norm: number
  label: string
  required: boolean
}

export interface SignatureField extends SignatureFieldInput {
  id: string
  document_id: string
  created_at: string
}

export interface DocumentRecipient {
  id: string
  document_id: string
  name: string
  email: string
  signing_order: number
  status: RecipientStatus
  decline_reason: string | null
  signed_at: string | null
  created_at: string
}

export interface RecipientInput {
  name: string
  email: string
  signing_order: number
}

export interface RecipientDispatchResult {
  recipient_id: string
  recipient_name: string
  recipient_email: string
  signing_order: number
  status: RecipientStatus
  delivery_status: DeliveryStatus
  last_delivery_error: string | null
  expires_at: string
  signing_url: string
}

export interface ReminderResponse {
  document_id: string
  status: DocumentStatus
  dispatched_recipients: RecipientDispatchResult[]
}

export interface VoidDocumentResponse {
  document_id: string
  status: DocumentStatus
  reason: string | null
}

export interface SelfSignResponse {
  document_id: string
  status: DocumentStatus
  pre_certificate_sha256: string
  signed_sha256: string
  file_url: string
  completed_at: string
}

export interface AuditEvent {
  id: string
  document_id: string
  actor_type: 'SENDER' | 'GUEST' | 'SYSTEM'
  actor_id: string | null
  actor_email: string | null
  event_type: string
  ip_address: string | null
  user_agent: string | null
  metadata_json: Record<string, unknown> | null
  created_at: string
}

export interface GuestDocument {
  title: string
  page_count: number
  recipient_name: string
  recipient_email: string
  status: DocumentStatus
  fields: SignatureField[]
  file_url: string
}

export interface SendDocumentResponse {
  document_id: string
  status: DocumentStatus
  recipient_name: string
  recipient_email: string
  delivery_status: 'PENDING' | 'SENT' | 'FAILED'
  last_delivery_error: string | null
  expires_at: string
  signing_url: string
}
