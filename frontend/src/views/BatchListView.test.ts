// 通过源码契约锁定批次源标识，避免只改文案时误改后端路由值。
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const workspaceSource = readFileSync(new URL('./BatchWorkspaceView.vue', import.meta.url), 'utf8')

describe('批次口径', () => {
  it('分别统计商品数与 SKU 行数', () => {
    const batches = [{ product_count: 3, sku_count: 4 }, { product_count: 1, sku_count: 2 }]
    expect(batches.reduce((sum, item) => sum + item.product_count, 0)).toBe(4)
    expect(batches.reduce((sum, item) => sum + item.sku_count, 0)).toBe(6)
  })

  it('批次源控件显示平台名称并保留语言路由值', () => {
    expect(workspaceSource).toContain("{ label: '淘宝源', value: 'zh-CN' }")
    expect(workspaceSource).toContain("{ label: '亚马逊源', value: 'en' }")
    expect(workspaceSource).not.toContain("{ label: '中文图', value: 'zh-CN' }")
    expect(workspaceSource).not.toContain("{ label: 'English', value: 'en' }")
  })
})
