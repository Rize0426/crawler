import type { ProductDraft } from '../api/client'

type ProgressProduct = Pick<ProductDraft, 'status' | 'stage_snapshot' | 'last_error'>

const referencePhases: Record<string, string> = {
  resolving_queries: '整理商品检索词',
  searching_index: '检索内部商品库',
  searching_amazon: '内部候选不足，正在搜索 Amazon',
  searching_taobao: '正在搜索淘宝',
  candidates_collected: '商品候选采集完成',
  preparing_references: '下载并筛选参考图',
  references_ready: '外部参考图已就绪，准备生图',
  generating_without_references: '未获得可用参考图，进入无外部参考图生图',
  preparing_inputs: '准备商品主图',
  local_compositing: '本地合成妙手主图',
}

const slotNames: Record<string, string> = {
  '00_product_main_text': '图文主图',
  '00_product_main_plain': '白底主图',
  '01_lifestyle_atmosphere': '场景图',
  '02_detail_closeup': '细节图',
  '03_features_function': '功能图',
  '04_dimensions_specs': '尺寸图',
}

export function productStageLabel(product: ProgressProduct, statusLabels: Record<string, string>): string {
  const snapshot = product.stage_snapshot ?? {}
  const fallback = statusLabels[product.status] ?? product.status
  if (!['collecting', 'generating_images'].includes(product.status)) return fallback
  if (snapshot.state && referencePhases[snapshot.state]) {
    if (snapshot.state === 'generating_without_references') return snapshot.reference_message || referencePhases[snapshot.state]
    return referencePhases[snapshot.state]
  }
  if (product.status !== 'generating_images') return fallback
  if (snapshot.state === 'awaiting_subject_review') return '四张详情图已生成，等待主体复核'
  if (snapshot.state === 'subject_reviewing') return '四张详情图主体复核中'
  if (snapshot.state === 'subject_review_retry_wait') return '主体复核服务异常，等待重试'
  const slot = snapshot.current_image_slot
  const name = slot ? slotNames[slot] ?? slot : ''
  if (snapshot.state === 'subject_retry_queued') return `主体错误，等待换策略重生${name ? ` · ${name}` : ''}`
  if (!slot) return fallback
  if (snapshot.state === 'waiting_image_slot') return `等待图片并发位 · ${name}`
  if (snapshot.state === 'retrying') return `重试${name} · ${snapshot.request_attempt ?? 1}/${snapshot.max_attempts ?? 1}`
  const attempt = snapshot.request_attempt && snapshot.max_attempts
    ? ` · 请求 ${snapshot.request_attempt}/${snapshot.max_attempts}` : ''
  const elapsed = snapshot.request_elapsed_seconds ? ` · ${snapshot.request_elapsed_seconds}s` : ''
  const progress = typeof snapshot.progress === 'number' ? ` · ${snapshot.progress}%` : ''
  return `生成${name}${progress}${attempt}${elapsed}`
}

export function productExecutionInfo(product: ProgressProduct): string {
  if (product.last_error) return product.last_error
  const snapshot = product.stage_snapshot ?? {}
  if (product.status === 'collecting' && snapshot.search_query
    && ['searching_index', 'searching_amazon'].includes(snapshot.state ?? '')) return `检索词：${snapshot.search_query}`
  return snapshot.reference_message || '暂无异常'
}
