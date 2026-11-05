import type { ProductDraft } from '../api/client'

export function draftFingerprint(draft: ProductDraft): string {
  const editable = JSON.parse(JSON.stringify(draft)) as Record<string, unknown>
  for (const key of ['version', 'status', 'created_at', 'updated_at', 'stage_snapshot', 'generation_snapshot', 'last_error']) delete editable[key]
  const form = editable.form_data as Record<string, unknown>
  delete form.pricing
  if (form.price_mode === 'formula') {
    for (const sku of editable.skus as Record<string, unknown>[]) delete sku.price
  }
  return JSON.stringify(editable)
}

export function defaultCustomPricing(draft: ProductDraft, template: string): boolean {
  if (draft.form_data.price_mode === 'custom') return true
  if (draft.form_data.price_mode === 'formula') return false
  if (template === 'amazon-us-v1') return true
  if (draft.form_data.product_processing_profile === 'miaoshou-v1') return false
  return !('pricing' in draft.form_data) && draft.skus.some((sku) => sku.price.value !== null)
}

export type BulkField = 'title_prefix' | 'title_suffix' | 'stock' | 'material' | 'category_id'
  | 'brand_id' | 'size_template_id' | `xiaohongshu.${string}`

export function applyBulkField(draft: ProductDraft, field: BulkField, value: string | number | null): void {
  if (field === 'title_prefix' || field === 'title_suffix') {
    const title = String(draft.title.value ?? '')
    const affix = String(value ?? '')
    draft.title = { ...draft.title, value: field === 'title_prefix' ? affix + title : title + affix, source: 'manual', confirmed: true }
    if (draft.listing.english_title.value) {
      const english = draft.listing.english_title.value
      draft.listing.english_title = { ...draft.listing.english_title,
        value: field === 'title_prefix' ? affix + english : english + affix, source: 'manual', confirmed: true }
    }
  } else if (field === 'stock') {
    draft.skus.forEach((sku) => { sku.stock = { ...sku.stock, value: value as number | null, source: 'manual', confirmed: true } })
  } else if (field.startsWith('xiaohongshu.')) {
    const overrides = { ...(draft.form_data.xiaohongshu as Record<string, unknown> ?? {}) }
    const key = field.slice('xiaohongshu.'.length)
    if (value === '' || value === null) delete overrides[key]
    else overrides[key] = value
    draft.form_data.xiaohongshu = overrides
  } else {
    const target = draft[field as 'material' | 'category_id' | 'brand_id' | 'size_template_id']
    target.value = value === null ? null : String(value)
    target.source = 'manual'
    target.confirmed = true
  }
}
