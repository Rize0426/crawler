import { describe, expect, it } from 'vitest'
import type { ProductDraft } from '../api/client'
import { applyBulkField, bulkFieldDefinitions, bulkValueError, draftFingerprint, getPricingSettings, maxSpecDimensions, setPriceMode } from './productEditing'

const field = <T = string,>(value: T | null = null) => ({
  value, source: 'default' as const, source_file: null, confidence: 1, confirmed: false, warnings: [],
})
function product(): ProductDraft {
  return {
    id: 'product-1', batch_id: 'batch-1', version: 1, status: 'draft',
    spu: field('SPU-1'), core_keyword: field(), assets: [], conflicts: [], last_error: null,
    created_at: '', updated_at: '', measurement_schema_version: 'mm-v1', generation_snapshot: {},
    title: field('Original title'), main_image_title: field(), main_image_subtitle: field(), material: field(),
    category_id: field(), brand_id: field(), size_template_id: field(), dangerous_goods_code: field<number>(),
    product_length: field<number>(74), product_width: field<number>(65), product_height: field<number>(75),
    weight: field<number>(), component_colors: [], component_colors_source: 'default',
    listing: { english_title: field('English title'), description: field(), search_terms: field(),
      bullet_points: Array.from({ length: 5 }, () => field()), raw_text: '', source_lines: {} },
    skus: [1, 2].map((index) => ({
      id: `sku-${index}`, sku: field(`SKU-${index}`), sku_spec_name: field(), spec_1: field(), spec_2: field(),
      spec_3: field(), price: field<number>(12.99), stock: field<number>(100), upload_sku_image: false,
      image: field(), spec_image: field(),
    })),
    form_data: { price_mode: 'formula', pricing: { final_price: '12.99' } },
  }
}

const templates = ['amazon-us-v1', 'douyin-miaoshou-v1', 'miaoshou-crossborder-v1']

