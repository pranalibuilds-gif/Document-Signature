// Shared API response and request types used by the React frontend.
export type DocumentStatus = 'DRAFT' | 'PENDING' | 'ACTION_REQUIRED' | 'SIGNED' | 'REJECTED' | 'VOIDED' | 'EXPIRED'
export type RoutingMode = 'PARALLEL' | 'SEQUENTIAL'
export type RecipientStatus = 'WAITING' | 'PENDING' | 'SIGNED' | 'DECLINED'
export type DeliveryStatus = 'PENDING' | 'SENT' | 'FAILED'
export type FieldType = 'SIGNATURE' | 'INITIALS' | 'DATE_SIGNED' | 'FULL_NAME' | 'EMAIL' | 'TEXT' | 'CHECKBOX'
export type WebhookDeliveryStatus = 'PENDING' | 'DELIVERED' | 'FAILED' | 'EXHAUSTED'
export type BulkBatchStatus = 'PENDING' | 'PROCESSING' | 'COMPLETED' | 'PARTIAL_FAILURE' | 'FAILED'
export type BulkItemStatus = 'PENDING' | 'DISPATCHED' | 'FAILED'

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
  field_type?: FieldType
  validation_config?: Record<string, unknown> | null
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

export interface RichFieldSubmission {
  field_id: string
  signature_image_base64?: string
  value_text?: string
  value_bool?: boolean
}

export interface TemplateRole {
  id: string
  template_id: string
  role_name: string
  signing_order: number
}

export interface TemplateField {
  id: string
  template_id: string
  role_id: string
  field_type: FieldType
  page_number: number
  x_norm: number
  y_norm: number
  width_norm: number
  height_norm: number
  label: string
  required: boolean
  validation_config: Record<string, unknown> | null
}

export interface TemplateRecord {
  id: string
  name: string
  description: string | null
  original_filename: string
  sha256: string
  page_count: number
  routing_mode: RoutingMode
  roles: TemplateRole[]
  fields: TemplateField[]
  created_at: string
  updated_at: string
}

export interface WebhookEndpoint {
  id: string
  url: string
  signing_secret: string
  events: string[]
  is_active: boolean
  created_at: string
  updated_at: string
}

export interface WebhookDelivery {
  id: string
  endpoint_id: string
  event_type: string
  document_id: string | null
  payload_json: Record<string, unknown>
  status: WebhookDeliveryStatus
  attempt_count: number
  max_attempts: number
  last_status_code: number | null
  last_error: string | null
  next_retry_at: string | null
  delivered_at: string | null
  created_at: string
}

export interface BulkSendItem {
  id: string
  row_number: number
  document_id: string | null
  recipient_summary_json: Record<string, unknown>
  status: BulkItemStatus
  error_message: string | null
  created_at: string
}

export interface BulkSendBatch {
  id: string
  template_id: string | null
  status: BulkBatchStatus
  total_rows: number
  succeeded_rows: number
  failed_rows: number
  created_at: string
  completed_at: string | null
  items: BulkSendItem[]
}

export interface VerifyResponse {
  matched: boolean
  match_type: 'signed_bundle' | 'pre_certificate' | 'none'
  status: DocumentStatus | null
  completed_at: string | null
  verification_note: string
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
