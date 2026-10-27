import { describe, expect, it, vi } from 'vitest'
import type { ProductDraft } from '../api/client'
import { confirmMissingMainImageFields, missingMainImageFields } from './mainImageFields'

function draft() {
  return {
    title: { value: '中文商品标题' }, spu: { value: 'SPU-1' },
    main_image_title: { value: '河狸盖个章' }, main_image_subtitle: { value: '创意按压摆件' },
    material: { value: 'PLA' }, component_colors: ['棕', '白'],
    product_length: { value: 86 }, product_width: { value: 66 }, product_height: { value: 72 },
  } as ProductDraft
}

describe('main image execution confirmation', () => {
  it('runs without a second dialog when all fields are present', async () => {
    const confirm = vi.fn()
    expect(await confirmMissingMainImageFields([draft()], confirm)).toBe(true)
    expect(confirm).not.toHaveBeenCalled()
  })

  it('reports all missing fields and incomplete dimensions without filling them', async () => {
    const product = draft()
    product.main_image_title.value = ''
    product.main_image_subtitle.value = ' '
    product.material.value = null
    product.component_colors = []
    product.product_width.value = null
    const expected = ['主标题', '副标题', '材质', '组成颜色', '完整长×宽×高']
    expect(missingMainImageFields(product)).toEqual(expected)
    const confirm = vi.fn().mockResolvedValue(undefined)
    expect(await confirmMissingMainImageFields([product], confirm)).toBe(true)
    expect(confirm.mock.calls[0][0]).toContain(expected.join('、'))
    expect(product.product_width.value).toBeNull()
    expect(product.component_colors).toEqual([])
  })

  it.each(['cancel', 'close'])('stops execution on %s', async (action) => {
    const product = draft()
    product.component_colors = []
    expect(await confirmMissingMainImageFields([product], vi.fn().mockRejectedValue(action))).toBe(false)
  })
})
