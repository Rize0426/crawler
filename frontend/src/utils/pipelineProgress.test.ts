import { describe, expect, it } from 'vitest'
import type { ProductDraft } from '../api/client'
import { productExecutionInfo, productStageLabel } from './pipelineProgress'

const row = (status: ProductDraft['status'], stage_snapshot: ProductDraft['stage_snapshot'] = {}, last_error: string | null = null) =>
  ({ status, stage_snapshot, last_error })

describe('pipeline progress', () => {
  it('shows the actual collection phase and current query', () => {
    const product = row('collecting', { state: 'searching_amazon', search_query: 'courier figurine' })
    expect(productStageLabel(product, {})).toBe('内部候选不足，正在搜索 Amazon')
    expect(productExecutionInfo(product)).toBe('检索词：courier figurine')
  })

  it('keeps the fallback visible while a named image slot is waiting or generating', () => {
    const product = row('generating_images', {
      state: 'requesting', current_image_slot: '03_features_function',
      request_attempt: 1, max_attempts: 3, request_elapsed_seconds: 12,
      reference_mode: 'input_main_only',
      reference_message: 'Amazon 未获得可用参考图，进入无外部参考图生图',
    })
    expect(productStageLabel(product, {})).toBe('生成功能图 · 请求 1/3 · 12s')
    expect(productExecutionInfo(product)).toContain('Amazon 未获得可用参考图')
    product.stage_snapshot!.state = 'waiting_image_slot'
    expect(productStageLabel(product, {})).toBe('等待图片并发位 · 功能图')
    expect(productExecutionInfo(product)).toContain('无外部参考图生图')
  })

  it('retains reference provenance after completion without showing a stale active phase', () => {
    const product = row('completed', {
      state: 'references_ready', reference_message: 'Amazon 已选用 3 张外部参考图',
    })
    expect(productStageLabel(product, { completed: '已完成' })).toBe('已完成')
    expect(productExecutionInfo(product)).toBe('Amazon 已选用 3 张外部参考图')
  })

  it('prioritizes an actual failure over reference information', () => {
    const product = row('failed', { reference_message: '无外部参考图生图' }, '图片服务持续不可用')
    expect(productExecutionInfo(product)).toBe('图片服务持续不可用')
  })
})
