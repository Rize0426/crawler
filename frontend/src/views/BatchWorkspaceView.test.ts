// 通过源码契约锁定 SKU 图片开关与按 SKU 分槽逻辑，避免表单重构时恢复旧的全局图片行为。
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const source = readFileSync(new URL('./BatchWorkspaceView.vue', import.meta.url), 'utf8')
const styles = readFileSync(new URL('../styles.css', import.meta.url), 'utf8')

describe('批次 SKU 与规格图片交互', () => {
  it('SKU 图片默认关闭并由变体行显式勾选', () => {
    expect(source).toContain('v-model="sku.upload_sku_image"')
    expect(source).toContain('template.upload_sku_image = false')
    expect(source).toContain('sku.upload_sku_image = sku.upload_sku_image === true')
    expect(source).toContain('上传 SKU 图片')
  })

  it('妙手 SKU 表单独立编辑 SKU 规格名称和规格 1', () => {
    expect(source).toContain('label="SKU规格名称"')
    expect(source).toContain('v-model="sku.sku_spec_name.value"')
    expect(source).toContain('markManual(sku.sku_spec_name)')
    expect(source).toContain('v-model="sku.spec_1.value"')
    expect(source).toContain('sku.sku_spec_name.warnings')
  })

  it('规格图片按三个 SKU 槽位管理', () => {
    for (const role of ['spec_1_image', 'spec_2_image', 'spec_3_image']) {
      expect(source).toContain(role)
    }
    expect(source).toContain('const duplicates = localDraft.value.assets.filter')
    expect(source).toContain("asset.sku_id === target.sku_id && asset.role === target.role")
    expect(source).toContain('duplicates.forEach')
    expect(source).toContain('if (slotAssets.length > 1)')
    expect(source).toContain('张，请重新选择')
    expect(source).not.toContain("if (role === 'spec_2_image')")
  })

  it('专用图片可选择对应 SKU', () => {
    expect(source).toContain('placeholder="选择对应 SKU"')
    expect(source).toContain("target.sku_id = typeof skuId === 'string' && skuId ? skuId : null")
  })

  it('删除 SKU 时将其专用图片移至其他并解除关联', () => {
    expect(source).toContain('const linkedAssets = localDraft.value.assets.filter((asset) => asset.sku_id === sku.id)')
    expect(source).toContain('const dedicatedAssets = linkedAssets.filter((asset) => slottedAssetRoles.has(asset.role))')
    expect(source).toContain('张 SKU/规格专用图片关联此 SKU，删除后将移至“其他”并取消 SKU 关联。')
    expect(source).toMatch(/linkedAssets\.forEach\(\(asset\) => \{\s+if \(slottedAssetRoles\.has\(asset\.role\)\) asset\.role = 'other'\s+asset\.sku_id = null\s+\}\)/)
    expect(source).not.toContain('删除并转为公共图片')
  })

  it('窄屏下 SKU 操作和图片槽位不会撑出容器', () => {
    expect(styles).toContain('@media (max-width: 600px)')
    expect(styles).toContain('.sku-row-actions { flex: 1 1 100%; justify-content: space-between; }')
    expect(styles).toContain('.asset-grid { grid-template-columns: minmax(0, 1fr); }')
  })

  it('结果中心按槽位展示完整图片并支持同商品图册预览', () => {
    expect(source).toContain('productImages.slots')
    expect(source).toContain('generatedCount(productImages)')
    expect(source).toContain('openGeneratedPreview(productImages, slot.slot)')
    expect(source).toContain('generatedPreviewImages')
    expect(source).toContain('moveGeneratedPreview(-1)')
    expect(source).toContain('moveGeneratedPreview(1)')
    expect(source).toContain('浏览器加载失败，可下载原图后检查')
    expect(styles).toContain('object-fit: contain')
    expect(styles).not.toContain('.batch-image-item img { width: 160px; aspect-ratio: 16 / 9; object-fit: cover;')
    expect(source).toContain('<el-collapse v-model="expandedResultProducts">')
    expect(source).toContain('v-if="expandedResultProducts.includes(productImages.product_id)"')
    expect(source).toContain('productBlockerCount(productImages.product_id)')
  })

  it('妙手结果提供六图和独立命名的抖音与小红书下载入口', () => {
    expect(source).toContain("isMiaoshouForm ? '下载抖音妙手 XLSX' : '下载 Amazon 批量导入 XLSX'")
    expect(source).toContain('下载小红书妙手 ZIP')
    expect(source).toContain("isDomesticMiaoshou ? '重新导出抖音与小红书' : '重新生成最新 XLSX'")
    expect(source).toContain('v-if="isMiaoshouForm || isAmazonForm"')
    expect(source).not.toContain('result.csv')
    expect(source).toContain('productImages.expected_count')
  })

  it('导入未全部完成时前后两层阻止启动', () => {
    expect(source).toContain("!['completed', 'cancelled'].includes(item.status)")
    expect(source).toContain('if (importsBlockRun.value)')
    expect(source).toContain('|| importsBlockRun')
  })
})
