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

type ProductTextField = 'title' | 'main_image_title' | 'main_image_subtitle' | 'material'
  | 'category_id' | 'brand_id' | 'size_template_id'
type ProductNumberField = 'weight' | 'product_length' | 'product_width' | 'product_height' | 'dangerous_goods_code'
type SkuTextField = 'sku_spec_name' | 'spec_1' | 'spec_2' | 'spec_3'
type ListingField = 'english_title' | 'description' | 'search_terms' | `bullet_points.${0 | 1 | 2 | 3 | 4}`
type PricingField = 'target_margin' | 'discount' | 'currency' | 'exchange_rate'
type XiaohongshuField = 'brand' | 'category' | 'freight_template' | 'logistics_plan' | 'return_policy' | 'size' | 'weight_grams'
export type BulkField = ProductTextField | ProductNumberField | SkuTextField
  | 'title_prefix' | 'title_suffix' | 'stock' | 'price' | 'price_mode' | 'upload_sku_image'
  | 'component_colors' | 'attributes' | 'dimension_details' | 'source_category'
  | `listing.${ListingField}` | `pricing_settings.${PricingField}` | `xiaohongshu.${XiaohongshuField}`

export interface BulkFieldDefinition {
  value: BulkField
  label: string
  input?: 'number' | 'textarea' | 'select'
  min?: number
  max?: number
  precision?: number
  defaultValue?: number
  maxLength?: number
  clearable?: boolean
  options?: { value: string; label: string }[]
}

export const priceModeOptions = [
  { value: 'formula', label: '公式定价' }, { value: 'custom', label: '自定义价格' },
]

export function getPricingSettings(draft: ProductDraft | null, template: string) {
  const overseas = ['amazon-us-v1', 'miaoshou-crossborder-v1'].includes(template)
  return {
    mode: overseas ? 'overseas' : 'domestic', currency: 'CNY',
    exchange_rate: 6.6644, target_margin: overseas ? 0.9656 : 0.84, discount: 1,
    ...(draft?.form_data.pricing_settings as Record<string, unknown> ?? {}),
  }
}

export function setPriceMode(draft: ProductDraft, mode: string, template: string): void {
  draft.form_data.price_mode = mode
  delete draft.form_data.pricing
  if (mode === 'formula') draft.form_data.pricing_settings = getPricingSettings(draft, template)
}

export function maxSpecDimensions(template: string, declared?: number): number {
  return declared ?? (template === 'miaoshou-crossborder-v1' ? 2 : 3)
}

