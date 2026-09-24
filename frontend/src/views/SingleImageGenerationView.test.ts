// 以源码契约锁定五图槽位及失败终态，避免界面退回静态加载图标。
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const source = readFileSync(new URL('./SingleImageGenerationView.vue', import.meta.url), 'utf8')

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
    expect(source).toContain('terminal && resultFor(slot)?.ok === false')
    expect(source).toContain('生成已停止')
  })
})
