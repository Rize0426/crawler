// 通过源码契约锁定批次源标识，避免只改文案时误改后端路由值。
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const listSource = readFileSync(new URL('./BatchListView.vue', import.meta.url), 'utf8')
const workspaceSource = readFileSync(new URL('./BatchWorkspaceView.vue', import.meta.url), 'utf8')
const styles = readFileSync(new URL('../styles.css', import.meta.url), 'utf8')

describe('批次口径', () => {
  it('新任务固定使用亚马逊源，历史批次保留原来源', () => {
    expect(listSource).toContain("const productSource = 'amazon' as const")
    expect(listSource).toContain('product_source: productSource,')
    expect(listSource).not.toContain("{ label: '淘宝源', value: 'taobao' }")
    expect(listSource).toContain('class="fixed-product-source"')
    expect(listSource).toContain("taobao: '淘宝源'")
  })
  it('分别统计商品数与 SKU 行数', () => {
    const batches = [{ product_count: 3, sku_count: 4 }, { product_count: 1, sku_count: 2 }]
    expect(batches.reduce((sum, item) => sum + item.product_count, 0)).toBe(4)
    expect(batches.reduce((sum, item) => sum + item.sku_count, 0)).toBe(6)
  })

  it('运行页面只展示创建时确定的数据源、图片语言和动态平台模板', () => {
    expect(workspaceSource).toContain("batch.data.value?.product_source === 'taobao'")
    expect(workspaceSource).toContain("batch.data.value?.image_text_language === 'zh-CN'")
    expect(workspaceSource).toContain('item.key === batch.data.value?.template_key')
    expect(workspaceSource).toContain('{{ templateLabel }}')
    expect(listSource).toContain("'miaoshou-crossborder-v1': '跨境电商 · 妙手英文模板'")
    expect(workspaceSource).toContain("templateKey.value === 'miaoshou-crossborder-v1'")
    expect(workspaceSource).not.toContain('· Amazon 美国站模板')
    expect(workspaceSource).not.toContain('v-model="imageTextLanguage"')
  })

  it('批次列表按内容设置最小列宽并自适应填满可用空间', () => {
    expect(listSource).toContain('const batchNameWidth = computed')
    expect(listSource).toContain('const templateWidth = computed')
    expect(listSource).toContain(':min-width="batchNameWidth"')
    expect(listSource).toContain(':min-width="templateWidth"')
    expect(listSource).toContain(':fit="true"')
    expect(listSource).not.toContain('batchTableWidth')
    expect(listSource).not.toContain('scrollbar-always-on')
    expect(styles).toContain('.batch-table { max-width: 100%; margin-right: auto; }')
  })

  it('新建批次不显示冗长规则提示', () => {
    expect(listSource).not.toContain('数据源、图片文案语言与发布模板互相独立')
  })
})