export function bulkFieldDefinitions(template: string, maxDimensions = maxSpecDimensions(template)): BulkFieldDefinition[] {
  const domestic = template === 'douyin-miaoshou-v1'
  const amazon = template === 'amazon-us-v1'
  const fields: BulkFieldDefinition[] = [
    { value: 'title_prefix', label: amazon ? '发布英文标题前缀' : '商品标题前缀', clearable: false, maxLength: 150 },
    { value: 'title_suffix', label: amazon ? '发布英文标题后缀' : '商品标题后缀', clearable: false, maxLength: 150 },
    { value: 'title', label: amazon ? '商品原始名称' : '商品标题', maxLength: 150 },
    { value: 'price', label: '全部 SKU 售价', input: 'number', min: 0, precision: 2 },
    { value: 'stock', label: '全部 SKU 库存', input: 'number', min: 0, max: 99999, precision: 0, defaultValue: 100 },
    { value: 'price_mode', label: '价格模式', input: 'select', options: priceModeOptions, clearable: false },
    { value: 'pricing_settings.target_margin', label: '目标毛利率（%）', input: 'number', min: 0, max: 99.99, precision: 2, defaultValue: domestic ? 84 : 96.56, clearable: false },
    { value: 'pricing_settings.discount', label: '折扣（折）', input: 'number', min: 0.1, max: 10, precision: 1, defaultValue: 10, clearable: false },
    ...(['product_length', 'product_width', 'product_height'] as const).map((value, index) => ({
      value, label: `商品${['长度', '宽度', '高度'][index]}（mm）`, input: 'number' as const, min: 0.01, precision: 2,
    })),
    { value: 'component_colors', label: '商品组成颜色（逗号分隔）', maxLength: 500 },
    { value: 'spec_1', label: '全部 SKU 规格 1', maxLength: 200 },
    { value: 'spec_2', label: '全部 SKU 规格 2', maxLength: 200 },
    ...(maxDimensions >= 3 ? [{ value: 'spec_3' as const, label: '全部 SKU 规格 3', maxLength: 200 }] : []),
    { value: 'upload_sku_image', label: '全部 SKU 规格图', input: 'select', clearable: false,
      options: [{ value: 'true', label: '填写 / 上传' }, { value: 'false', label: '不填写 / 不上传' }] },
  ]
  if (!domestic) fields.push(
    { value: 'weight', label: '重量（kg）', input: 'number', min: 0.001, precision: 3 },
    { value: 'pricing_settings.currency', label: '导出货币', input: 'select', clearable: false,
      options: [{ value: 'CNY', label: 'CNY' }, { value: 'USD', label: 'USD' }] },
    { value: 'pricing_settings.exchange_rate', label: '汇率（1 USD = CNY）', input: 'number', min: 0.0001, precision: 4, defaultValue: 6.6644, clearable: false },
  )
  if (amazon) fields.push(
    { value: 'category_id', label: '平台类目 ID', maxLength: 5 },
    { value: 'brand_id', label: '品牌 ID', maxLength: 6 },
    { value: 'size_template_id', label: '尺码模板 ID', maxLength: 6 },
    { value: 'dangerous_goods_code', label: '物流标签', input: 'number', min: 0, precision: 0 },
    { value: 'listing.english_title', label: 'Listing 英文标题', maxLength: 150 },
    ...([0, 1, 2, 3, 4] as const).map((index) => ({
      value: `listing.bullet_points.${index}` as const, label: `五点描述 ${index + 1}`, input: 'textarea' as const, maxLength: 500,
    })),
    { value: 'listing.description', label: '产品描述', input: 'textarea' },
    { value: 'listing.search_terms', label: '搜索词' },
  )
  else fields.push(
    { value: 'main_image_title', label: '主标题' },
    { value: 'main_image_subtitle', label: '副标题' },
    { value: 'material', label: '材质' },
    { value: 'attributes', label: '商品属性', input: 'textarea', maxLength: 1000 },
    { value: 'dimension_details', label: '尺寸明细（04 图）', input: 'textarea' },
    { value: 'sku_spec_name', label: '全部 SKU 规格名称', maxLength: 200 },
  )
  if (template === 'miaoshou-crossborder-v1') fields.push({ value: 'source_category', label: '货源类目（英文）' })
  if (domestic) fields.push(
    { value: 'xiaohongshu.brand', label: '小红书品牌', maxLength: 200 },
    { value: 'xiaohongshu.category', label: '小红书类目', maxLength: 500 },
    { value: 'xiaohongshu.freight_template', label: '小红书运费模板', maxLength: 200 },
    { value: 'xiaohongshu.logistics_plan', label: '小红书物流方案', maxLength: 200 },
    { value: 'xiaohongshu.return_policy', label: '小红书七天无理由退货', input: 'select',
      options: [{ value: '支持', label: '支持' }, { value: '不支持', label: '不支持' }] },
    { value: 'xiaohongshu.size', label: '小红书模板尺码', maxLength: 80 },
    { value: 'xiaohongshu.weight_grams', label: '小红书重量（g）', input: 'number', min: 1, precision: 2, defaultValue: 1000 },
  )
  return fields
}

