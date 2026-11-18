import type { components } from './schema'

// FastAPI 的默认值在 OpenAPI 中表示为可选，但响应序列化始终包含这些字段。
// 通过映射类型收紧生成类型，避免维护第二份手写接口定义。
type DeepRequired<T> = T extends Array<infer U>
  ? DeepRequired<U>[]
  : T extends object
    ? { [K in keyof T]-?: DeepRequired<T[K]> }
    : T

export type BatchSummary = components['schemas']['BatchSummary'] & {
  platform: string
  marketplace: string
  language: string
  template_key: string
  product_source: 'amazon' | 'taobao'
  image_text_language: 'zh-CN' | 'en'
}
type GeneratedProductDraft = DeepRequired<components['schemas']['ProductDraft-Output']>
type GeneratedAsset = GeneratedProductDraft['assets'][number]
export type ProductDraft = Omit<GeneratedProductDraft, 'assets' | 'stage_snapshot'> & {
  assets: Array<Omit<GeneratedAsset, 'role'> & {
    role: string
    sku_id: string | null
    position: number
    processing_requirements: string[]
  }>
  stage_snapshot?: {
    stage?: string
    state?: string
    progress?: number
    current_image_slot?: string | null
    completed_image_slots?: number
    total_image_slots?: number
    request_attempt?: number
    max_attempts?: number
    request_elapsed_seconds?: number
    last_error?: string
    updated_at?: string
    reference_source?: string
    reference_mode?: string | null
    reference_count?: number
    reference_message?: string
    reference_fallback_reason?: string | null
    search_query?: string
    candidate_count?: number
  }
}
export type BatchDetail = Omit<components['schemas']['BatchDetail'], 'products'> & BatchSummary & { products: ProductDraft[] }
export type ValidationResponse = components['schemas']['ValidationResponse']
export type ValidationIssue = ValidationResponse['issues'][number]
export type ProductPricing = components['schemas']['ProductPricing']
export interface ImportRecord {
  id: string
  status: string
  kind: string
  filename: string
  error_code?: string | null
  error_message?: string | null
  summary: {
    file_count?: number
    image_count?: number
    filenames?: string[]
    product_ids?: string[]
    detected_fields?: string[]
    missing_fields?: string[]
    requires_review?: boolean
    processing_stage?: string
    processing_progress?: {
      state?: string
      image_model?: string
      request_attempt?: number
      max_attempts?: number
      request_elapsed_seconds?: number
    }
    vision?: { available?: boolean; same_subject?: boolean | null; confidence?: number; warnings?: string[] }
  }
  created_at: string
  updated_at: string
}
export type ArtifactPreview =
  | { type: 'table'; sheet: string; rows: unknown[][]; truncated: boolean }
  | { type: 'json'; value: unknown }
  | { type: 'text'; value: string }
export type PlatformTemplate = components['schemas']['PlatformTemplateResponse']
export interface BatchBlocker {
  id: string
  code: string
  message: string
  product_id?: string | null
  sku?: string | null
  field?: string | null
  excel_row?: number | null
  messages?: string[]
  issue_count?: number
  issues?: Array<{ code: string; message: string; sku?: string | null; field?: string | null; excel_row?: number | null }>
}
export interface XiaohongshuSettings {
  brand: string
  category: string
  freight_template: string
  logistics_plan: string
  size: string
  return_policy: string
  weight_grams: number | null
}
export interface XiaohongshuExport {
  settings: XiaohongshuSettings
  status: 'pending' | 'stale' | 'ready' | 'partial' | 'blocked' | 'failed'
  ready_count: number
  issues: Array<{ product_id?: string | null; messages: string[] }>
  packages: Array<{ filename: string; product_count: number; sku_count: number; bytes: number }>
}
export interface GeneratedImage {
  id: string
  product_id: string
  filename: string
  slot: string
  preview_url: string
  download_url: string
  copy_url: string
  address_type: 'public' | 'local'
  order?: number
  usage?: string
  expected_count?: number
  strategy_version?: string
  status?: 'generated' | 'uploaded'
  label?: string
}
export interface GeneratedImageSlot {
  slot: string
  order: number
  label: string
  usage: string
  width: number
  height: number
  task_status?: 'pending' | 'blocked' | 'queued' | 'waiting_slot' | 'running' | 'review_pending' | 'succeeded' | 'failed' | 'cancelled' | string
  error_message?: string | null
  attempt?: number
  manual_retry?: boolean
  progress?: {
    state?: string
    request_attempt?: number
    max_attempts?: number
    request_elapsed_seconds?: number
    generation_round?: number
    review_reason?: string
    review_round?: number
    subject_retry_strategy?: boolean
    subject_retry_count?: number
    retry_after_seconds?: number
    phase_started_at?: string
    updated_at?: string
  } | null
  subject_review?: {
    available?: boolean
    decision?: 'pass' | 'fail' | 'uncertain' | 'unavailable' | string
    passed?: boolean
    model?: string
    confidence?: number
    identity_confidence?: number
    subject_completeness?: number
    target_subject_visible?: boolean
    major_structure_match?: boolean
    reference_product_intrusion?: boolean
    subject_replaced?: boolean
    reason?: string
    generation_round?: number
    review_round?: number
    threshold?: number
    manual_override?: boolean
    manual_reviewer?: string
    manual_reviewed_at?: string
    automated_decision?: string
    automated_reason?: string
    automated_confidence?: number
  } | null
}
export interface GeneratedImageProduct {
  product_id: string
  expected_count: number
  strategy_version: string
  slots: GeneratedImageSlot[]
  images: GeneratedImage[]
}
export interface GeneratedImagesResponse { products: GeneratedImageProduct[] }
export interface ManagedFile {
  id: string
  kind: string
  slot?: string | null
  filename: string
  mime_type: string
  url: string
  public_url?: string | null
  public_verified: boolean
}
export interface SingleImageJob {
  id: string
  created_at?: string | null
  updated_at?: string | null
  status: string
  product_source: 'amazon' | 'taobao'
  image_text_language: 'zh-CN' | 'en'
  product_title?: string | null
  product_name?: string | null
  product_info?: string | null
  upload_to_oss: boolean
  stage_snapshot: Record<string, unknown> & { stage?: string; progress?: number; current_image_slot?: string; failed_image_slot?: string; top1?: { title?: string; asin?: string } }
  result: Record<string, unknown> & { images?: Array<{ ok: boolean; slot: string; file_id?: string; url?: string; error?: string }>; images_ok?: number }
  retry_count: number
  next_retry_at?: string | null
  error_code?: string | null
  error_message?: string | null
  files: ManagedFile[]
}

