// 以源码契约锁定六图槽位及失败终态，避免界面退回静态加载图标。
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const source = readFileSync(new URL('./SingleImageGenerationView.vue', import.meta.url), 'utf8')
const clientSource = readFileSync(new URL('../api/client.ts', import.meta.url), 'utf8')

describe('单图生图结果区', () => {
  it('显示两张商品主图在内的六个结果位置', () => {
    expect(source).toContain("'00_product_main_plain': '纯白商品主图'")
    expect(source).toContain("'00_product_main_text': '图文商品主图'")
    expect(source).toContain('/ {{ slots.length }}')
    expect(source).toContain("'is-square': productMainSlots.has(slot)")
  })

  it('仅在非终态旋转并为失败图片提供重试按钮', () => {
    expect(source).toContain('v-else-if="!terminal" class="result-pending"')
    expect(source).toContain('class="spinning"')
    expect(source).toContain('v-if="canRetrySlot(slot)"')
    expect(source).toContain("job.value.status === 'failed' && interruptedSlot === slot")
    expect(source).toContain('生成已停止')
  })

  it('商品来源和图片文案语言互相独立并提供三项可选商品文案', () => {
    expect(source).toContain("const productSource = ref<'amazon' | 'taobao'>('amazon')")
    expect(source).toContain('imageTextLanguage: imageTextLanguage.value')
    expect(source).not.toContain("productSource.value === 'taobao' ? 'zh-CN' : imageTextLanguage.value")
    expect(source).not.toContain('v-if="productSource === \'amazon\'"')
    expect(source).toContain("{ label: '淘宝源', value: 'taobao' }")
    expect(source).toContain("{ label: '亚马逊源', value: 'amazon' }")
    expect(source).toContain('v-model="productTitle"')
    expect(source).toContain('v-model="productName"')
    expect(source).toContain('v-model="productInfo"')
  })

  it('把来源、语言及用户文案作为 multipart 字段提交', () => {
    expect(clientSource).toContain("body.append('product_source', payload.productSource)")
    expect(clientSource).toContain("body.append('image_text_language', payload.imageTextLanguage)")
    expect(clientSource).toContain("body.append('product_title', payload.productTitle)")
    expect(clientSource).toContain("body.append('product_name', payload.productName)")
    expect(clientSource).toContain("body.append('product_info', payload.productInfo)")
  })

  it('重试期间阻止双击和其他槽位再次提交', () => {
    expect(source).toContain('if (!job.value || retryingSlot.value) return')
    expect(source.match(/:disabled="retryingSlot !== ''"/g)).toHaveLength(2)
    expect(source).toContain(':loading="retryingSlot === slot"')
  })
})