export function bulkValueError(field: BulkFieldDefinition, value: string | number | null): string {
  if (value === null) return field.clearable === false ? '该字段不能清空' : ''
  if (field.input === 'number') {
    if (typeof value !== 'number' || !Number.isFinite(value)
      || (field.min !== undefined && value < field.min) || (field.max !== undefined && value > field.max)
      || (field.precision === 0 && !Number.isInteger(value))) return `请填写有效的${field.label}`
  } else if (field.input === 'select') {
    if (!field.options?.some((option) => option.value === value)) return `请选择${field.label}`
  } else if (field.maxLength && String(value).length > field.maxLength) return `${field.label}不能超过 ${field.maxLength} 个字符`
  if (['category_id', 'brand_id', 'size_template_id'].includes(field.value)
    && (!/^\d{1,6}$/.test(String(value))
      || (field.value === 'category_id' && (Number(value) < 1 || Number(value) > 99999)))) {
    return '类目 ID 为 1-99999；品牌和尺码模板 ID 为 0-999999'
  }
  return ''
}

export function applyBulkField(draft: ProductDraft, field: BulkField, value: string | number | null, template = ''): void {
  const manual = <T,>(target: { value: T | null; source: string; confirmed: boolean }, next: T | null) => {
    target.value = next
    target.source = 'manual'
    target.confirmed = true
  }
  if (field === 'title_prefix' || field === 'title_suffix') {
    const affix = String(value ?? '')
    const target = template === 'amazon-us-v1' ? draft.listing.english_title : draft.title
    const title = String(target.value || (template === 'amazon-us-v1' ? draft.title.value : '') || '')
    manual(target, field === 'title_prefix' ? affix + title : title + affix)
  } else if (field === 'stock' || field === 'price') {
    if (field === 'price') setPriceMode(draft, 'custom', template)
    draft.skus.forEach((sku) => manual(sku[field], value as number | null))
  } else if (field === 'price_mode') {
    setPriceMode(draft, String(value), template)
  } else if (field.startsWith('pricing_settings.')) {
    const key = field.slice('pricing_settings.'.length)
    draft.form_data.pricing_settings = { ...getPricingSettings(draft, template),
      [key]: key === 'target_margin' ? Number(value) / 100 : key === 'discount' ? Number(value) / 10 : value }
  } else if (field === 'upload_sku_image') {
    draft.skus.forEach((sku) => { sku.upload_sku_image = value === 'true' })
  } else if (['sku_spec_name', 'spec_1', 'spec_2', 'spec_3'].includes(field)) {
    draft.skus.forEach((sku) => manual(sku[field as SkuTextField], value === null ? null : String(value)))
  } else if (field.startsWith('listing.')) {
    const key = field.slice('listing.'.length) as ListingField
    const target = key.startsWith('bullet_points.')
      ? draft.listing.bullet_points[Number(key.split('.')[1])]
      : draft.listing[key as 'english_title' | 'description' | 'search_terms']
    manual(target, value === null ? null : String(value))
  } else if (field === 'component_colors') {
    draft.component_colors = [...new Set(String(value ?? '').split(/[,，;；\n]/).map((color) => color.trim()).filter(Boolean))]
    draft.component_colors_source = 'manual'
  } else if (['attributes', 'dimension_details', 'source_category'].includes(field)) {
    draft.form_data[field] = value === null ? '' : String(value)
  } else if (field.startsWith('xiaohongshu.')) {
    const overrides = { ...(draft.form_data.xiaohongshu as Record<string, unknown> ?? {}) }
    const key = field.slice('xiaohongshu.'.length)
    if (value === '' || value === null) delete overrides[key]
    else overrides[key] = value
    draft.form_data.xiaohongshu = overrides
  } else if (['weight', 'product_length', 'product_width', 'product_height', 'dangerous_goods_code'].includes(field)) {
    manual(draft[field as ProductNumberField], value as number | null)
  } else manual(draft[field as ProductTextField], value === null ? null : String(value))
}
