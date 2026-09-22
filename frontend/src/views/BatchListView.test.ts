import { describe, expect, it } from 'vitest'

describe('批次口径', () => {
  it('分别统计商品数与 SKU 行数', () => {
    const batches = [{ product_count: 3, sku_count: 4 }, { product_count: 1, sku_count: 2 }]
    expect(batches.reduce((sum, item) => sum + item.product_count, 0)).toBe(4)
    expect(batches.reduce((sum, item) => sum + item.sku_count, 0)).toBe(6)
  })
})