export interface SingleImageJobCreateOptions {
  productSource: 'amazon' | 'taobao'
  imageTextLanguage: 'zh-CN' | 'en'
  productTitle: string
  productName: string
  productInfo: string
  uploadToOss: boolean
}

const headers = { 'Content-Type': 'application/json' }

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, options)
  if (!response.ok) {
    const body = await response.json().catch(() => ({ detail: response.statusText }))
    const detail = body.detail
    let message = `请求失败（HTTP ${response.status}）`
    if (typeof detail === 'string') message = detail
    else if (detail?.code === 'VERSION_CONFLICT') {
      message = '此商品已在另一台电脑或页面更新，本机修改已保留。请载入服务器版本后核对并重新修改。'
    } else if (Array.isArray(detail)) {
      message = detail.slice(0, 3).map((issue) => issue.message || issue.msg || '请求数据校验未通过').join('；')
    } else if (typeof detail?.message === 'string') message = detail.message
    const error = new Error(message)
    Object.assign(error, { status: response.status, body })
    throw error
  }
  return response.json() as Promise<T>
}

export const api = {
  retranslateProduct: (draft: ProductDraft) => request<ProductDraft>(`/api/v1/products/${draft.id}/retranslate`, {
    method: 'POST', headers, body: JSON.stringify({ version: draft.version, draft }),
  }),
  previewProductPricing: (dimensions: [number, number, number], settings?: Record<string, unknown>) => request<ProductPricing>('/api/v1/product-pricing', {
    method: 'POST', headers, body: JSON.stringify({ dimensions_mm: dimensions, settings }),
  }),
  processProducts: (id: string, files: File[], mode: 'single_product' | 'per_image') => {
    const body = new FormData()
    files.forEach((file) => body.append('files', file))
    body.append('mode', mode)
    return request<{ import_ids: string[]; status: string }>(`/api/v1/batches/${id}/product-processing`, { method: 'POST', body })
  },
  retryProductProcessing: (batchId: string, importId: string) => request<{ status: string }>(
    `/api/v1/batches/${batchId}/product-processing/${importId}/retry`, { method: 'POST' },
  ),
  cancelProductProcessing: (batchId: string, importId: string) => request<{ message: string }>(
    `/api/v1/batches/${batchId}/product-processing/${importId}/cancel`, { method: 'POST' },
  ),
  listBatches: (limit = 50, offset = 0) => request<BatchSummary[]>(`/api/v1/batches?limit=${limit}&offset=${offset}`),
  listPlatformTemplates: () => request<PlatformTemplate[]>('/api/v1/platform-templates'),
  createBatch: (payload: { name: string; product_source: 'amazon' | 'taobao'; image_text_language: 'zh-CN' | 'en'; template_key: string }) => request<BatchSummary>('/api/v1/batches', {
    method: 'POST', headers, body: JSON.stringify(payload),
  }),
  getBatch: (id: string) => request<BatchDetail>(`/api/v1/batches/${id}`),
  deleteBatch: (id: string) => request<{ message: string }>(`/api/v1/batches/${id}`, { method: 'DELETE' }),
  createProduct: (batchId: string, draft: ProductDraft) => request<ProductDraft>(`/api/v1/batches/${batchId}/products`, {
    method: 'POST', headers, body: JSON.stringify(draft),
  }),
  saveProduct: (draft: ProductDraft) => request<ProductDraft>(`/api/v1/products/${draft.id}`, {
    method: 'PATCH', headers, body: JSON.stringify({ version: draft.version, draft }),
  }),
  uploadProductAssets: (productId: string, version: number, files: File[], role: string) => {
    const body = new FormData()
    files.forEach((file) => body.append('files', file))
    body.append('version', String(version))
    body.append('role', role)
    return request<ProductDraft>(`/api/v1/products/${productId}/assets`, { method: 'POST', body })
  },
  deleteProductAsset: (productId: string, assetId: string, version: number) => request<ProductDraft>(
    `/api/v1/products/${productId}/assets/${assetId}?version=${version}`, { method: 'DELETE' },
  ),
  confirmProduct: (id: string) => request<ProductDraft>(`/api/v1/products/${id}/confirm`, { method: 'POST' }),
  validateBatch: (id: string) => request<ValidationResponse>(`/api/v1/batches/${id}/validate`, { method: 'POST' }),
  runBatch: (id: string) => request<{ message: string }>(`/api/v1/batches/${id}/run`, {
    method: 'POST', headers, body: JSON.stringify({}),
  }),
  cancelBatch: (id: string) => request<{ message: string }>(`/api/v1/batches/${id}/cancel`, { method: 'POST' }),
  retryProduct: (id: string) => request<{ message: string }>(`/api/v1/products/${id}/retry`, { method: 'POST' }),
  listArtifacts: (id: string) => request<Array<{ id: string; kind: string; filename: string; product_id?: string }>>(`/api/v1/batches/${id}/artifacts`),
  listImports: (id: string) => request<ImportRecord[]>(`/api/v1/batches/${id}/imports`),
  deleteImport: (batchId: string, importId: string) => request<{ message: string }>(`/api/v1/batches/${batchId}/imports/${importId}`, { method: 'DELETE' }),
  previewArtifact: (id: string) => request<ArtifactPreview>(`/api/v1/artifacts/${id}/preview`),
  listBlockers: (id: string) => request<BatchBlocker[]>(`/api/v1/batches/${id}/blockers`),
  getXiaohongshuExport: (id: string) => request<XiaohongshuExport>(`/api/v1/batches/${id}/xiaohongshu-export`),
  saveXiaohongshuSettings: (id: string, settings: XiaohongshuSettings) => request<XiaohongshuSettings>(
    `/api/v1/batches/${id}/xiaohongshu-export`, { method: 'PUT', headers, body: JSON.stringify(settings) },
  ),
  listGeneratedImages: (id: string) => request<GeneratedImagesResponse>(`/api/v1/batches/${id}/generated-images`),
  retryGeneratedImage: (productId: string, slot: string) => request<{ message: string }>(
    `/api/v1/products/${productId}/generated-images/${encodeURIComponent(slot)}/retry`, { method: 'POST' },
  ),
  approveGeneratedSubjectReview: (productId: string) => request<{ message: string }>(
    `/api/v1/products/${productId}/generated-images/subject-review/approve`, { method: 'POST' },
  ),
  refreshBatchExport: (batchId: string) => request<{ message: string }>(
    `/api/v1/batches/${batchId}/refresh-export`, { method: 'POST' },
  ),
  uploadFiles: async (id: string, files: File[]) => {
    const body = new FormData()
    files.forEach((file) => body.append('files', file))
    body.append('kind', 'auto')
    return request<{ import_ids: string[]; status: string }>(`/api/v1/batches/${id}/imports`, { method: 'POST', body })
  },
  createSingleImageJob: (image: File, payload: SingleImageJobCreateOptions) => {
    const body = new FormData()
    body.append('image', image)
    body.append('product_source', payload.productSource)
    body.append('image_text_language', payload.imageTextLanguage)
    body.append('product_title', payload.productTitle)
    body.append('product_name', payload.productName)
    body.append('product_info', payload.productInfo)
    body.append('upload_to_oss', String(payload.uploadToOss))
    return request<SingleImageJob>('/api/v1/single-image-jobs', { method: 'POST', body })
  },
  listSingleImageJobs: (limit = 50, offset = 0) => request<SingleImageJob[]>(`/api/v1/single-image-jobs?limit=${limit}&offset=${offset}`),
  getSingleImageJob: (id: string) => request<SingleImageJob>(`/api/v1/single-image-jobs/${id}`),
  deleteSingleImageJob: (id: string) => request<{ message: string }>(`/api/v1/single-image-jobs/${id}`, { method: 'DELETE' }),
  retrySingleImageJob: (id: string, slot?: string) => request<{ message: string }>(`/api/v1/single-image-jobs/${id}/retry`, {
    method: 'POST', headers, body: JSON.stringify({ slot: slot || null }),
  }),
  cancelSingleImageJob: (id: string) => request<{ message: string }>(`/api/v1/single-image-jobs/${id}/cancel`, { method: 'POST' }),
}