describe('template bulk fields', () => {
  it.each(templates)('supports every offered field and its clearing behavior for %s', (template) => {
    const fields = bulkFieldDefinitions(template)
    expect(new Set(fields.map((item) => item.value)).size).toBe(fields.length)
    for (const definition of fields) {
      const draft = product()
      const value = definition.options?.[0]?.value
        ?? (definition.input === 'number' ? definition.defaultValue ?? definition.min ?? 0
          : definition.value.endsWith('_id') ? '42' : 'Updated')
      expect(bulkValueError(definition, value), definition.value).toBe('')
      expect(() => applyBulkField(draft, definition.value, value, template), definition.value).not.toThrow()
      expect(draft.skus.map((sku) => sku.sku.value)).toEqual(['SKU-1', 'SKU-2'])
      if (definition.clearable !== false) {
        expect(bulkValueError(definition, null)).toBe('')
        expect(() => applyBulkField(draft, definition.value, null, template)).not.toThrow()
      } else expect(bulkValueError(definition, null)).not.toBe('')
    }
  })

  it('only offers fields used by each template', () => {
    const keys = (template: string) => bulkFieldDefinitions(template).map((item) => item.value)
    expect(keys(templates[0])).toEqual(expect.arrayContaining(['listing.english_title', 'listing.bullet_points.4', 'brand_id', 'weight']))
    expect(keys(templates[1])).toEqual(expect.arrayContaining(['material', 'attributes', 'main_image_title', 'xiaohongshu.weight_grams']))
    expect(keys(templates[2])).toEqual(expect.arrayContaining(['source_category', 'weight', 'pricing_settings.currency', 'sku_spec_name']))
    expect(keys(templates[1])).not.toContain('pricing_settings.currency')
    expect(keys(templates[0])).not.toContain('material')
    expect(keys(templates[2]).some((key) => key.startsWith('xiaohongshu.'))).toBe(false)
    expect(keys(templates[2])).not.toContain('spec_3')
    expect(keys(templates[0])).toContain('spec_3')
    expect(keys(templates[1])).toContain('spec_3')
  })

  it('uses declared spec limits with a safe fallback for older metadata', () => {
    expect(maxSpecDimensions(templates[2])).toBe(2)
    expect(maxSpecDimensions(templates[0])).toBe(3)
    expect(bulkFieldDefinitions(templates[0], 2).some((field) => field.value === 'spec_3')).toBe(false)
  })

  it('applies Amazon title affixes to the published title while preserving the original name', () => {
    const draft = product()
    applyBulkField(draft, 'title_prefix', 'New ', templates[0])
    applyBulkField(draft, 'title_suffix', ' Edition', templates[0])
    expect(draft.title.value).toBe('Original title')
    expect(draft.listing.english_title).toMatchObject({
      value: 'New English title Edition', source: 'manual', confirmed: true,
    })
    applyBulkField(draft, 'title', 'Source name', templates[0])
    expect(draft.listing.english_title.value).toBe('New English title Edition')
    draft.listing.english_title.value = null
    applyBulkField(draft, 'title_prefix', 'New ', templates[0])
    expect(draft.listing.english_title.value).toBe('New Source name')
  })

  it.each(templates.slice(1))('keeps unused Listing titles unchanged for %s title affixes', (template) => {
    const draft = product()
    applyBulkField(draft, 'title_prefix', 'New ', template)
    expect(draft.title.value).toBe('New Original title')
    expect(draft.listing.english_title.value).toBe('English title')
  })

  it.each([
    ['price', -1], ['price', NaN], ['stock', 1.5], ['stock', 100000], ['product_length', 0],
    ['weight', -1], ['pricing_settings.target_margin', 100], ['pricing_settings.discount', 0],
    ['pricing_settings.exchange_rate', Infinity], ['price_mode', 'other'], ['category_id', '0'],
    ['brand_id', 'abcdef'], ['size_template_id', '1000000'],
  ] as const)('rejects invalid %s values (%s)', (key, value) => {
    const definition = bulkFieldDefinitions(templates[0]).find((item) => item.value === key)!
    expect(bulkValueError(definition, value)).not.toBe('')
  })

  it('sets prices on every SKU, switches to custom pricing and preserves currency and other edits', () => {
    const draft = product()
    draft.form_data.pricing_settings = { currency: 'USD', discount: 0.9 }
    const original = draftFingerprint(draft)
    applyBulkField(draft, 'price', 28.5, templates[2])
    expect(draft.skus.every((sku) => sku.price.value === 28.5 && sku.price.source === 'manual' && sku.price.confirmed)).toBe(true)
    expect(draft.form_data.price_mode).toBe('custom')
    expect(draft.form_data).not.toHaveProperty('pricing')
    expect(draft.form_data.pricing_settings).toEqual({ currency: 'USD', discount: 0.9 })
    expect(draft.title.value).toBe('Original title')
    expect(draftFingerprint(draft)).not.toBe(original)
    applyBulkField(draft, 'price', 0)
    expect(draft.skus.map((sku) => sku.price.value)).toEqual([0, 0])
    applyBulkField(draft, 'price', null)
    expect(draft.skus.map((sku) => sku.price.value)).toEqual([null, null])
  })

  it.each(templates)('restores the correct formula settings and preserves existing settings for %s', (template) => {
    const draft = product()
    draft.form_data.pricing_settings = { currency: 'CNY', exchange_rate: 7 }
    applyBulkField(draft, 'pricing_settings.target_margin', 86.5, template)
    applyBulkField(draft, 'pricing_settings.discount', 8.5, template)
    setPriceMode(draft, 'custom', template)
    setPriceMode(draft, 'formula', template)
    expect(draft.form_data.price_mode).toBe('formula')
    expect(getPricingSettings(draft, template)).toMatchObject({
      target_margin: 0.865, discount: 0.85, exchange_rate: 7, currency: 'CNY',
      mode: template === templates[1] ? 'domestic' : 'overseas',
    })
  })

  it('marks new dimensions, SKU specifications and Listing fields as confirmed manual values', () => {
    const draft = product()
    applyBulkField(draft, 'product_length', 120)
    applyBulkField(draft, 'spec_1', 'color:Black')
    applyBulkField(draft, 'listing.bullet_points.2', 'Updated point')
    applyBulkField(draft, 'listing.description', 'Updated description')
    expect(draft.product_length).toMatchObject({ value: 120, source: 'manual', confirmed: true })
    expect(draft.skus.every((sku) => sku.spec_1.value === 'color:Black' && sku.spec_1.source === 'manual')).toBe(true)
    expect(draft.listing.bullet_points.map((bullet) => bullet.value)).toEqual([null, null, 'Updated point', null, null])
    expect(draft.listing.description).toMatchObject({ value: 'Updated description', source: 'manual', confirmed: true })
  })

  it('clears explicit attributes without reverting to old description and deduplicates colors', () => {
    const draft = product()
    draft.listing.description.value = 'Legacy description'
    applyBulkField(draft, 'attributes', null)
    expect(draft.form_data).toHaveProperty('attributes', '')
    applyBulkField(draft, 'component_colors', 'Black, White，Black；Red')
    expect(draft.component_colors).toEqual(['Black', 'White', 'Red'])
    expect(draft.component_colors_source).toBe('manual')
    applyBulkField(draft, 'component_colors', null)
    expect(draft.component_colors).toEqual([])
  })
})
