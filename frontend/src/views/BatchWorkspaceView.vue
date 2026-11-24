<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import {
  ElAlert,
  ElButton,
  ElCheckbox,
  ElCollapse,
  ElCollapseItem,
  ElDialog,
  ElEmpty,
  ElForm,
  ElFormItem,
  ElIcon,
  ElInput,
  ElInputNumber,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElSelect,
  ElSegmented,
  ElTabPane,
  ElTable,
  ElTableColumn,
  ElTabs,
  ElTag,
  ElTooltip,
  ElUpload,
  type UploadFile,
  type UploadInstance,
} from 'element-plus'
import { AlertCircle, ArrowLeft, Check, CheckCircle2, ChevronDown, ChevronLeft, ChevronRight, ChevronUp, Clipboard, Download, Eye, FileCheck2, LoaderCircle, Play, Plus, RotateCcw, Save, Trash2, Upload, X } from 'lucide-vue-next'
import { api, type ArtifactPreview, type BatchDetail, type GeneratedImage, type GeneratedImageProduct, type ImportRecord, type ProductDraft, type ValidationIssue, type XiaohongshuSettings } from '../api/client'
import { useWorkspaceStore } from '../stores/workspace'
import { confirmMissingMainImageFields } from '../utils/mainImageFields'
import { copyText } from '../utils/clipboard'
import { productExecutionInfo, productStageLabel } from '../utils/pipelineProgress'
import { applyBulkField, bulkFieldDefinitions, bulkValueError, defaultCustomPricing, draftFingerprint, getPricingSettings, maxSpecDimensions, priceModeOptions, setPriceMode, type BulkField } from '../utils/productEditing'
import PageHeader from '../components/PageHeader.vue'
import StatusBadge from '../components/StatusBadge.vue'
import WorkspaceHelp from '../components/WorkspaceHelp.vue'
import UnsavedChangesDialog from '../components/UnsavedChangesDialog.vue'

const route = useRoute()
const router = useRouter()
const store = useWorkspaceStore()
const queryClient = useQueryClient()
const batchId = computed(() => String(route.params.batchId ?? ''))
const localDraft = ref<ProductDraft | null>(null)
const draftCache = ref<Record<string, ProductDraft>>({})
const draftBaselines = ref<Record<string, string>>({})
const savingDrafts = ref(false)
const unsavedDialog = ref<InstanceType<typeof UnsavedChangesDialog> | null>(null)
const bulkDialog = ref(false)
const bulkProductIds = ref<string[]>([])
const bulkField = ref<BulkField>('title_prefix')
const bulkValue = ref('')
const bulkNumber = ref<number | null>(100)
const bulkClear = ref(false)
const dirtyProductIds = computed(() => Object.keys(draftCache.value).filter((id) => (
  draftFingerprint(draftCache.value[id]) !== draftBaselines.value[id]
)))
const hasUnsavedChanges = computed(() => dirtyProductIds.value.length > 0 || xiaohongshuDirty.value)
const uploadFiles = ref<File[]>([])
const uploadDialog = ref(false)
const showFinishedImports = ref(false)
const importDetailsOpen = ref(false)
const editorRef = ref<HTMLElement | null>(null)
const processingDialog = ref(false)
const processingFiles = ref<File[]>([])
const processingUploadRef = ref<UploadInstance | null>(null)
const uploadRef = ref<UploadInstance | null>(null)
const conflictMessage = ref('')
const conflictProductId = ref('')
const retryingProductId = ref('')
const retryingImageKeys = ref(new Set<string>())
const approvingSubjectProductId = ref('')
const imageProgressNow = ref(Date.now())
const imageProgressTimer = setInterval(() => { imageProgressNow.value = Date.now() }, 1000)
const refreshingExport = ref(false)
const validationIssues = ref<ValidationIssue[]>([])
const validationDialog = ref(false)
const titleReviewDialog = ref(false)
const titleReviewInput = ref({ title: '', mainTitle: '' })
const titleReviewError = ref('')
const validationPending = ref(false)
const highlightedField = ref<HTMLElement | null>(null)
const blockingIssues = computed(() => validationIssues.value.filter((issue) => issue.level === 'error'))
const preparationWarnings = computed(() => validationIssues.value.filter((issue) => issue.level !== 'error'))
const validationSummary = computed(() => blockingIssues.value.length
  ? `还有 ${blockingIssues.value.length} 个运行阻塞项`
  : '没有运行阻塞项')
const previewVisible = ref(false)
const previewLoading = ref(false)
const previewName = ref('')
const artifactPreview = ref<ArtifactPreview | null>(null)
const generatedPreviewVisible = ref(false)
const generatedPreviewProductId = ref('')
const generatedPreviewIndex = ref(0)
const failedGeneratedImageUrls = ref(new Set<string>())
const expandedResultProducts = ref<string[]>([])
const initializedResultBatchId = ref('')
const runPending = ref(false)
const assetPending = ref(false)
const translationPending = ref(false)
const deletingAssetId = ref('')
const assetInput = ref<HTMLInputElement | null>(null)
const assetUploadTarget = ref<{ productId: string; role: string } | null>(null)
let eventSource: EventSource | null = null
const eventsConnected = ref(false)
let eventReconnectTimer: ReturnType<typeof setTimeout> | undefined
let disposed = false

function cloneDraft(product: ProductDraft): ProductDraft {
  // Vue Query 返回的响应可能被包装为 Proxy，JSON 契约克隆可避免 structuredClone 的 DataCloneError。
  const draft = JSON.parse(JSON.stringify(product)) as ProductDraft
  // 兼容旧批次与尚未更新的 OpenAPI 快照，确保新增字段在页面内具有稳定默认值。
  draft.stage_snapshot = draft.stage_snapshot || {}
  draft.generation_snapshot = draft.generation_snapshot || {}
  const defaultField = (value: string | null) => ({
    value, source: 'default' as const, source_file: null, confidence: 1, confirmed: false, warnings: [],
  })
  draft.main_image_title ??= defaultField(null)
  draft.main_image_subtitle ??= defaultField('创意玩具')
  draft.material ??= defaultField('PLA')
  draft.component_colors ??= []
  draft.component_colors_source ??= 'default'
  draft.form_data.price_mode ??= defaultCustomPricing(draft, batch.data.value?.template_key ?? '') ? 'custom' : 'formula'
  if (batch.data.value?.template_key === 'douyin-miaoshou-v1') {
    draft.form_data.xiaohongshu = { size: 'XL', weight_grams: 1000,
      ...(draft.form_data.xiaohongshu as Record<string, unknown> ?? {}) }
  }
  if (batch.data.value?.template_key === 'miaoshou-crossborder-v1') {
    if (!Object.prototype.hasOwnProperty.call(draft.form_data, 'attributes')) {
      draft.form_data.attributes = draft.listing.description.value
        || draft.form_data.description_zh || draft.form_data.product_info || ''
    }
    if (draft.weight.value === null && draft.weight.source !== 'manual') {
      draft.weight = { ...draft.weight, value: 1, source: 'default' }
    }
  }
  draft.skus.forEach((sku) => {
    sku.upload_sku_image = sku.upload_sku_image === true
    sku.sku_spec_name = sku.sku_spec_name || {
      value: null, source: 'default', source_file: null, confidence: 0, confirmed: false, warnings: [],
    }
  })
  draft.assets.forEach((asset) => {
    asset.origin = asset.origin || 'upload'
    asset.slot = asset.slot || null
    asset.sku_labels = Array.isArray(asset.sku_labels)
      ? asset.sku_labels.filter((label) => typeof label === 'string' && label.trim())
      : []
  })
  return draft
}

const hasBatchId = computed(() => Boolean(batchId.value.trim()))
const batch = useQuery({
  queryKey: computed(() => ['batch', batchId.value]),
  queryFn: () => api.getBatch(batchId.value),
  enabled: hasBatchId,
  refetchInterval: computed(() => eventsConnected.value ? false : 10000),
})
const templates = useQuery({ queryKey: ['platform-templates'], queryFn: api.listPlatformTemplates })
const artifacts = useQuery({ queryKey: computed(() => ['artifacts', batchId.value]), queryFn: () => api.listArtifacts(batchId.value), enabled: computed(() => hasBatchId.value && store.activeTab === 'results') })
const blockers = useQuery({ queryKey: computed(() => ['blockers', batchId.value]), queryFn: () => api.listBlockers(batchId.value), enabled: computed(() => hasBatchId.value && store.activeTab === 'results') })
const generatedImages = useQuery({
  queryKey: computed(() => ['generated-images', batchId.value]),
  queryFn: () => api.listGeneratedImages(batchId.value),
  enabled: hasBatchId,
  refetchInterval: computed(() => {
    const batchActive = ['queued', 'running'].includes(batch.data.value?.status ?? '')
    return (query: { state: { data: unknown } }) => {
      const payload = query.state.data as { products?: GeneratedImageProduct[] } | undefined
      return batchActive
        || payload?.products?.some((product) => product.slots.some((slot) => (
          ['queued', 'waiting_slot', 'running', 'review_pending'].includes(slot.task_status ?? 'pending')
          || ['awaiting_subject_review', 'subject_reviewing', 'subject_review_retry_wait', 'subject_retry_queued'].includes(slot.progress?.state ?? '')
        )))
        ? 2500 : false
    }
  }),
})
const importJobs = useQuery({
  queryKey: computed(() => ['imports', batchId.value]),
  queryFn: () => api.listImports(batchId.value),
  enabled: hasBatchId,
  refetchInterval: (query) => (query.state.data as ImportRecord[] | undefined)?.some((item) => ['pending', 'parsing', 'waiting_rate_limit'].includes(item.status)) ? 2500 : false,
})
const products = computed(() => batch.data.value?.products ?? [])
const selectedTemplate = computed(() => (templates.data.value ?? []).find(
  (item) => item.key === batch.data.value?.template_key,
))
const templateLabel = computed(() => selectedTemplate.value?.label ?? batch.data.value?.template_key ?? '平台模板')
const templateKey = computed(() => batch.data.value?.template_key ?? '')
const isCrossborder = computed(() => templateKey.value === 'miaoshou-crossborder-v1')
const isDomesticMiaoshou = computed(() => templateKey.value === 'douyin-miaoshou-v1')
const isMiaoshouForm = computed(() => isDomesticMiaoshou.value || isCrossborder.value)
const isAmazonForm = computed(() => templateKey.value === 'amazon-us-v1')
const isOverseasPricing = computed(() => isCrossborder.value || isAmazonForm.value)
const specDimensions = computed(() => maxSpecDimensions(templateKey.value, selectedTemplate.value?.max_spec_dimensions))
const xiaohongshuExport = useQuery({
  queryKey: computed(() => ['xiaohongshu-export', batchId.value]),
  queryFn: () => api.getXiaohongshuExport(batchId.value),
  enabled: computed(() => hasBatchId.value && isDomesticMiaoshou.value),
})
const xiaohongshuSettings = ref<XiaohongshuSettings | null>(null)
const xiaohongshuDirty = ref(false)
const savingXiaohongshu = ref(false)
watch(batchId, () => { xiaohongshuSettings.value = null; xiaohongshuDirty.value = false })
watch(() => xiaohongshuExport.data.value, (value) => {
  if (value && !xiaohongshuDirty.value) xiaohongshuSettings.value = { ...value.settings }
})
const xiaohongshuStatus = computed(() => ({ pending: '尚未导出', stale: '数据已更新，待重新导出', ready: '可下载', partial: '部分商品可下载', blocked: '存在阻塞', failed: '打包失败' })[xiaohongshuExport.data.value?.status ?? 'pending'])
const visibleArtifacts = computed(() => artifacts.data.value ?? [])
const xiaohongshuPackages = computed(() => visibleArtifacts.value.filter((artifact) => (
  artifact.kind.startsWith('xiaohongshu_package_')
)))
const currentXiaohongshuFilenames = computed(() => new Set(
  xiaohongshuExport.data.value?.packages.map((item) => item.filename) ?? [],
))
const isCurrentXiaohongshuPackage = (artifact: { filename?: string }) => (
  Boolean(artifact.filename && currentXiaohongshuFilenames.value.has(artifact.filename))
)
const xiaohongshuNeedsRefresh = computed(() => (
  isDomesticMiaoshou.value
  && !xiaohongshuPackages.value.some((artifact) => isCurrentXiaohongshuPackage(artifact))
))
const xiaohongshuExportGuide = computed(() => {
  const status = xiaohongshuExport.data.value?.status ?? 'pending'
  if (status === 'failed') {
    return { title: '小红书压缩包打包失败', description: '旧压缩包会保留在下方，但当前版本不能下载。点击“重新导出抖音与小红书”重试；仍失败时查看小红书导出报告或服务日志。', type: 'error' as const }
  }
  if (status === 'blocked') {
    return { title: '当前没有可下载的小红书压缩包', description: '请先查看商品阻塞项，补齐小红书公共信息、商品字段或缺失图片，再重新导出。旧压缩包仍会列在下方，但不能代表当前数据。', type: 'warning' as const }
  }
  if (status === 'partial') {
    return { title: '小红书压缩包仅包含可导出的商品', description: '部分商品未通过小红书导出校验。查看商品阻塞项修复后重新导出；已生成的压缩包仍可下载。', type: 'warning' as const }
  }
  if (xiaohongshuNeedsRefresh.value) {
    return { title: status === 'stale' ? '小红书压缩包已过期' : '本批次还没有可用的小红书压缩包', description: '过期的旧压缩包会继续显示以便识别，但下载可能被拒绝。确认商品和公共信息已保存后，点击“重新导出抖音与小红书”生成当前版本。', type: 'info' as const }
  }
  return null
})
function xiaohongshuOverride(key: string) {
  return computed({
    get: () => String((localDraft.value?.form_data.xiaohongshu as Record<string, unknown> | undefined)?.[key] ?? ''),
    set: (value: string) => {
      if (!localDraft.value) return
      const overrides = { ...(localDraft.value.form_data.xiaohongshu as Record<string, unknown> ?? {}) }
      if (value.trim()) overrides[key] = value.trim()
      else delete overrides[key]
      localDraft.value.form_data.xiaohongshu = overrides
    },
  })
}
const xiaohongshuCategory = xiaohongshuOverride('category')
const xiaohongshuSize = xiaohongshuOverride('size')
const xiaohongshuBrand = xiaohongshuOverride('brand')
const xiaohongshuFreight = xiaohongshuOverride('freight_template')
const xiaohongshuLogistics = xiaohongshuOverride('logistics_plan')
const xiaohongshuReturnPolicy = xiaohongshuOverride('return_policy')
const xiaohongshuWeight = computed({
  get: () => Number((localDraft.value?.form_data.xiaohongshu as Record<string, unknown> | undefined)?.weight_grams ?? 1000),
  set: (value: number | undefined) => {
    if (!localDraft.value) return
    localDraft.value.form_data.xiaohongshu = {
      ...(localDraft.value.form_data.xiaohongshu as Record<string, unknown> ?? {}), weight_grams: value ?? 1000,
    }
  },
})
const priceMode = computed({
  get: () => !localDraft.value || defaultCustomPricing(localDraft.value, templateKey.value) ? 'custom' : 'formula',
  set: (value: string) => {
    if (!localDraft.value) return
    setPriceMode(localDraft.value, value, templateKey.value)
  },
})
const automaticPricing = computed(() => Boolean(localDraft.value) && priceMode.value === 'formula')
const pricingSettings = computed(() => getPricingSettings(localDraft.value, templateKey.value))
function setSkuPrice(sku: ProductDraft['skus'][number], value: number | undefined) {
  if (!localDraft.value || editingLocked.value) return
  priceMode.value = 'custom'
  sku.price.value = value ?? null
  markManual(sku.price)
}
function setPricingSetting(key: string, value: unknown) {
  if (localDraft.value) localDraft.value.form_data.pricing_settings = { ...pricingSettings.value, [key]: value }
}
const pricingMargin = computed({
  get: () => Math.round(Number(pricingSettings.value.target_margin) * 10000) / 100,
  set: (value: number) => setPricingSetting('target_margin', value / 100),
})
const pricingExchangeRate = computed({
  get: () => Number(pricingSettings.value.exchange_rate),
  set: (value: number) => setPricingSetting('exchange_rate', value),
})
const pricingDiscount = computed({
  get: () => Number(pricingSettings.value.discount) * 10,
  set: (value: number) => setPricingSetting('discount', value / 10),
})
const pricingCurrency = computed({
  get: () => String(pricingSettings.value.currency),
  set: (value: string) => setPricingSetting('currency', value),
})
const pricingDimensions = computed(() => [
  localDraft.value?.product_length.value,
  localDraft.value?.product_width.value,
  localDraft.value?.product_height.value,
])
const validPricingDimensions = computed(() => pricingDimensions.value.every(
  (value) => typeof value === 'number' && Number.isFinite(value) && value > 0,
))
const pricingPreview = useQuery({
  queryKey: computed(() => ['product-pricing', localDraft.value?.id, ...pricingDimensions.value, pricingSettings.value]),
  queryFn: () => api.previewProductPricing(pricingDimensions.value as [number, number, number], pricingSettings.value),
  enabled: computed(() => automaticPricing.value && validPricingDimensions.value),
  retry: false,
})
const pricingError = computed(() => {
  if (!validPricingDimensions.value) return '请补充完整且大于零的商品长、宽、高（mm）'
  return pricingPreview.error.value?.message ?? ''
})
watch([() => pricingPreview.data.value, automaticPricing, validPricingDimensions, () => localDraft.value?.skus.length, () => pricingPreview.error.value], ([pricing, automatic, valid, , error]) => {
  if (!automatic || !localDraft.value) return
  if (valid && !pricing && !error) return
  for (const sku of localDraft.value.skus) sku.price.value = valid && pricing && !error ? Number(pricing.final_price) : null
}, { immediate: true })
const resultFileLabel = computed(() => isCrossborder.value ? '妙手跨境批量导入 XLSX' : isMiaoshouForm.value ? '妙手批量导入 XLSX' : 'Amazon 批量导入 XLSX')
const imageStrategyLabels: Record<string, string> = {
  'en-six-v1': '英文六图（旧版）',
  'en-six-v2': '英文六图 · 1024×1024 · 每张 ≤2 MB',
  'zh-cn-six-v1': '中文六图',
  'zh-cn-six-v2': '中文六图',
  'amazon-detail-four-v1': 'Amazon 四图',
  'legacy-four-v1': '历史四图',
}
const imageStrategyLabel = (version: string) => imageStrategyLabels[version] ?? '历史图片'
const miaoshouAttributes = computed({
  get: () => {
    const formData = localDraft.value?.form_data ?? {}
    const value = Object.prototype.hasOwnProperty.call(formData, 'attributes')
      ? formData.attributes
      : formData.selling_points ?? formData.material ?? ''
    return Array.isArray(value)
      ? value.map((item) => String(item).trim()).filter(Boolean).join('；')
      : String(value ?? '')
  },
  set: (value: string) => {
    if (localDraft.value) localDraft.value.form_data.attributes = value
  },
})
const dimensionDetails = computed({
  get: () => String(localDraft.value?.form_data.dimension_details ?? ''),
  set: (value: string) => {
    if (localDraft.value) localDraft.value.form_data.dimension_details = value
  },
})
const crossborderCategory = computed({
  get: () => String(localDraft.value?.form_data.source_category ?? ''),
  set: (value: string) => {
    if (localDraft.value) localDraft.value.form_data.source_category = value
  },
})
const crossborderCopyError = computed(() => String(localDraft.value?.form_data._crossborder_copy_error ?? ''))
const amazonCopyError = computed(() => String(localDraft.value?.form_data._amazon_copy_error ?? ''))
const generatedProducts = computed<GeneratedImageProduct[]>(() => generatedImages.data.value?.products ?? [])
const canRefreshExport = computed(() => (
  (isMiaoshouForm.value || isAmazonForm.value)
  && products.value.length > 0
  && products.value.every((product) => ['completed', 'completed_with_blockers', 'failed', 'cancelled'].includes(product.status))
  && retryingImageKeys.value.size === 0
  && !generatedProducts.value.some((product) => product.slots.some((slot) => (
    ['queued', 'waiting_slot', 'running', 'blocked', 'review_pending'].includes(slot.task_status ?? 'pending')
    || ['awaiting_subject_review', 'subject_reviewing', 'subject_review_retry_wait', 'subject_retry_queued'].includes(slot.progress?.state ?? '')
  )))
))
const productById = computed(() => new Map(products.value.map((product) => [product.id, product])))
const productDisplayName = (productId?: string | null) => {
  if (!productId) return '批次汇总'
  const product = productById.value.get(productId)
  return String(product?.title.value || product?.spu.value || '未命名商品')
}
const productSpu = (productId: string) => String(productById.value.get(productId)?.spu.value || '未填写 SPU')
const productBlockerCount = (productId: string) => (
  blockers.data.value ?? []
).filter((item) => item.product_id === productId).reduce((count, item) => count + (item.issue_count ?? 1), 0)
const productStatus = (productId: string) => productById.value.get(productId)?.status ?? 'draft'
const stageProgressLabel = (product: unknown) => productStageLabel(product as ProductDraft, statusLabel)
const executionInfo = (product: unknown) => productExecutionInfo(product as ProductDraft)
function imageForSlot(productImages: GeneratedImageProduct, slot: string) {
  return productImages.images.find((image) => image.slot === slot)
}
function orderedGeneratedImages(productImages: GeneratedImageProduct) {
  return productImages.slots
    .map((slot) => imageForSlot(productImages, slot.slot))
    .filter((image): image is GeneratedImage => Boolean(image))
}
function generatedCount(productImages: GeneratedImageProduct) {
  return productImages.slots.filter((slot) => imageForSlot(productImages, slot.slot)).length
}
function imageSlotCanRetry(productImages: GeneratedImageProduct, slot: GeneratedImageProduct['slots'][number]) {
  return batch.data.value?.status !== 'cancelled'
    && !activeProductStatuses.has(productStatus(productImages.product_id))
    && !retryingImageKeys.value.has(`${productImages.product_id}:${slot.slot}`)
    && !['queued', 'waiting_slot', 'running', 'blocked', 'review_pending'].includes(slot.task_status ?? 'pending')
}
function subjectReviewCanApprove(productImages: GeneratedImageProduct) {
  if (batch.data.value?.status === 'cancelled' || activeProductStatuses.has(productStatus(productImages.product_id))) return false
  const decisions = productImages.slots.map((slot) => slot.subject_review?.decision).filter(Boolean)
  return decisions.some((decision) => decision === 'uncertain' || decision === 'unavailable')
    && !decisions.some((decision) => decision === 'fail')
}
function imageSlotIsActive(productId: string, slot: GeneratedImageProduct['slots'][number]) {
  const activeReviewStates = new Set([
    'awaiting_subject_review', 'subject_reviewing', 'subject_review_retry_wait', 'subject_retry_queued',
  ])
  return retryingImageKeys.value.has(`${productId}:${slot.slot}`)
    || ['queued', 'waiting_slot', 'running', 'review_pending'].includes(slot.task_status ?? '')
    || activeReviewStates.has(slot.progress?.state ?? '')
}
function imageProcessingPreviewLabel(slot: GeneratedImageProduct['slots'][number]) {
  if (['queued', 'waiting_product_slot', 'preparing_inputs', 'preparing_references', 'waiting_image_slot', 'requesting', 'retrying', 'rate_limit_wait', 'vision_retry_wait', 'subject_retry_queued', 'uploading_retry'].includes(slot.progress?.state ?? '')) {
    return '当前展示上次生成的图片'
  }
  if (slot.progress?.subject_retry_strategy) return '当前展示换策略生成的候选图，尚待复核'
  return '当前展示已生成图片，尚待主体复核'
}
function imageSlotProgressLabel(productId: string, slot: GeneratedImageProduct['slots'][number], hasImage: boolean) {
  if (retryingImageKeys.value.has(`${productId}:${slot.slot}`)) return '正在提交重试'
  const progress = slot.progress
  const state = progress?.state
  const stateLabels: Record<string, string> = {
    queued: '已排队', waiting_product_slot: '等待同商品其他图片完成',
    preparing_inputs: '准备商品主图', local_compositing: '本地合成妙手主图', preparing_references: '准备参考图', waiting_image_slot: '等待图片服务并发位',
    references_ready: '参考图已就绪', generating_without_references: '无外部参考图生图',
    requesting: progress?.subject_retry_strategy ? '主体错误，换策略重新生成' : '模型生成中',
    retrying: '请求异常，自动重试中', image_generated: '图片已生成，正在处理',
    awaiting_subject_review: '图片已生成，等待四图主体复核',
    subject_reviewing: '四张详情图主体复核中',
    subject_review_retry_wait: '主体复核服务异常，等待重试',
    subject_retry_queued: '主体错误，等待换策略重生',
    subject_review_passed: '主体复核通过',
    subject_review_uncertain: '主体复核不确定，已停止自动上传',
    subject_review_failed: '换策略重生后主体仍不一致',
    subject_review_unavailable: '主体复核服务不可用，图片已保留，待人工确认',
    awaiting_manual_subject_review: '图片已保留，待人工确认主体后继续',
    uploading_retry: '上传 OSS 并验证访问', rate_limit_wait: '图片服务繁忙，等待重试',
    vision_retry_wait: '视觉服务连接失败，等待重试',
  }
  if (state && stateLabels[state]) {
    const request = progress?.request_attempt && progress.max_attempts
      ? ` · 请求 ${progress.request_attempt}/${progress.max_attempts}` : ''
    const startedAt = Date.parse(progress?.phase_started_at ?? '')
    const elapsed = Number.isFinite(startedAt)
      ? Math.max(0, Math.floor((imageProgressNow.value - startedAt) / 1000))
      : progress?.request_elapsed_seconds ?? 0
    return `${stateLabels[state]}${request}${elapsed && imageSlotIsActive(productId, slot) ? ` · ${elapsed}s` : ''}`
  }
  if (slot.task_status === 'failed') return slot.error_message || '生成失败'
  if (slot.task_status === 'cancelled') return slot.error_message || '已停止'
  if (slot.task_status === 'succeeded') return slot.attempt && slot.attempt > 1 ? '重试已完成' : '生成已完成'
  if (slot.task_status === 'blocked') return '等待前序图片完成'
  const label = (
    slot.task_status === 'queued' ? '已排队'
      : slot.task_status === 'waiting_slot' ? '等待同商品其他图片完成'
        : slot.task_status === 'running' ? '生成中'
          : hasImage ? '图片可用' : '等待生成'
  )
  const request = progress?.request_attempt && progress.max_attempts
    ? ` · 请求 ${progress.request_attempt}/${progress.max_attempts}` : ''
  const startedAt = Date.parse(progress?.phase_started_at ?? '')
  const elapsed = Number.isFinite(startedAt)
    ? Math.max(0, Math.floor((imageProgressNow.value - startedAt) / 1000))
    : progress?.request_elapsed_seconds ?? 0
  return `${label}${request}${elapsed ? ` · ${elapsed}s` : ''}`
}
const generatedPreviewImages = computed(() => {
  const product = generatedProducts.value.find((item) => item.product_id === generatedPreviewProductId.value)
  return product ? orderedGeneratedImages(product) : []
})
const generatedPreviewImage = computed(() => generatedPreviewImages.value[generatedPreviewIndex.value])
function openGeneratedPreview(productImages: GeneratedImageProduct, slot: string) {
  const images = orderedGeneratedImages(productImages)
  const index = images.findIndex((image) => image.slot === slot)
  if (index < 0) return
  generatedPreviewProductId.value = productImages.product_id
  generatedPreviewIndex.value = index
  generatedPreviewVisible.value = true
}
function moveGeneratedPreview(offset: number) {
  const count = generatedPreviewImages.value.length
  if (count) generatedPreviewIndex.value = (generatedPreviewIndex.value + offset + count) % count
}
function markGeneratedImageFailed(url: string) {
  failedGeneratedImageUrls.value = new Set([...failedGeneratedImageUrls.value, url])
}
const selected = computed(() => products.value.find((item) => item.id === store.selectedProductId) ?? products.value[0])
// 排队与执行期间保持本次确认输入不变，防止后续保存使不同阶段读取不同版本。
const activeProductStatuses = new Set(['queued', 'collecting', 'ranking', 'generating_copy', 'generating_images', 'uploading_assets', 'exporting'])
const activeImageTaskStatuses = new Set(['queued', 'waiting_slot', 'running', 'review_pending'])
const activeImageReviewStates = new Set(['awaiting_subject_review', 'subject_reviewing', 'subject_review_retry_wait', 'subject_retry_queued'])
const imageExecutionActive = computed(() => generatedProducts.value.some((product) => (
  product.slots.some((slot) => activeImageTaskStatuses.has(slot.task_status ?? ''))
  || product.slots.some((slot) => activeImageReviewStates.has(slot.progress?.state ?? ''))
)))
const executionActive = computed(() => (
  ['queued', 'running'].includes(batch.data.value?.status ?? '')
  || products.value.some((product) => activeProductStatuses.has(product.status))
  || imageExecutionActive.value
))
const editingLocked = computed(() => runPending.value || savingDrafts.value || executionActive.value || assetPending.value || translationPending.value)
const titleExtraction = computed(() => localDraft.value?.form_data._processing_extraction as {
  title_verification?: {
    status?: string; reason?: string; source_sha256?: string; selected_text?: string
    readings?: { text?: string; confidence?: number }[]
  }
  title_block?: { text?: string; selected_text?: string }
} | undefined)
const hasTitleReview = computed(() => ['mismatch', 'uncertain', 'unavailable'].includes(
  titleExtraction.value?.title_verification?.status ?? '',
))
const titleReviewFields = computed(() => {
  const draft = localDraft.value
  if (!draft) return []
  return isAmazonForm.value ? [draft.title] : [draft.title, draft.main_image_title]
})
const titleReviewHasValues = computed(() => titleReviewFields.value.length > 0
  && titleReviewFields.value.every((field) => String(field.value ?? '').trim()))
const titleReviewInputValid = computed(() => Boolean(titleReviewInput.value.title.trim())
  && (!isMiaoshouForm.value || Boolean(titleReviewInput.value.mainTitle.trim())))
const titleReviewPending = computed(() => hasTitleReview.value && Boolean(localDraft.value)
  && (!titleReviewHasValues.value || !titleReviewFields.value.every((field) => field.source === 'manual' || field.confirmed)))
const titleSourceAssets = computed(() => {
  const assets = localDraft.value?.assets.filter((asset) => asset.valid) ?? []
  const source = assets.find((asset) => asset.sha256 === titleExtraction.value?.title_verification?.source_sha256)
  return source ? [source] : assets.filter((asset) => asset.role === 'detail')
})
const incompleteImports = computed(() => (importJobs.data.value ?? []).filter((item) => !['completed', 'cancelled'].includes(item.status)))
const finishedImports = computed(() => (importJobs.data.value ?? []).filter((item) => (
  ['completed', 'cancelled'].includes(item.status)
  && !item.summary.missing_fields?.length
  && item.summary.vision?.same_subject !== false
  && !item.summary.vision?.warnings?.length
  && !(item.status === 'completed' && (item.error_code || item.error_message))
)))
const visibleImports = computed(() => {
  const hiddenIds = new Set(showFinishedImports.value ? [] : finishedImports.value.map((item) => item.id))
  return (importJobs.data.value ?? []).filter((item) => !hiddenIds.has(item.id))
})
const importSummary = computed(() => {
  const jobs = importJobs.data.value ?? []
  const active = jobs.filter((item) => !['completed', 'cancelled', 'failed'].includes(item.status)).length
  const failed = jobs.filter((item) => item.status === 'failed').length
  const warnings = jobs.length - active - failed - finishedImports.value.length
  return [
    active ? `${active} 项解析中` : '',
    failed ? `${failed} 项失败` : '',
    warnings ? `${warnings} 项待核对` : '',
    finishedImports.value.length ? `${finishedImports.value.length} 项已结束` : '',
  ].filter(Boolean).join(' · ')
})
watch(() => (importJobs.data.value ?? []).some((item) => !['completed', 'cancelled', 'failed'].includes(item.status)), () => {
  showFinishedImports.value = false
})
const importsBlockRun = computed(() => importJobs.isPending.value || incompleteImports.value.length > 0)
const runDisabledReason = computed(() => {
  if (importJobs.isPending.value) return '正在读取导入状态'
  const failed = incompleteImports.value.filter((item) => item.status === 'failed').length
  if (failed) return `${failed} 个导入失败，请删除失败记录或重新上传`
  if (incompleteImports.value.length) return '导入文件尚未全部解析完成'
  return ''
})
const imageSections = computed(() => {
  const assets = localDraft.value?.assets ?? []
  const definitions = [
    { key: 'main', label: '商品主图', roles: ['main'] },
    { key: 'spec1', label: '规格 1 图片', roles: ['spec_1_image'] },
    { key: 'spec2', label: '规格 2 图片', roles: ['spec_2_image'] },
    { key: 'spec3', label: '规格 3 图片', roles: ['spec_3_image'] },
    { key: 'sku', label: 'SKU 图片（可选）', roles: ['sku'] },
    { key: 'generated', label: '商品详情图', roles: ['detail'] },
    { key: 'reference', label: '风格参考图', roles: ['style_reference'] },
    { key: 'other', label: '其他', roles: ['other'] },
  ]
  return definitions.map((section) => ({ ...section, assets: assets.filter((asset) => section.roles.includes(asset.role)) }))
})

watch(batchId, () => {
  draftCache.value = {}
  draftBaselines.value = {}
  bulkProductIds.value = []
  localDraft.value = null
  store.selectedProductId = ''
  store.activeTab = 'review'
  showFinishedImports.value = false
  importDetailsOpen.value = false
  expandedResultProducts.value = []
  initializedResultBatchId.value = ''
  validationIssues.value = []
  validationDialog.value = false
  titleReviewDialog.value = false
  conflictMessage.value = ''
  conflictProductId.value = ''
}, { immediate: true })

watch(products, (items) => {
  if (!items.length) return
  if (!items.some((item) => item.id === store.selectedProductId)) store.selectedProductId = items[0].id
}, { immediate: true })

watch(() => products.value.map((item) => item.id).join(','), () => {
  void queryClient.invalidateQueries({ queryKey: ['generated-images', batchId.value] })
})

watch(() => batch.data.value?.status, () => {
  void refreshResults()
})

watch([batchId, () => store.activeTab], () => {
  clearTimeout(eventReconnectTimer)
  eventSource?.close()
  eventSource = null
  eventsConnected.value = false
  if (['progress', 'results'].includes(store.activeTab)) connectEvents()
  if (store.activeTab === 'results') void refreshResults()
})

watch(selected, (product) => {
  if (product && draftCache.value[product.id]
    && draftFingerprint(draftCache.value[product.id]) !== draftBaselines.value[product.id]) {
    localDraft.value = draftCache.value[product.id]
    conflictMessage.value = product.version > localDraft.value.version
      ? '服务器版本已更新，当前修改已保留。请载入服务器版本后核对并重新修改。' : ''
    conflictProductId.value = conflictMessage.value ? product.id : ''
    return
  }
  // 同版本轮询以及图片操作后的刷新不能覆盖尚未保存的表单修改。
  if (product && localDraft.value?.id === product.id
    && (assetPending.value || translationPending.value || (product.version <= localDraft.value.version && product.status === localDraft.value.status))) return
  localDraft.value = product ? cloneDraft(product) : null
  if (localDraft.value) {
    draftCache.value[localDraft.value.id] = localDraft.value
    draftBaselines.value[localDraft.value.id] = draftFingerprint(localDraft.value)
  }
  conflictMessage.value = ''
  conflictProductId.value = ''
}, { immediate: true })

watch(() => selected.value?.id, () => {
  titleReviewDialog.value = false
  highlightedField.value?.classList.remove('validation-target')
  highlightedField.value = null
  if (editorRef.value) editorRef.value.scrollTop = 0
}, { flush: 'post' })

const save = useMutation({
  mutationFn: async () => {
    if (executionActive.value) throw new Error('批次执行期间不能修改输入')
    savingDrafts.value = true
    const currentId = localDraft.value?.id
    let current = localDraft.value
    try {
      for (const id of new Set([...dirtyProductIds.value, ...(currentId ? [currentId] : [])])) {
        let product: ProductDraft
        try {
          product = await api.saveProduct(JSON.parse(JSON.stringify(draftCache.value[id])) as ProductDraft)
        } catch (error) {
          await handleProductFailure(error, id)
          throw error
        }
        const saved = cloneDraft(product)
        draftCache.value[id] = saved
        draftBaselines.value[id] = draftFingerprint(saved)
        if (localDraft.value?.id === id) localDraft.value = saved
        if (id === currentId) current = saved
      }
      if (xiaohongshuDirty.value) await saveXiaohongshuSettings()
      return current
    } finally {
      savingDrafts.value = false
    }
  },
  onSuccess: async () => {
    await Promise.all(['batch', 'xiaohongshu-export', 'artifacts', 'blockers'].map((key) => (
      queryClient.invalidateQueries({ queryKey: [key, batchId.value] })
    )))
    conflictMessage.value = ''
    conflictProductId.value = ''
    if (validationIssues.value.length && !runPending.value) await refreshValidation()
    ElMessage.success('全部修改已保存')
  },
  onError: (error: Error) => { if (!conflictMessage.value) conflictMessage.value = error.message },
})

async function handleProductFailure(error: unknown, productId?: string) {
  const failure = error as Error & { status?: number; body?: { detail?: { code?: string } } }
  if (failure.body?.detail?.code === 'VERSION_CONFLICT' || failure.status === 409) {
    conflictProductId.value = productId || localDraft.value?.id || ''
    // Select the failed product before refreshing so its dirty draft remains visible.
    if (conflictProductId.value) store.selectedProductId = conflictProductId.value
    await batch.refetch()
    conflictMessage.value = failure.body?.detail?.code === 'VERSION_CONFLICT'
      ? '服务器版本已更新，本机修改已保留。请载入服务器版本后核对并重新修改。'
      : failure.message
  }
}

async function confirmUnsavedAction(): Promise<boolean> {
  if (!hasUnsavedChanges.value) return true
  const choice = await unsavedDialog.value?.ask()
  if (choice === 'discard') {
    const restored = Object.fromEntries(products.value.map(product => [product.id, cloneDraft(product)]))
    draftBaselines.value = Object.fromEntries(Object.entries(restored).map(([id, draft]) => [id, draftFingerprint(draft)]))
    draftCache.value = restored
    localDraft.value = restored[store.selectedProductId] ?? null
    xiaohongshuSettings.value = xiaohongshuExport.data.value ? { ...xiaohongshuExport.data.value.settings } : null
    xiaohongshuDirty.value = false
    conflictMessage.value = ''
    conflictProductId.value = ''
    return true
  }
  return choice === 'saved'
}
async function loadServerDraft() {
  const productId = conflictProductId.value || localDraft.value?.id
  if (!productId) return
  try {
    await ElMessageBox.confirm('将放弃当前商品尚未保存的修改，载入服务器最新版本。其他商品的修改会保留。', '载入服务器版本', {
      confirmButtonText: '放弃当前修改并载入', cancelButtonText: '保留当前修改', type: 'warning',
    })
    const refreshed = await batch.refetch()
    const latest = refreshed.data?.products.find((product) => product.id === productId)
    if (!latest) throw new Error('无法载入服务器商品')
    const draft = cloneDraft(latest)
    draftCache.value[draft.id] = draft
    draftBaselines.value[draft.id] = draftFingerprint(draft)
    localDraft.value = draft
    store.selectedProductId = draft.id
    conflictMessage.value = ''
    conflictProductId.value = ''
  } catch (error) {
    if (error instanceof Error) ElMessage.error(error.message)
  }
}
onBeforeRouteLeave(confirmUnsavedAction)
onBeforeRouteUpdate(confirmUnsavedAction)
function beforeUnload(event: BeforeUnloadEvent) {
  if (!hasUnsavedChanges.value) return
  event.preventDefault()
  event.returnValue = ''
}
window.addEventListener('beforeunload', beforeUnload)
async function beforeTabLeave() {
  return await confirmUnsavedAction()
}

const bulkFields = computed(() => bulkFieldDefinitions(templateKey.value, specDimensions.value))
const selectedBulkField = computed(() => bulkFields.value.find((field) => field.value === bulkField.value))
watch(bulkField, () => {
  bulkValue.value = ''
  bulkNumber.value = selectedBulkField.value?.defaultValue ?? null
  bulkClear.value = false
})
function applyBulkEdit() {
  if (editingLocked.value || !bulkProductIds.value.length) return
  const field = selectedBulkField.value
  if (!field) return
  const numeric = field.input === 'number'
  const value = bulkClear.value ? null : numeric ? bulkNumber.value
    : ['title_prefix', 'title_suffix'].includes(bulkField.value) ? bulkValue.value : bulkValue.value.trim()
  const error = numeric && !bulkClear.value && value === null ? `请填写${field.label}` : bulkValueError(field, value)
  if (error) {
    ElMessage.error(error)
    return
  }
  const changes: ProductDraft[] = []
  for (const id of bulkProductIds.value) {
    const source = draftCache.value[id] ?? products.value.find((product) => product.id === id)
    if (!source) continue
    const draft = cloneDraft(source)
    applyBulkField(draft, bulkField.value, value, templateKey.value)
    if (['title', 'title_prefix', 'title_suffix', 'listing.english_title'].includes(bulkField.value)
      && (String(draft.title.value ?? '').length > (selectedTemplate.value?.title_max_length ?? 150)
      || String(draft.listing.english_title.value ?? '').length > (selectedTemplate.value?.title_max_length ?? 150))) {
      ElMessage.error('修改后标题超过模板长度限制，未应用任何修改')
      return
    }
    changes.push(draft)
  }
  for (const draft of changes) {
    if (!draftBaselines.value[draft.id]) draftBaselines.value[draft.id] = draftFingerprint(cloneDraft(productById.value.get(draft.id)!))
    draftCache.value[draft.id] = draft
    if (localDraft.value?.id === draft.id) localDraft.value = draft
  }
  bulkDialog.value = false
  ElMessage.success(`已修改 ${changes.length} 个商品，点击保存草稿统一保存`)
}

async function retranslateCopy() {
  if (!localDraft.value || editingLocked.value || save.isPending.value) return
  translationPending.value = true
  const draft = JSON.parse(JSON.stringify(localDraft.value)) as ProductDraft
  const requestedBatchId = batchId.value
  try {
    const product = await api.retranslateProduct(draft)
    if (batchId.value === requestedBatchId && localDraft.value?.id === draft.id) {
      localDraft.value = cloneDraft(product)
      draftCache.value[product.id] = localDraft.value
      draftBaselines.value[product.id] = draftFingerprint(localDraft.value)
      conflictMessage.value = ''
    }
    await Promise.all(['batch', 'artifacts', 'blockers'].map((key) => (
      queryClient.invalidateQueries({ queryKey: [key, requestedBatchId] })
    )))
    if (validationIssues.value.length) await refreshValidation()
    const preparation = product.form_data._preparation as { repair_error?: string; errors?: { publication?: unknown } } | undefined
    if (product.form_data._crossborder_copy_error || product.form_data._amazon_copy_error
      || preparation?.repair_error || preparation?.errors?.publication) {
      ElMessage.warning('翻译未通过，已保留当前文案，可再次重试')
    } else {
      ElMessage.success('英文文案已更新')
    }
  } catch (error) {
    const failure = error as Error & { status?: number }
    await handleProductFailure(error, draft.id)
    ElMessage.error(failure.message || '重新翻译失败，当前文案未更改')
  } finally {
    translationPending.value = false
  }
}

watch([generatedProducts, () => blockers.data.value], ([sections]) => {
  if (!sections.length || initializedResultBatchId.value === batchId.value) return
  const abnormal = sections.find((section) => (
    productBlockerCount(section.product_id) > 0
    || !['completed'].includes(productStatus(section.product_id))
    || generatedCount(section) < section.expected_count
  ))
  expandedResultProducts.value = [(abnormal ?? sections[0]).product_id]
  initializedResultBatchId.value = batchId.value
}, { immediate: true })

const upload = useMutation({
  mutationFn: () => api.uploadFiles(batchId.value, uploadFiles.value),
  onSuccess: async () => {
    clearUploadSelection()
    uploadDialog.value = false
    ElMessage.success('文件已提交解析')
    await importJobs.refetch()
    await batch.refetch()
  },
  onError: (error: Error) => ElMessage.error(error.message || '文件提交失败'),
})

const processProducts = useMutation({
  mutationFn: () => api.processProducts(batchId.value, processingFiles.value, 'per_image'),
  onSuccess: async () => {
    processingDialog.value = false
    clearProcessingSelection()
    ElMessage.success('商品处理任务已提交')
    await importJobs.refetch()
  },
  onError: (error: Error) => ElMessage.error(error.message || '商品处理提交失败'),
})

function clearProcessingSelection() {
  processingFiles.value = []
  processingUploadRef.value?.clearFiles()
}

function onProcessingChange(file: UploadFile) {
  if (file.raw && !processingFiles.value.includes(file.raw)) processingFiles.value.push(file.raw)
}

function onProcessingRemove(file: UploadFile) {
  processingFiles.value = processingFiles.value.filter((item) => item !== file.raw)
}

async function retryProcessing(job: ImportRecord) {
  try {
    await api.retryProductProcessing(batchId.value, job.id)
    ElMessage.success('已提交重试')
    await importJobs.refetch()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '重试失败')
  }
}

const cancellingProcessingIds = ref(new Set<string>())
async function cancelProcessing(job: ImportRecord) {
  cancellingProcessingIds.value.add(job.id)
  try {
    await api.cancelProductProcessing(batchId.value, job.id)
    ElMessage.success('商品处理已取消')
    await importJobs.refetch()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '取消失败')
  } finally {
    cancellingProcessingIds.value.delete(job.id)
  }
}

function processingProgressLabel(job: ImportRecord) {
  const progress = job.summary.processing_progress
  if (!progress) return job.summary.processing_stage ?? '等待处理'
  const stateLabels: Record<string, string> = {
    waiting_image_slot: '等待生图并发位', requesting: '模型生成中',
    retrying: '服务异常，准备重试', completed: '主图已生成',
  }
  return [
    stateLabels[progress.state ?? ''] ?? job.summary.processing_stage,
    progress.image_model,
    progress.request_attempt ? `第 ${progress.request_attempt}/${progress.max_attempts ?? 1} 次请求` : '',
    progress.request_elapsed_seconds ? `已等待 ${progress.request_elapsed_seconds} 秒` : '',
  ].filter(Boolean).join(' · ')
}

// 关闭导入弹窗时同步清除业务数组和 Element Plus 内部文件列表，避免下次导入残留上次文件。
function clearUploadSelection() {
  uploadFiles.value = []
  uploadRef.value?.clearFiles()
}

function onFileChange(file: UploadFile) {
  if (file.raw && !uploadFiles.value.some((item) => item.name === file.raw!.name && item.size === file.raw!.size)) {
    uploadFiles.value.push(file.raw)
  }
}

function onFileRemove(file: UploadFile) {
  uploadFiles.value = uploadFiles.value.filter((item) => !(item.name === file.name && item.size === file.size))
}

function importIsStalled(job: ImportRecord) {
  return job.status === 'pending' && Date.now() - new Date(job.created_at).getTime() > 60_000
}

async function removeImport(job: ImportRecord) {
  const impact = job.status === 'completed' ? '，并删除本次生成且尚未执行的商品草稿' : ''
  await ElMessageBox.confirm(`确认删除“${job.filename}”${impact}？`, '删除导入文件', {
    confirmButtonText: '删除', confirmButtonClass: 'el-button--danger', type: 'warning',
  })
  try {
    await api.deleteImport(batchId.value, job.id)
    await Promise.all([importJobs.refetch(), batch.refetch()])
    ElMessage.success('导入文件已删除')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '导入文件删除失败')
  }
}

const statusLabel: Record<string, string> = {
  draft: '待补充', ready: '待执行', queued: '排队中', collecting: '采集候选', ranking: '筛选排序',
  generating_copy: '生成文案', generating_images: '生成图片', uploading_assets: '上传图片', exporting: '生成表格',
  running: '执行中', completed: '已完成', completed_with_blockers: '已完成但仍有阻塞项', failed: '失败', cancelled: '已取消',
}
const importStatusLabel: Record<string, string> = { pending: '等待解析', parsing: '解析与识图中', completed: '解析完成', failed: '解析失败', cancelled: '已取消', waiting_rate_limit: '等待服务恢复' }
const sourceLabel: Record<string, string> = { manual: '人工填写', structured_file: '结构化文件', txt: '文本解析', llm: '模型生成', vision: '图片识别', default: '未填写' }
const assetRoleLabel: Record<string, string> = {
  main: '商品主图', detail: '商品详情图', style_reference: '风格参考图', sku: 'SKU 图',
  spec_1_image: '规格 1 图片', spec_2_image: '规格 2 图片', spec_3_image: '规格 3 图片', other: '其他',
}
const artifactKindLabel: Record<string, string> = {
  batch_full_draft: '批量导入数据', optimized_copy: '优化文案',
}
const assetRoleOptions = Object.entries(assetRoleLabel).map(([value, label]) => ({ value, label }))
const slottedAssetRoles = new Set(['sku', 'spec_1_image', 'spec_2_image', 'spec_3_image'])

function enforceUniqueAssetSlot(assetId: string) {
  if (!localDraft.value) return
  const target = localDraft.value.assets.find((asset) => asset.id === assetId)
  if (!target?.sku_id || !slottedAssetRoles.has(target.role)) return
  const duplicates = localDraft.value.assets.filter((asset) => (
    asset.id !== target.id && asset.sku_id === target.sku_id && asset.role === target.role
  ))
  if (!duplicates.length) return
  duplicates.forEach((asset) => {
    asset.role = 'other'
    asset.sku_id = null
  })
  ElMessage.warning(`同一 SKU 的${assetRoleLabel[target.role]}只能保留一张，${duplicates.length} 张原图片已移到“其他”`)
}

function setAssetRole(assetId: string, role: unknown) {
  if (editingLocked.value) return
  if (typeof role !== 'string' || !Object.prototype.hasOwnProperty.call(assetRoleLabel, role)) return
  if (!localDraft.value) return
  const target = localDraft.value.assets.find((asset) => asset.id === assetId)
  if (!target) return
  if (role === 'main') {
    localDraft.value.assets.forEach((asset) => {
      if (asset.id !== assetId && asset.role === 'main') {
        asset.role = 'other'
        asset.sku_id = null
      }
    })
  }
  target.role = role
  if (!slottedAssetRoles.has(role)) target.sku_id = null
  enforceUniqueAssetSlot(assetId)
}

function setAssetSku(assetId: string, skuId: unknown) {
  if (!localDraft.value || editingLocked.value) return
  const target = localDraft.value.assets.find((asset) => asset.id === assetId)
  if (!target) return
  target.sku_id = typeof skuId === 'string' && skuId ? skuId : null
  enforceUniqueAssetSlot(assetId)
}

function chooseAssetFiles(role: string) {
  if (!localDraft.value || editingLocked.value || save.isPending.value) return
  assetUploadTarget.value = { productId: localDraft.value.id, role }
  assetInput.value?.click()
}

async function showAssetError(error: unknown) {
  const failure = error as Error & { status?: number; body?: { detail?: { code?: string } } }
  await handleProductFailure(error, localDraft.value?.id)
  const message = failure.message || '图片操作失败'
  ElMessage.error(message)
}

async function onAssetFilesSelected(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  const target = assetUploadTarget.value
  const draft = localDraft.value
  if (!files.length || !target || !draft || draft.id !== target.productId
    || editingLocked.value || save.isPending.value) return
  if (files.some((file) => !/\.(jpe?g|png|webp)$/i.test(file.name))) {
    ElMessage.error('仅支持 JPG、JPEG、PNG 或 WebP 图片')
    return
  }
  assetPending.value = true
  try {
    const product = await api.uploadProductAssets(draft.id, draft.version, files, target.role)
    if (localDraft.value?.id === draft.id) {
      const existingIds = new Set(draft.assets.map((asset) => asset.id))
      const added = cloneDraft(product).assets.filter((asset) => !existingIds.has(asset.id))
      if (added.some((asset) => asset.role === 'main')) {
        draft.assets.forEach((asset) => {
          if (asset.role === 'main') {
            asset.role = 'other'
            asset.sku_id = null
          }
        })
      }
      draft.assets.push(...added)
      draft.version = product.version
    }
    ElMessage.success('图片已新增')
    assetPending.value = false
    await queryClient.invalidateQueries({ queryKey: ['batch', batchId.value] })
  } catch (error) {
    await showAssetError(error)
  } finally {
    assetPending.value = false
  }
}

async function removeAsset(asset: ProductDraft['assets'][number]) {
  if (!localDraft.value || editingLocked.value || save.isPending.value) return
  const productId = localDraft.value.id
  try {
    await ElMessageBox.confirm(`确认删除“${asset.filename}”？`, '删除商品图片', {
      confirmButtonText: '删除', confirmButtonClass: 'el-button--danger', type: 'warning',
    })
  } catch {
    return
  }
  const draft = localDraft.value
  if (!draft || draft.id !== productId || editingLocked.value || save.isPending.value) return
  assetPending.value = true
  deletingAssetId.value = asset.id
  try {
    const product = await api.deleteProductAsset(draft.id, asset.id, draft.version)
    if (localDraft.value?.id === draft.id) {
      draft.assets = draft.assets.filter((item) => item.id !== asset.id)
      draft.version = product.version
    }
    ElMessage.success('图片已删除')
    assetPending.value = false
    await queryClient.invalidateQueries({ queryKey: ['batch', batchId.value] })
  } catch (error) {
    await showAssetError(error)
  } finally {
    assetPending.value = false
    deletingAssetId.value = ''
  }
}

function assetBindingWarning(asset: ProductDraft['assets'][number]): string {
  if (!slottedAssetRoles.has(asset.role)) return ''
  if (!asset.sku_id) return '请选择对应 SKU'
  const sku = localDraft.value?.skus.find((item) => item.id === asset.sku_id)
  if (!sku) return '关联的 SKU 已不存在'
  const slotAssets = localDraft.value?.assets.filter((item) => (
    item.sku_id === asset.sku_id && item.role === asset.role
  )) ?? []
  if (slotAssets.length > 1) return `同一 SKU 的${assetRoleLabel[asset.role]}已关联 ${slotAssets.length} 张，请重新选择`
  if (asset.role === 'sku' && !sku.upload_sku_image) return '该 SKU 尚未勾选上传 SKU 图片'
  const specField = asset.role === 'spec_1_image'
    ? 'spec_1'
    : asset.role === 'spec_2_image'
      ? 'spec_2'
      : asset.role === 'spec_3_image' ? 'spec_3' : null
  if (specField && !sku[specField].value?.trim()) return `该 SKU 尚未填写${assetRoleLabel[asset.role].replace('图片', '')}`
  return ''
}

function markManual(field: { source: string; confirmed: boolean }) {
  field.source = 'manual'
  field.confirmed = true
}

function issueProductLabel(issue: ValidationIssue) {
  const index = products.value.findIndex((product) => product.id === issue.product_id)
  if (index < 0) return '批次'
  const product = draftCache.value[issue.product_id!] ?? products.value[index]
  return `商品 ${index + 1} · ${product.title.value || product.spu.value || '未命名商品'}`
}

function issueGuidance(issue: ValidationIssue) {
  if (issue.code === 'TITLE_SOURCE_REVIEW_REQUIRED') {
    return `打开“原图名称核对”，对照原图填写${isAmazonForm.value ? '商品标题' : '商品标题和主标题'}，再点击“确认以上名称并保存”。`
  }
  if (issue.level !== 'error' && /PREPARATION_|CROSSBORDER_|TITLE_|LISTING_|SPEC_/.test(issue.code)) {
    return '此项不阻止启动。补齐阻塞项后点击“确认并运行”，系统会在后台更新文案；也可先手动更新。生图前仍会严格校验。'
  }
  if (issue.field?.endsWith('.price') && automaticPricing.value && issue.product_id === localDraft.value?.id) {
    return '当前使用公式定价，请补齐商品长、宽、高，或直接填写 SKU 售价以切换为自定义价格。'
  }
  return '点击“去处理”定位到对应商品和字段，修正后保存并重新校验。'
}

async function refreshValidation() {
  validationPending.value = true
  try {
    const validation = await api.validateBatch(batchId.value)
    validationIssues.value = validation.issues
    return validation
  } finally {
    validationPending.value = false
  }
}

async function recheckValidation() {
  try {
    if (hasUnsavedChanges.value) await save.mutateAsync()
    else await refreshValidation()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '校验失败，请重试')
  }
}

async function locateValidationIssue(issue: ValidationIssue) {
  validationDialog.value = false
  store.activeTab = 'review'
  importDetailsOpen.value = false
  if (issue.product_id) store.selectedProductId = issue.product_id
  await nextTick()
  if (issue.code === 'TITLE_SOURCE_REVIEW_REQUIRED' && hasTitleReview.value) {
    openTitleReview()
    return
  }
  const editor = editorRef.value
  if (!editor) return
  let field = issue.code === 'TITLE_SOURCE_REVIEW_REQUIRED' ? 'title-review' : issue.field ?? ''
  if (field.endsWith('.price') && automaticPricing.value) field = validPricingDimensions.value ? 'pricing' : 'product_length'
  if (/^skus\.\d+\.spec$/.test(field)) field += '_1'
  const target = issue.code === 'PREPARATION_PUBLICATION_PENDING'
    ? editor.querySelector<HTMLElement>('#workspace-translate')
    : Array.from(editor.querySelectorAll<HTMLElement>('[data-validation-field]')).find(
      (element) => element.dataset.validationField === field,
    )
  const destination = target ?? editor.querySelector<HTMLElement>('.form-section') ?? editor
  highlightedField.value?.classList.remove('validation-target')
  highlightedField.value = destination
  destination.classList.add('validation-target')
  destination.scrollIntoView?.({ block: 'center', behavior: 'instant' })
  const control = destination.matches('input, textarea, button, select')
    ? destination : destination.querySelector<HTMLElement>('input:not([disabled]), textarea, button:not([disabled]), select')
  if (!control) destination.tabIndex = -1
  const focusTarget = control ?? destination
  focusTarget.focus({ preventScroll: true })
}

function openTitleReview() {
  if (!localDraft.value || !hasTitleReview.value) return
  titleReviewInput.value = {
    title: localDraft.value.title.value ?? '',
    mainTitle: localDraft.value.main_image_title.value ?? '',
  }
  titleReviewError.value = ''
  titleReviewDialog.value = true
}

async function confirmReviewedTitles() {
  if (editingLocked.value || save.isPending.value || !localDraft.value || !titleReviewInputValid.value) return
  const draft = localDraft.value
  const originalTitle = { ...draft.title }
  const originalMainTitle = { ...draft.main_image_title }
  draft.title.value = titleReviewInput.value.title
  if (isMiaoshouForm.value) draft.main_image_title.value = titleReviewInput.value.mainTitle
  titleReviewFields.value.forEach(markManual)
  titleReviewError.value = ''
  try {
    await save.mutateAsync()
    titleReviewDialog.value = false
  } catch (error) {
    Object.assign(draft.title, originalTitle)
    Object.assign(draft.main_image_title, originalMainTitle)
    titleReviewError.value = error instanceof Error ? error.message : '名称保存失败，请重试'
  }
}

async function confirmMainImageFields(drafts: ProductDraft[]) {
  if (!isMiaoshouForm.value) return true
  return confirmMissingMainImageFields(drafts, (message) => ElMessageBox.confirm(
    message, '主图信息不完整',
    { confirmButtonText: '留空并继续', cancelButtonText: '返回补充', type: 'warning' },
  ))
}

async function saveAndConfirmMainImageFields(productId: string) {
  if (!isMiaoshouForm.value) return true
  const saved = localDraft.value?.id === productId ? await save.mutateAsync() : productById.value.get(productId)
  return saved ? confirmMainImageFields([saved]) : false
}

async function openArtifactPreview(artifact: { id: string; filename: string }) {
  previewName.value = artifact.filename
  previewVisible.value = true
  previewLoading.value = true
  artifactPreview.value = null
  try {
    artifactPreview.value = await api.previewArtifact(artifact.id)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '产物预览失败')
    previewVisible.value = false
  } finally {
    previewLoading.value = false
  }
}

function asArtifact(row: unknown): { id: string; filename: string } {
  return row as { id: string; filename: string }
}

function addSku() {
  if (!localDraft.value || editingLocked.value) return
  const template = JSON.parse(JSON.stringify(localDraft.value.skus[0])) as ProductDraft['skus'][number]
  template.id = crypto.randomUUID()
  Object.values(template).forEach((field) => {
    if (field && typeof field === 'object' && 'value' in field) field.value = null
  })
  template.upload_sku_image = false
  localDraft.value.skus.push(template)
}

async function removeSku(index: number) {
  if (!localDraft.value || editingLocked.value || localDraft.value.skus.length === 1) return
  const sku = localDraft.value.skus[index]
  const linkedAssets = localDraft.value.assets.filter((asset) => asset.sku_id === sku.id)
  const dedicatedAssets = linkedAssets.filter((asset) => slottedAssetRoles.has(asset.role))
  if (dedicatedAssets.length) {
    try {
      await ElMessageBox.confirm(`有 ${dedicatedAssets.length} 张 SKU/规格专用图片关联此 SKU，删除后将移至“其他”并取消 SKU 关联。`, '删除 SKU', {
        confirmButtonText: '删除并移至其他', cancelButtonText: '保留 SKU', type: 'warning',
      })
    } catch {
      return
    }
  }
  linkedAssets.forEach((asset) => {
    if (slottedAssetRoles.has(asset.role)) asset.role = 'other'
    asset.sku_id = null
  })
  localDraft.value.skus.splice(index, 1)
}

async function confirmAndRun() {
  if (editingLocked.value) return
  if (importsBlockRun.value) {
    ElMessage.error(runDisabledReason.value || '导入文件尚未全部完成')
    return
  }
  runPending.value = true
  try {
    validationIssues.value = []
    // A clean page must not write its stale snapshot over a newer remote draft.
    if (hasUnsavedChanges.value) await save.mutateAsync()
    const currentBatch = await batch.refetch()
    if (currentBatch.isError) throw currentBatch.error
    if (executionActive.value) {
      ElMessage.warning('此批次已在另一台电脑或页面启动，已同步最新执行状态')
      store.activeTab = 'progress'
      return
    }
    const currentProducts = currentBatch.data?.products ?? products.value
    if (!await confirmMainImageFields(currentProducts)) return
    const validation = await refreshValidation()
    if (!validation.valid) {
      store.activeTab = 'review'
      validationDialog.value = true
      return
    }
    for (const product of currentProducts.filter((item) => ['draft', 'failed', 'completed_with_blockers'].includes(item.status))) {
      await api.confirmProduct(product.id)
    }
    await api.runBatch(batchId.value)
    await batch.refetch()
    await refreshResults()
    store.activeTab = 'progress'
  } catch (error) {
    const detail = (error as { body?: { detail?: unknown } }).body?.detail
    if (Array.isArray(detail) && detail.every((issue) => issue && typeof issue.message === 'string' && typeof issue.level === 'string')) {
      validationIssues.value = detail as ValidationIssue[]
      store.activeTab = 'review'
      validationDialog.value = true
    } else ElMessage.error(error instanceof Error ? error.message : '运行失败')
  } finally {
    runPending.value = false
  }
}

async function refreshResults() {
  const id = batchId.value
  if (!id.trim()) return
  await Promise.all(['generated-images', 'artifacts', 'blockers', 'xiaohongshu-export'].map((key) => (
    queryClient.invalidateQueries({ queryKey: [key, id] })
  )))
}

function connectEvents() {
  if (disposed) return
  const id = batchId.value.trim()
  eventsConnected.value = false
  if (!id) {
    eventSource?.close()
    eventSource = null
    return
  }
  eventSource?.close()
  const source = new EventSource(`/api/v1/batches/${encodeURIComponent(id)}/events`)
  eventSource = source
  source.onopen = () => {
    if (eventSource === source && batchId.value === id) eventsConnected.value = true
  }
  source.addEventListener('batch', (event) => {
    if (eventSource !== source || batchId.value !== id) return
    try {
      const detail = JSON.parse((event as MessageEvent).data) as BatchDetail
      if (detail.id !== id || !Array.isArray(detail.products) || typeof detail.status !== 'string') throw new Error('Invalid batch snapshot')
      queryClient.setQueryData(['batch', id], detail)
      if (['completed', 'completed_with_blockers', 'failed', 'cancelled'].includes(detail.status)) {
        source.close()
        eventSource = null
        eventsConnected.value = false
        void refreshResults()
      }
    } catch {
      void batch.refetch()
    }
  })
  source.onerror = async () => {
    source.close()
    if (eventSource !== source || batchId.value !== id) return
    eventSource = null
    eventsConnected.value = false
    await batch.refetch()
    if (disposed || eventSource !== null || batchId.value !== id
      || !['progress', 'results'].includes(store.activeTab)
      || (!executionActive.value && ['completed', 'completed_with_blockers', 'failed', 'cancelled'].includes(batch.data.value?.status ?? ''))) return
    eventReconnectTimer = setTimeout(() => {
      if (batchId.value === id && ['progress', 'results'].includes(store.activeTab)) connectEvents()
    }, 2500)
  }
}

async function cancelBatch() {
  await ElMessageBox.confirm('取消后会终止本批次正在执行、已排队和等待重试的任务。', '取消批次')
  await api.cancelBatch(batchId.value)
  await batch.refetch()
  await queryClient.invalidateQueries({ queryKey: ['generated-images', batchId.value] })
}

// 重试后立即刷新批次，让进度表和按钮状态与服务端快照保持一致。
async function retryProduct(productId: string) {
  retryingProductId.value = productId
  try {
    if (!await saveAndConfirmMainImageFields(productId)) return
    await api.retryProduct(productId)
    await queryClient.invalidateQueries({ queryKey: ['batch', batchId.value] })
    ElMessage.success('商品已重新入队')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '重试失败')
  } finally {
    retryingProductId.value = ''
  }
}

async function retryGeneratedImage(productId: string, slot: string) {
  const key = `${productId}:${slot}`
  if (retryingImageKeys.value.has(key)) return
  retryingImageKeys.value = new Set([...retryingImageKeys.value, key])
  try {
    if (slot === '00_product_main_text' && !await saveAndConfirmMainImageFields(productId)) return
    const response = await api.retryGeneratedImage(productId, slot)
    queryClient.setQueryData<{ products: GeneratedImageProduct[] }>(['generated-images', batchId.value], (previous) => previous && ({
      ...previous,
      products: previous.products.map((product) => product.product_id === productId ? {
        ...product,
        slots: product.slots.map((item) => item.slot === slot ? {
          ...item, task_status: 'queued', manual_retry: true, error_message: null,
          progress: { state: 'queued' },
        } : item),
      } : product),
    }))
    await queryClient.invalidateQueries({ queryKey: ['generated-images', batchId.value] })
    ElMessage.success(response.message)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '单图重试失败')
    await queryClient.invalidateQueries({ queryKey: ['generated-images', batchId.value] })
  } finally {
    const pending = new Set(retryingImageKeys.value)
    pending.delete(key)
    retryingImageKeys.value = pending
  }
}

async function approveGeneratedSubjectReview(productId: string) {
  if (approvingSubjectProductId.value) return
  await ElMessageBox.confirm(
    '确认后将以人工判断覆盖本次“不确定/服务不可用”的自动复核结果，并从后续上传与导出阶段继续。请先逐张核对商品主体。',
    '人工确认商品主体',
    { confirmButtonText: '确认主体一致并继续', type: 'warning' },
  )
  approvingSubjectProductId.value = productId
  try {
    await api.approveGeneratedSubjectReview(productId)
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['batch', batchId.value] }),
      queryClient.invalidateQueries({ queryKey: ['generated-images', batchId.value] }),
      queryClient.invalidateQueries({ queryKey: ['blockers', batchId.value] }),
      queryClient.invalidateQueries({ queryKey: ['artifacts', batchId.value] }),
    ])
    ElMessage.success('已记录人工主体确认，商品继续执行中')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '人工确认失败')
  } finally {
    approvingSubjectProductId.value = ''
  }
}

async function refreshLatestExport() {
  if (!await confirmUnsavedAction()) return
  refreshingExport.value = true
  try {
    if (isDomesticMiaoshou.value && xiaohongshuDirty.value) await saveXiaohongshuSettings()
    await api.refreshBatchExport(batchId.value)
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['artifacts', batchId.value] }),
      queryClient.invalidateQueries({ queryKey: ['blockers', batchId.value] }),
      queryClient.invalidateQueries({ queryKey: ['batch', batchId.value] }),
      queryClient.invalidateQueries({ queryKey: ['xiaohongshu-export', batchId.value] }),
    ])
    ElMessage.success(isDomesticMiaoshou.value ? '抖音 XLSX 和小红书压缩包已刷新' : '最新 XLSX 已生成')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '刷新 XLSX 失败')
  } finally {
    refreshingExport.value = false
  }
}

async function saveXiaohongshuSettings() {
  if (!xiaohongshuSettings.value) return
  savingXiaohongshu.value = true
  try {
    await api.saveXiaohongshuSettings(batchId.value, { ...xiaohongshuSettings.value, size: 'XL', weight_grams: 1000 })
    xiaohongshuDirty.value = false
    await xiaohongshuExport.refetch()
  } finally {
    savingXiaohongshu.value = false
  }
}

async function saveXiaohongshuOnly() {
  try {
    await saveXiaohongshuSettings()
    ElMessage.success('小红书公共信息已保存，重新导出后生效')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '保存失败')
  }
}

async function copyGeneratedUrl(image: GeneratedImage) {
  try {
    const value = new URL(image.copy_url, window.location.origin).href
    await copyText(value)
    ElMessage.success(image.address_type === 'public' ? '公网 URL 已复制' : '本地鉴权地址已复制')
  } catch {
    ElMessage.error('复制失败')
  }
}

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', beforeUnload)
  disposed = true
  eventSource?.close()
  clearTimeout(eventReconnectTimer)
  clearInterval(imageProgressTimer)
})
</script>

<template>
  <section class="page workspace-page">
    <UnsavedChangesDialog ref="unsavedDialog" :save="() => save.mutateAsync()" />
    <el-dialog v-model="validationDialog" title="运行前请先处理以下问题" width="720px" class="run-validation-dialog">
      <div class="run-validation-content">
        <h3>{{ validationSummary }}</h3>
        <p v-if="!blockingIssues.length">可以继续运行；下方文案提醒将在运行时自动处理。</p>
        <article v-for="(issue, index) in blockingIssues" :key="`${issue.product_id}-${issue.field}-${issue.code}-${index}`" class="run-validation-issue">
          <div><strong>{{ issueProductLabel(issue) }}</strong><p>{{ issue.message }}</p><small>{{ issueGuidance(issue) }}</small></div>
          <el-button type="primary" plain :disabled="editingLocked" @click="locateValidationIssue(issue)">{{ issue.code === 'TITLE_SOURCE_REVIEW_REQUIRED' ? '去核对名称' : '去处理' }}</el-button>
        </article>
        <template v-if="preparationWarnings.length">
          <h3>运行提醒 · {{ preparationWarnings.length }} 项</h3>
          <article v-for="(issue, index) in preparationWarnings" :key="`${issue.product_id}-${issue.field}-${issue.code}-${index}`" class="run-validation-issue is-warning">
            <div><strong>{{ issueProductLabel(issue) }}</strong><p>{{ issue.message }}</p><small>{{ issueGuidance(issue) }}</small></div>
            <el-button :disabled="editingLocked" @click="locateValidationIssue(issue)">查看处理入口</el-button>
          </article>
        </template>
      </div>
      <template #footer>
        <el-button :loading="validationPending || save.isPending.value" :disabled="editingLocked" @click="recheckValidation">重新校验</el-button>
        <el-button @click="validationDialog = false">返回表单</el-button>
      </template>
    </el-dialog>
    <PageHeader :title="batch.data.value?.name ?? '批次'" compact>
      <template #leading><el-button :icon="ArrowLeft" circle title="返回批次列表" aria-label="返回批次列表" @click="router.push('/')" /></template>
      <template #description><p class="batch-metadata"><span>{{ products.length }} 个商品 / {{ batch.data.value?.sku_count ?? 0 }} 个 SKU</span><span>{{ batch.data.value?.product_source === 'taobao' ? '淘宝源' : '亚马逊源' }}</span><span>图片文案 {{ batch.data.value?.image_text_language === 'zh-CN' ? '中文' : 'English' }}</span><span>{{ templateLabel }}</span></p></template>
      <WorkspaceHelp :context="store.activeTab === 'progress' ? 'workspace-progress' : store.activeTab === 'results' ? 'workspace-results' : 'workspace-review'" :template-key="templateKey" />
    </PageHeader>

    <nav class="workspace-actions" aria-label="商品生产操作步骤">
      <section class="workspace-action-group" aria-labelledby="prepare-heading">
        <div class="workspace-step-label"><span>1</span><strong id="prepare-heading">准备商品</strong><small>文件或图片</small></div>
        <div class="workspace-action-buttons"><el-button id="workspace-import" :icon="Upload" :disabled="editingLocked" @click="uploadDialog = true">导入文件</el-button><el-button id="workspace-process" :icon="Plus" :disabled="editingLocked || !(isMiaoshouForm || isAmazonForm)" @click="processingDialog = true">商品处理</el-button></div>
      </section>
      <section class="workspace-action-group" aria-labelledby="review-heading">
        <div class="workspace-step-label"><span>2</span><strong id="review-heading">核对并保存</strong><small :class="{ 'has-pending-edits': dirtyProductIds.length }">{{ dirtyProductIds.length ? `${dirtyProductIds.length} 个商品未保存` : '已保存' }}</small></div>
        <div class="workspace-action-buttons"><el-button id="workspace-save" :icon="Save" :loading="save.isPending.value" :disabled="!localDraft || editingLocked" @click="save.mutate()">保存草稿</el-button><el-button id="workspace-bulk-edit" :icon="Clipboard" :disabled="!products.length || editingLocked" @click="bulkDialog = true">批量修改</el-button></div>
      </section>
      <section class="workspace-action-group" aria-labelledby="run-heading">
        <div class="workspace-step-label"><span>3</span><strong id="run-heading">运行与交付</strong><small :title="runDisabledReason || '整批校验后启动，结果中心下载'">{{ runDisabledReason || '核对后运行' }}</small></div>
        <div class="workspace-action-buttons"><el-tooltip :content="runDisabledReason" :disabled="!runDisabledReason" placement="bottom"><span><el-button id="workspace-run" type="primary" :icon="Play" :loading="runPending" :disabled="!products.length || executionActive || assetPending || translationPending || save.isPending.value || importsBlockRun" @click="confirmAndRun">确认并运行</el-button></span></el-tooltip></div>
      </section>
    </nav>

    <el-alert v-if="batch.isError.value" title="批次加载失败" :description="batch.error.value?.message" type="error" show-icon :closable="false" />
    <div v-if="conflictMessage" class="workspace-conflict" role="alert">
      <el-alert :title="conflictMessage" type="warning" show-icon :closable="false" />
      <el-button v-if="conflictProductId || (selected && localDraft && selected.version > localDraft.version)" :icon="RotateCcw" :disabled="editingLocked" @click="loadServerDraft">载入服务器版本</el-button>
    </div>

    <el-tabs v-model="store.activeTab" class="workspace-tabs" :before-leave="beforeTabLeave">
      <el-tab-pane label="批次审核" name="review" class="review-pane">
        <section v-if="validationIssues.length" class="run-validation-summary" :class="{ 'has-blockers': blockingIssues.length }" role="status" aria-live="polite">
          <AlertCircle :size="20" />
          <div><strong>{{ validationSummary }}</strong><span v-if="preparationWarnings.length">另有 {{ preparationWarnings.length }} 项运行提醒</span></div>
          <el-button :type="blockingIssues.length ? 'warning' : 'primary'" plain @click="validationDialog = true">查看并处理</el-button>
        </section>
        <div v-if="importJobs.data.value?.length" class="review-overview">
          <section v-if="importJobs.data.value?.length" class="import-monitor" :class="{ 'is-collapsed': !importDetailsOpen }">
            <div class="section-heading import-monitor-heading">
              <div class="import-monitor-summary"><h2>文件解析</h2><p role="status" :title="importSummary">{{ importSummary }}</p></div>
              <div class="import-monitor-actions">
                <el-button text size="small" :icon="importDetailsOpen ? ChevronUp : ChevronDown" :aria-expanded="importDetailsOpen" aria-controls="finished-import-jobs" @click="importDetailsOpen = !importDetailsOpen">{{ importDetailsOpen ? '收起详情' : '查看详情' }}</el-button>
                <el-button v-if="importDetailsOpen && finishedImports.length" text size="small" :icon="showFinishedImports ? ChevronUp : ChevronDown" :aria-expanded="showFinishedImports" aria-controls="finished-import-jobs" @click="showFinishedImports = !showFinishedImports">{{ showFinishedImports ? '收起已结束' : `展开已结束 ${finishedImports.length} 项` }}</el-button>
              </div>
            </div>
            <div v-if="importDetailsOpen" v-show="visibleImports.length" id="finished-import-jobs" class="import-job-list">
              <article v-for="job in visibleImports" :key="job.id" class="import-job" :class="`is-${job.status}`">
                <component :is="job.status === 'failed' ? AlertCircle : job.status === 'completed' ? FileCheck2 : LoaderCircle" :size="20" :class="{ spinning: ['pending', 'parsing'].includes(job.status) }" />
                <div class="import-job-main">
                  <div class="import-job-title"><strong>{{ job.filename }}</strong><div class="import-job-actions"><el-tag size="small" :type="job.status === 'failed' ? 'danger' : job.status === 'completed' ? 'success' : 'info'">{{ job.summary.processing_stage && job.status === 'parsing' ? job.summary.processing_stage : importStatusLabel[job.status] ?? job.status }}</el-tag><el-button v-if="job.kind === 'product_processing' && ['pending', 'parsing', 'waiting_rate_limit'].includes(job.status)" :icon="X" circle size="small" title="取消商品处理" aria-label="取消商品处理" :loading="cancellingProcessingIds.has(job.id)" @click="cancelProcessing(job)" /><el-button v-if="job.kind === 'product_processing' && job.status === 'failed'" :icon="RotateCcw" circle size="small" title="重试商品处理" :disabled="editingLocked" @click="retryProcessing(job)" /><el-button :icon="Trash2" circle size="small" title="删除导入文件" :disabled="job.status === 'parsing'" @click="removeImport(job)" /></div></div>
                  <p v-if="job.status === 'failed'">{{ job.error_message || '文件解析失败，请检查内容后重新上传' }}</p>
                  <p v-else-if="job.status === 'cancelled'">{{ job.error_message || '商品处理已取消' }}</p>
                  <template v-else-if="job.status === 'completed'">
                    <p>识别 {{ job.summary.image_count ?? 0 }} 张图片；已填入 {{ job.summary.detected_fields?.length ?? 0 }} 个字段</p>
                    <div v-if="job.summary.missing_fields?.length" class="missing-fields"><span>仍需填写</span><el-tag v-for="field in job.summary.missing_fields" :key="field" size="small" type="warning" effect="plain">{{ field }}</el-tag></div>
                    <el-alert v-if="job.summary.vision?.same_subject === false" title="图片中识别到不同商品主体，请核对图片归属" type="warning" show-icon :closable="false" />
                    <el-alert v-else-if="job.error_code || job.error_message || job.summary.vision?.warnings?.length" :title="job.error_message || job.summary.vision?.warnings?.join('；') || '解析已完成，部分识别结果仍需人工核对'" type="warning" show-icon :closable="false" />
                  </template>
                  <p v-else-if="job.kind === 'product_processing'">{{ processingProgressLabel(job) }}</p>
                  <p v-else-if="importIsStalled(job)" class="error-text">等待超过 1 分钟，后台解析服务可能未运行或队列繁忙。可删除后重试，或检查 worker 服务。</p>
                  <p v-else>文件已安全保存，后台正在提取文字、图片角色和商品主体。</p>
                </div>
              </article>
            </div>
          </section>
        </div>
        <div v-if="products.length" class="review-layout">
          <aside class="product-list" aria-label="商品列表">
            <div class="list-title"><span>商品</span><el-tag size="small" effect="plain">{{ products.length }}</el-tag></div>
            <div class="product-list-scroll" tabindex="0" aria-label="滚动商品列表">
              <button v-for="(product, index) in products" :key="product.id" class="product-item" :class="{ active: product.id === store.selectedProductId }" :aria-current="product.id === store.selectedProductId ? 'true' : undefined" :title="String(product.spu.value || product.title.value || `未命名商品 ${index + 1}`)" :disabled="assetPending || translationPending || savingDrafts" @click="store.selectedProductId = product.id">
                <img v-if="product.assets[0]" class="product-thumb" :src="`/api/v1/assets/${product.assets[0].id}/preview`" alt="" loading="lazy" />
                <span v-else class="product-index">{{ index + 1 }}</span>
                <span><strong>{{ draftCache[product.id]?.title.value || product.spu.value || product.title.value || `未命名商品 ${index + 1}` }}</strong><small>{{ product.skus.length }} 个 SKU · {{ dirtyProductIds.includes(product.id) ? '未保存' : statusLabel[product.status] ?? product.status }}</small></span>
              </button>
            </div>
          </aside>

          <main v-if="localDraft" ref="editorRef" class="editor" tabindex="0" aria-label="商品表单">
            <div v-if="hasTitleReview" class="title-review-trigger" :class="{ 'is-pending': titleReviewPending }" data-validation-field="title-review">
              <component :is="titleReviewPending ? AlertCircle : CheckCircle2" :size="20" class="title-review-status-icon" aria-hidden="true" />
              <div class="title-review-summary">
                <div class="title-review-summary-heading"><strong>商品名称核对</strong><el-tag size="small" :type="titleReviewPending ? 'warning' : 'success'">{{ titleReviewPending ? '待人工确认' : '已确认' }}</el-tag></div>
                <p>{{ titleReviewPending ? '图片文字识别存在疑问，请对照原图确认商品名称，避免用错字。' : '商品名称已人工核对，可随时查看原图和确认内容。' }}</p>
              </div>
              <el-button id="workspace-title-review" :type="titleReviewPending ? 'warning' : 'default'" :plain="!titleReviewPending" :icon="titleReviewPending ? FileCheck2 : Eye" aria-haspopup="dialog" :aria-expanded="titleReviewDialog" @click="openTitleReview">{{ titleReviewPending ? '对照原图确认' : '查看核对详情' }}</el-button>
            </div>
            <section v-if="isMiaoshouForm" class="form-section">
              <div class="section-heading product-form-heading"><div class="section-title-group"><h2>{{ isCrossborder ? '妙手跨境商品信息' : '妙手商品信息' }}</h2><el-tag effect="plain">{{ isCrossborder ? '22 列模板' : '17 列模板' }}</el-tag></div><el-button v-if="isCrossborder" id="workspace-translate" :icon="RotateCcw" :loading="translationPending" :disabled="editingLocked || save.isPending.value" @click="retranslateCopy">重新翻译</el-button></div>
              <el-alert v-if="isCrossborder && crossborderCopyError" :title="crossborderCopyError" type="error" show-icon :closable="false" />
              <el-form label-position="top" class="form-grid" :disabled="editingLocked">
                <el-form-item label="商品ID" data-validation-field="spu" required><el-input v-model="localDraft.spu.value" maxlength="150" show-word-limit @update:model-value="markManual(localDraft.spu)" /><small class="field-source">同一商品的多个 SKU 共用该商品ID</small></el-form-item>
                <el-form-item :label="isCrossborder ? '英文商品标题' : '中文商品标题'" data-validation-field="title" required><el-input v-model="localDraft.title.value" :minlength="selectedTemplate?.title_min_length ?? 1" :maxlength="selectedTemplate?.title_max_length ?? 150" show-word-limit @update:model-value="markManual(localDraft.title)" /><small class="field-source">1-150 个字符 · {{ sourceLabel[localDraft.title.source] }}</small></el-form-item>
                <el-form-item v-if="isCrossborder" label="重量（kg）" data-validation-field="weight"><el-input-number v-model="localDraft.weight.value" :min="0" :precision="3" controls-position="right" @update:model-value="markManual(localDraft.weight)" /></el-form-item>
                <el-form-item v-if="isCrossborder" label="货源类目（英文）"><el-input v-model="crossborderCategory" clearable /></el-form-item>
                <el-form-item label="主标题" data-validation-field="main_image_title"><el-input v-model="localDraft.main_image_title.value" @update:model-value="markManual(localDraft.main_image_title)" /></el-form-item>
                <el-form-item label="副标题"><el-input v-model="localDraft.main_image_subtitle.value" @update:model-value="markManual(localDraft.main_image_subtitle)" /></el-form-item>
                <el-form-item label="材质"><el-input v-model="localDraft.material.value" @update:model-value="markManual(localDraft.material)" /></el-form-item>
                <el-form-item label="组成颜色"><el-select v-model="localDraft.component_colors" multiple filterable allow-create default-first-option placeholder="输入颜色后回车" @update:model-value="localDraft.component_colors_source = 'manual'"><el-option v-for="color in localDraft.component_colors" :key="color" :label="color" :value="color" /></el-select></el-form-item>
                <el-form-item label="商品长度（mm）" data-validation-field="product_length"><el-input-number v-model="localDraft.product_length.value" :min="0" :precision="2" controls-position="right" @update:model-value="markManual(localDraft.product_length)" /></el-form-item>
                <el-form-item label="商品宽度（mm）" data-validation-field="product_width"><el-input-number v-model="localDraft.product_width.value" :min="0" :precision="2" controls-position="right" @update:model-value="markManual(localDraft.product_width)" /></el-form-item>
                <el-form-item label="商品高度（mm）" data-validation-field="product_height"><el-input-number v-model="localDraft.product_height.value" :min="0" :precision="2" controls-position="right" @update:model-value="markManual(localDraft.product_height)" /></el-form-item>
                <el-form-item label="尺寸明细（04 图）" class="form-field-wide"><el-input v-model="dimensionDetails" type="textarea" :rows="5" /></el-form-item>
                <el-form-item label="商品属性" class="form-field-wide"><el-input v-model="miaoshouAttributes" type="textarea" :rows="3" maxlength="1000" show-word-limit placeholder="可填写材质、功能、适用场景等已确认事实；选填" /><small v-if="!isCrossborder" class="field-source">写入模板 Q 列；请勿填写未经确认的品牌、材质或认证</small></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书类目"><el-input v-model="xiaohongshuCategory" :placeholder="xiaohongshuSettings?.category || '留空继承公共信息'" maxlength="500" clearable /></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书品牌"><el-input v-model="xiaohongshuBrand" :placeholder="xiaohongshuSettings?.brand || '留空继承公共信息'" maxlength="200" clearable /></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书模板尺码"><el-input v-model="xiaohongshuSize" placeholder="XL" maxlength="80" clearable /></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书重量（g）"><el-input-number v-model="xiaohongshuWeight" :min="1" controls-position="right" /></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书运费模板"><el-input v-model="xiaohongshuFreight" :placeholder="xiaohongshuSettings?.freight_template || '留空继承公共信息'" maxlength="200" clearable /></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书物流方案"><el-input v-model="xiaohongshuLogistics" :placeholder="xiaohongshuSettings?.logistics_plan || '留空继承公共信息'" maxlength="200" clearable /></el-form-item>
                <el-form-item v-if="isDomesticMiaoshou" label="小红书七天无理由退货"><el-select v-model="xiaohongshuReturnPolicy" clearable :placeholder="xiaohongshuSettings?.return_policy || '留空继承公共信息'"><el-option label="支持" value="支持" /><el-option label="不支持" value="不支持" /></el-select></el-form-item>
              </el-form>
            </section>

            <section v-else class="form-section">
              <div class="section-heading product-form-heading"><h2>基础信息</h2><el-button v-if="isAmazonForm" id="workspace-translate" :icon="RotateCcw" :loading="translationPending" :disabled="editingLocked || save.isPending.value" @click="retranslateCopy">补全英文文案</el-button></div>
              <el-alert v-if="isAmazonForm && amazonCopyError" :title="amazonCopyError" type="warning" show-icon :closable="false" />
              <el-form label-position="top" class="form-grid" :disabled="editingLocked">
                <el-form-item label="商品原始名称" data-validation-field="title"><el-input v-model="localDraft.title.value" maxlength="150" show-word-limit @update:model-value="markManual(localDraft.title)" /><small class="field-source">用于原图名称核对；导出使用 Listing 发布英文标题 · {{ sourceLabel[localDraft.title.source] }}</small></el-form-item>
                <el-form-item label="SPU（商品组编码）" data-validation-field="spu" required><el-input v-model="localDraft.spu.value" @update:model-value="markManual(localDraft.spu)" /></el-form-item>
                <el-form-item label="平台类目 ID" data-validation-field="category_id" required><el-input v-model="localDraft.category_id.value" inputmode="numeric" @update:model-value="markManual(localDraft.category_id)" /><small class="field-source">1-99999 的纯数字</small></el-form-item>
                <el-form-item label="品牌 ID" data-validation-field="brand_id" required><el-input v-model="localDraft.brand_id.value" inputmode="numeric" @update:model-value="markManual(localDraft.brand_id)" /><small class="field-source">0-999999 的纯数字</small></el-form-item>
                <el-form-item label="重量（kg）" data-validation-field="weight" required><el-input-number v-model="localDraft.weight.value" :min="0" :precision="3" controls-position="right" @update:model-value="markManual(localDraft.weight)" /></el-form-item>
                <el-form-item label="商品长度（mm）" data-validation-field="product_length" required><el-input-number v-model="localDraft.product_length.value" :min="0" :precision="2" controls-position="right" @update:model-value="markManual(localDraft.product_length)" /></el-form-item>
                <el-form-item label="商品宽度（mm）" data-validation-field="product_width" required><el-input-number v-model="localDraft.product_width.value" :min="0" :precision="2" controls-position="right" @update:model-value="markManual(localDraft.product_width)" /></el-form-item>
                <el-form-item label="商品高度（mm）" data-validation-field="product_height" required><el-input-number v-model="localDraft.product_height.value" :min="0" :precision="2" controls-position="right" @update:model-value="markManual(localDraft.product_height)" /></el-form-item>
                <el-form-item label="商品配色 / 组成色"><el-select v-model="localDraft.component_colors" multiple filterable allow-create default-first-option placeholder="输入颜色后回车" @update:model-value="localDraft.component_colors_source = 'manual'"><el-option v-for="color in localDraft.component_colors" :key="color" :label="color" :value="color" /></el-select><small class="field-source">同一商品的固定配色，不生成颜色选项或额外 SKU</small></el-form-item>
                <el-form-item label="尺码模板 ID" data-validation-field="size_template_id"><el-input v-model="localDraft.size_template_id.value" inputmode="numeric" @update:model-value="markManual(localDraft.size_template_id)" /><small class="field-source">非必填；填写时仅限 0-999999</small></el-form-item>
                <el-form-item label="物流标签（空白默认为 1）"><el-input-number v-model="localDraft.dangerous_goods_code.value" :min="0" controls-position="right" @update:model-value="markManual(localDraft.dangerous_goods_code)" /></el-form-item>
              </el-form>
            </section>

            <section v-if="!isMiaoshouForm" class="form-section">
              <h2 id="workspace-listing-heading">Listing</h2>
              <el-form label-position="top" :disabled="editingLocked">
                <el-form-item label="发布英文标题" data-validation-field="listing.english_title" required><el-input v-model="localDraft.listing.english_title.value" minlength="30" maxlength="150" show-word-limit @update:model-value="markManual(localDraft.listing.english_title)" /><small class="field-source">30-150 个英文字符；直接用于 Amazon 导出，留空时使用商品原始名称 · {{ sourceLabel[localDraft.listing.english_title.source] }}</small></el-form-item>
                <el-form-item v-for="(bullet, index) in localDraft.listing.bullet_points" :key="index" :label="`五点描述 ${index + 1}`" :data-validation-field="`listing.bullet_points.${index}`">
                  <el-input v-model="bullet.value" type="textarea" :rows="2" maxlength="500" show-word-limit @update:model-value="markManual(bullet)" />
                </el-form-item>
                <el-form-item label="产品描述" data-validation-field="listing.description"><el-input v-model="localDraft.listing.description.value" type="textarea" :rows="4" @update:model-value="markManual(localDraft.listing.description)" /></el-form-item>
                <el-form-item label="搜索词" data-validation-field="listing.search_terms"><el-input v-model="localDraft.listing.search_terms.value" @update:model-value="markManual(localDraft.listing.search_terms)" /></el-form-item>
              </el-form>
            </section>

            <section class="form-section" aria-label="价格设置">
              <div id="workspace-sku-heading" class="section-heading"><div><h2>{{ isMiaoshouForm ? '妙手 SKU 信息' : 'SKU' }}</h2><p v-if="isMiaoshouForm">每个 SKU 对应模板一行；规格为空时可作为单规格商品。</p></div><el-button :icon="Plus" :disabled="editingLocked" @click="addSku">新增变体</el-button></div>
              <div class="sku-editor-list">
                <article v-for="(sku, index) in localDraft.skus" :key="sku.id" class="sku-editor-row" :data-validation-field="`skus.${index}.upload_sku_image`">
                  <div class="sku-row-heading">
                    <strong>变体 {{ index + 1 }}</strong>
                    <div class="sku-row-actions">
                      <el-checkbox v-model="sku.upload_sku_image" :disabled="editingLocked">{{ isMiaoshouForm ? '填写 SKU 规格图' : '上传 SKU 图片' }}</el-checkbox>
                      <el-button :icon="X" circle title="删除 SKU" :disabled="editingLocked || localDraft.skus.length === 1" @click="removeSku(index)" />
                    </div>
                  </div>
                  <el-form label-position="top" class="form-grid sku-form-grid" :disabled="editingLocked">
                    <el-form-item :label="isMiaoshouForm ? 'SKU编码' : 'SKU 编码'" :data-validation-field="`skus.${index}.sku`" required><el-input v-model="sku.sku.value" maxlength="150" show-word-limit @update:model-value="markManual(sku.sku)" /></el-form-item>
                    <el-form-item v-if="isMiaoshouForm" label="SKU规格名称" :data-validation-field="`skus.${index}.sku_spec_name`"><el-input v-model="sku.sku_spec_name.value" placeholder="例如：颜色" @update:model-value="markManual(sku.sku_spec_name)" /><small v-for="warning in sku.sku_spec_name.source !== 'manual' ? sku.sku_spec_name.warnings : []" :key="warning" class="field-source error-text">{{ warning }}</small></el-form-item>
                    <el-form-item label="规格 1" :data-validation-field="`skus.${index}.spec_1`" :required="!isMiaoshouForm"><el-input v-model="sku.spec_1.value" :placeholder="isMiaoshouForm ? '例如：白色' : 'color:Black'" @update:model-value="markManual(sku.spec_1)" /></el-form-item>
                    <el-form-item label="规格 2" :data-validation-field="`skus.${index}.spec_2`"><el-input v-model="sku.spec_2.value" :placeholder="isMiaoshouForm ? '例如：L（可选）' : 'size:L（可选）'" @update:model-value="markManual(sku.spec_2)" /></el-form-item>
                    <el-form-item v-if="specDimensions >= 3 || sku.spec_3.value" label="规格 3" :data-validation-field="`skus.${index}.spec_3`"><el-input v-model="sku.spec_3.value" :placeholder="specDimensions < 3 ? '合并到前两列后清空' : '可选'" @update:model-value="markManual(sku.spec_3)" /><small v-if="specDimensions < 3" class="field-source error-text">当前模板仅支持两列规格，请将历史第三规格合并到前两列后清空。</small></el-form-item>
                    <el-form-item :id="index === 0 ? 'workspace-pricing-heading' : undefined" :label="isMiaoshouForm ? 'SKU价格' : '售价'" :data-validation-field="`skus.${index}.price`" required>
                      <div class="sku-price-controls">
                        <el-input-number :model-value="sku.price.value" :min="0" :precision="2" controls-position="right" @update:model-value="setSkuPrice(sku, $event)" />
                        <el-select v-model="priceMode" class="pricing-mode-select" :aria-label="`变体 ${index + 1} 定价方式`" :disabled="editingLocked"><el-option v-for="option in priceModeOptions" :key="option.value" :value="option.value" :label="option.label" /></el-select>
                      </div>
                      <small class="field-source">定价方式对当前商品全部 SKU 生效；直接改价将切换为自定义价格。</small>
                    </el-form-item>
                    <el-form-item :label="isMiaoshouForm ? 'SKU库存' : '库存'" :data-validation-field="`skus.${index}.stock`" required><el-input-number v-model="sku.stock.value" :min="0" :max="99999" :precision="0" controls-position="right" @update:model-value="markManual(sku.stock)" /></el-form-item>
                  </el-form>
                </article>
              </div>
              <div v-if="automaticPricing" class="sku-formula-pricing" aria-label="商品定价" data-validation-field="pricing">
                <div class="section-heading"><h3>{{ isOverseasPricing ? '国外定价' : '国内定价' }}（{{ pricingCurrency }}）</h3><span v-if="pricingPreview.isFetching.value">计算中...</span></div>
                <el-form label-position="top" class="form-grid" :disabled="editingLocked">
                  <el-form-item label="目标毛利率（%）"><el-input-number v-model="pricingMargin" :min="0" :max="99.99" :precision="2" :step="0.01" controls-position="right" /></el-form-item>
                  <el-form-item label="折扣"><el-input-number v-model="pricingDiscount" :min="0.1" :max="10" :precision="1" controls-position="right" /></el-form-item>
                  <el-form-item v-if="isOverseasPricing" label="导出货币"><el-segmented v-model="pricingCurrency" class="pricing-currency" block :options="['USD', 'CNY']" /></el-form-item>
                  <el-form-item v-if="isOverseasPricing" label="汇率（1 USD = CNY）"><el-input-number v-model="pricingExchangeRate" :min="0.0001" :precision="4" :step="0.01" controls-position="right" /></el-form-item>
                </el-form>
                <el-alert v-if="pricingError" :title="pricingError" type="warning" show-icon :closable="false" />
                <dl class="pricing-summary">
                  <div><dt>产品体积（cm³）</dt><dd>{{ pricingPreview.data.value?.volume_cm3 ?? '-' }}</dd></div>
                  <div><dt>生产成本（元）</dt><dd>{{ pricingPreview.data.value?.production_cost_display ?? '-' }}</dd></div>
                  <div><dt>理论售价（{{ pricingCurrency }}）</dt><dd>{{ pricingPreview.data.value?.rounded_price ?? '-' }}</dd></div>
                  <div><dt>最终售价（{{ pricingCurrency }}）</dt><dd>{{ pricingPreview.data.value?.final_price ?? '-' }}</dd></div>
                  <div v-if="isOverseasPricing"><dt>美元售价（USD）</dt><dd>{{ pricingPreview.data.value?.usd_price ?? '-' }}</dd></div>
                  <div><dt>实际毛利率</dt><dd>{{ pricingPreview.data.value ? `${pricingPreview.data.value.actual_margin}%` : '-' }}</dd></div>
                </dl>
              </div>
            </section>

            <section class="form-section">
              <h2 id="workspace-assets-heading" data-validation-field="assets">图片资产</h2>
              <input ref="assetInput" class="asset-file-input" type="file" multiple accept=".jpg,.jpeg,.png,.webp" aria-label="选择商品图片" @change="onAssetFilesSelected" />
              <div class="asset-sections">
                <section v-for="section in imageSections" :key="section.key" class="asset-section">
                  <div class="asset-section-heading">
                    <strong>{{ section.label }}</strong><el-tag size="small" effect="plain">{{ section.assets.length }} 张</el-tag>
                    <el-button class="asset-add-button" size="small" :icon="Plus" :disabled="editingLocked || save.isPending.value" @click="chooseAssetFiles(section.roles[0])">新增图片</el-button>
                  </div>
                  <div v-if="section.assets.length" class="asset-grid">
                    <div v-for="asset in section.assets" :key="asset.id" class="asset-item">
                      <img :src="`/api/v1/assets/${asset.id}/preview`" :alt="asset.filename" />
                      <div class="asset-meta">
                        <el-select :model-value="asset.role" size="small" :disabled="editingLocked" @change="setAssetRole(asset.id, $event)"><el-option v-for="option in assetRoleOptions" :key="option.value" :label="option.label" :value="option.value" /></el-select><span>{{ asset.width }} × {{ asset.height }}</span><small>{{ asset.filename }}</small>
                        <div v-if="slottedAssetRoles.has(asset.role)" class="asset-controls"><el-select :model-value="asset.sku_id" size="small" clearable filterable :disabled="editingLocked" placeholder="选择对应 SKU" @change="setAssetSku(asset.id, $event)"><el-option v-for="(sku, index) in localDraft.skus" :key="sku.id" :label="sku.sku.value || `变体 ${index + 1}`" :value="sku.id" /></el-select></div>
                        <small v-if="assetBindingWarning(asset)" class="asset-binding-warning">{{ assetBindingWarning(asset) }}</small>
                      </div>
                      <el-tooltip content="删除图片" placement="top"><el-button class="asset-delete-button" :icon="Trash2" circle size="small" type="danger" plain :loading="deletingAssetId === asset.id" :disabled="editingLocked || save.isPending.value" :aria-label="`删除图片 ${asset.filename}`" @click="removeAsset(asset)" /></el-tooltip>
                    </div>
                  </div>
                  <p v-else class="asset-empty">暂无图片</p>
                </section>
              </div>
            </section>
          </main>
        </div>
        <el-empty v-else description="导入 DOCX、TXT、JSON 或 ZIP/RAR，或手工添加商品"><el-button type="primary" :icon="Upload" @click="uploadDialog = true">导入文件</el-button></el-empty>
      </el-tab-pane>

      <el-tab-pane label="执行进度" name="progress">
        <div id="workspace-progress-summary" class="progress-summary">
          <div><span>已完成商品</span><strong>{{ products.filter((p) => p.status.startsWith('completed')).length }} / {{ products.length }}</strong></div>
          <div><span>SKU 行数</span><strong>{{ batch.data.value?.sku_count ?? 0 }}</strong></div>
          <div><span>批次状态</span><strong><StatusBadge :status="batch.data.value?.status ?? ''" :label="statusLabel[batch.data.value?.status ?? ''] ?? '-'" /></strong></div>
          <el-button id="workspace-cancel" type="danger" plain :disabled="batch.data.value?.status === 'cancelled' || !executionActive" @click="cancelBatch">取消批次</el-button>
        </div>
        <el-table id="workspace-progress-products" :data="products" class="data-table">
          <el-table-column label="商品"><template #default="scope">{{ scope.row.spu.value || scope.row.title.value || `未命名商品 ${scope.$index + 1}` }}</template></el-table-column>
          <el-table-column label="当前阶段" min-width="250"><template #default="scope"><StatusBadge :status="scope.row.status" :label="stageProgressLabel(scope.row)" /></template></el-table-column>
          <el-table-column label="执行信息" min-width="300"><template #default="scope"><span :class="{ 'error-text': scope.row.last_error }">{{ executionInfo(scope.row) }}</span></template></el-table-column>
          <el-table-column label="SKU" width="100"><template #default="scope">{{ scope.row.skus.length }}</template></el-table-column>
          <el-table-column width="90" align="right"><template #default="scope"><el-button :icon="RotateCcw" circle title="重试商品" :loading="retryingProductId === scope.row.id" :disabled="batch.data.value?.status === 'cancelled' || !['failed','completed_with_blockers'].includes(scope.row.status)" @click="retryProduct(scope.row.id)" /></template></el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane label="结果中心" name="results">
        <div id="workspace-results-summary" class="metric-strip">
          <div><span>商品/SPU</span><strong>{{ products.length }}</strong></div>
          <div><span>SKU 行</span><strong>{{ batch.data.value?.sku_count ?? 0 }}</strong></div>
          <div><span>有问题的商品/批次</span><strong>{{ blockers.data.value?.length ?? 0 }}</strong></div>
        </div>
        <section class="result-actions" aria-label="下载文件">
          <div class="result-actions-heading">
            <h2>下载文件</h2>
            <el-button v-if="isMiaoshouForm || isAmazonForm" class="result-export-refresh" :icon="RotateCcw" :loading="refreshingExport" :disabled="!canRefreshExport" @click="refreshLatestExport">{{ isDomesticMiaoshou ? '重新导出抖音与小红书' : '重新生成最新 XLSX' }}</el-button>
          </div>
          <div v-if="isMiaoshouForm || isAmazonForm" class="result-download-group">
            <h3>{{ isCrossborder ? '妙手跨境' : isDomesticMiaoshou ? '抖音抖店' : 'Amazon' }}</h3>
            <div class="result-download-links">
              <a class="el-button el-button--primary" :href="`/api/v1/batches/${batchId}/result.xlsx`"><Download :size="16" />{{ isCrossborder ? '下载妙手跨境 XLSX' : isMiaoshouForm ? '下载妙手抖店 XLSX' : '下载 Amazon 批量导入 XLSX' }}</a>
              <a class="el-button" :href="`/api/v1/batches/${batchId}/validated-result.xlsx`"><FileCheck2 :size="16" />下载仅通过校验的数据</a>
            </div>
          </div>
          <div v-if="isDomesticMiaoshou && xiaohongshuPackages.length" class="result-download-group">
            <h3>小红书千帆</h3>
            <div class="result-download-links">
              <template v-for="(item, index) in xiaohongshuPackages" :key="item.id">
                <a v-if="isCurrentXiaohongshuPackage(item)" class="el-button el-button--primary" :href="`/api/v1/artifacts/${item.id}/download`"><Download :size="16" />下载小红书妙手 ZIP{{ xiaohongshuPackages.length > 1 ? `（${index + 1}）` : '' }}</a>
                <el-button v-else disabled :title="`${item.filename} 已过期，请重新导出`"><Download :size="16" />{{ item.filename }} · 需刷新</el-button>
              </template>
            </div>
          </div>
        </section>
        <section v-if="isDomesticMiaoshou" class="form-section">
          <div class="section-heading xiaohongshu-heading"><h2>小红书千帆公共信息</h2><el-tag effect="plain">{{ xiaohongshuStatus }} · {{ xiaohongshuExport.data.value?.ready_count ?? 0 }} 个商品</el-tag></div>
          <el-alert v-if="xiaohongshuExportGuide" class="xiaohongshu-export-guide" :title="xiaohongshuExportGuide.title" :description="xiaohongshuExportGuide.description" :type="xiaohongshuExportGuide.type" show-icon :closable="false" />
          <el-form v-if="xiaohongshuSettings" label-position="top" class="form-grid" @input="xiaohongshuDirty = true" @change="xiaohongshuDirty = true">
            <el-form-item label="小红书品牌"><el-input v-model="xiaohongshuSettings.brand" maxlength="200" /></el-form-item>
            <el-form-item label="小红书类目"><el-input v-model="xiaohongshuSettings.category" maxlength="500" /></el-form-item>
            <el-form-item label="小红书运费模板"><el-input v-model="xiaohongshuSettings.freight_template" maxlength="200" /></el-form-item>
            <el-form-item label="小红书物流方案"><el-input v-model="xiaohongshuSettings.logistics_plan" maxlength="200" /></el-form-item>
            <el-form-item label="小红书七天无理由退货"><el-select v-model="xiaohongshuSettings.return_policy" clearable @change="xiaohongshuDirty = true"><el-option label="支持" value="支持" /><el-option label="不支持" value="不支持" /></el-select></el-form-item>
          </el-form>
          <div class="table-actions"><el-button :icon="Save" :loading="savingXiaohongshu" :disabled="!xiaohongshuSettings || !xiaohongshuDirty" @click="saveXiaohongshuOnly">保存公共信息</el-button></div>
        </section>
        <section class="batch-image-results">
          <el-collapse v-model="expandedResultProducts">
            <el-collapse-item v-for="productImages in generatedProducts" :key="productImages.product_id" :name="productImages.product_id" class="generated-product-results">
              <template #title>
                <div class="generated-product-heading">
                  <div class="generated-product-title"><h3>{{ productDisplayName(productImages.product_id) }}</h3><p>{{ productSpu(productImages.product_id) }} · 已生成 {{ generatedCount(productImages) }}/{{ productImages.expected_count }} 张 · {{ imageStrategyLabel(productImages.strategy_version) }}</p></div>
                  <div class="generated-product-summary"><el-button v-if="subjectReviewCanApprove(productImages)" :icon="CheckCircle2" type="warning" plain size="small" :loading="approvingSubjectProductId === productImages.product_id" @click.stop="approveGeneratedSubjectReview(productImages.product_id)">人工确认主体并继续</el-button><el-tag v-if="productImages.slots.some(slot => imageSlotIsActive(productImages.product_id, slot))" type="warning" effect="plain">{{ productImages.slots.filter(slot => imageSlotIsActive(productImages.product_id, slot)).length }} 张图片处理中</el-tag><el-tag v-if="productBlockerCount(productImages.product_id)" type="danger" effect="plain">{{ productBlockerCount(productImages.product_id) }} 个阻塞</el-tag><el-tag effect="plain">{{ statusLabel[productStatus(productImages.product_id)] ?? productStatus(productImages.product_id) }}</el-tag></div>
                </div>
              </template>
              <template v-if="expandedResultProducts.includes(productImages.product_id)">
                <el-alert v-if="generatedCount(productImages) < productImages.expected_count" class="generated-product-warning" title="部分图片尚未生成" type="warning" show-icon :closable="false" />
                <div class="generated-product-grid">
                  <article v-for="slot in productImages.slots" :key="slot.slot" class="batch-image-item" :class="{ 'is-missing': !imageForSlot(productImages, slot.slot), 'is-processing': imageSlotIsActive(productImages.product_id, slot) }" :aria-busy="imageSlotIsActive(productImages.product_id, slot)">
                    <template v-if="imageForSlot(productImages, slot.slot)">
                      <button class="generated-preview-trigger" type="button" :aria-label="`预览${slot.label}`" @click="openGeneratedPreview(productImages, slot.slot)"><img :key="imageForSlot(productImages, slot.slot)!.preview_url" :src="imageForSlot(productImages, slot.slot)!.preview_url" :alt="slot.label" @error="markGeneratedImageFailed(imageForSlot(productImages, slot.slot)!.preview_url)" /></button>
                      <div class="generated-image-meta">
                        <strong>{{ slot.label }}</strong>
                        <small>{{ slot.usage }} · {{ imageForSlot(productImages, slot.slot)!.status === 'uploaded' ? '已上传验证' : '已生成待上传' }}</small>
                        <small class="image-task-progress" :class="{ 'image-load-error': slot.task_status === 'failed' }" role="status"><LoaderCircle v-if="imageSlotIsActive(productImages.product_id, slot)" :size="12" class="spinning" />{{ imageSlotProgressLabel(productImages.product_id, slot, true) }}</small>
                        <small v-if="imageSlotIsActive(productImages.product_id, slot)">{{ imageProcessingPreviewLabel(slot) }}</small>
                        <small v-if="slot.progress?.review_reason && imageSlotIsActive(productImages.product_id, slot)">{{ slot.progress.review_reason }}</small>
                        <small v-if="slot.subject_review && slot.subject_review.decision !== 'pass' && !imageSlotIsActive(productImages.product_id, slot)" class="image-load-error">主体复核{{ slot.subject_review.decision === 'fail' ? '失败' : slot.subject_review.decision === 'unavailable' ? '不可用' : '不确定' }} · 置信度 {{ slot.subject_review.confidence ?? 0 }} · {{ slot.subject_review.reason || '结果不确定' }}</small>
                        <small v-if="failedGeneratedImageUrls.has(imageForSlot(productImages, slot.slot)!.preview_url)" class="image-load-error">浏览器加载失败，可下载原图后检查</small>
                      </div>
                      <div class="table-actions"><el-button :icon="Eye" circle title="预览图片" @click="openGeneratedPreview(productImages, slot.slot)" /><el-button :icon="Clipboard" circle title="复制 URL" @click="copyGeneratedUrl(imageForSlot(productImages, slot.slot)!)" /><el-button :icon="Download" circle title="下载原图" tag="a" :href="imageForSlot(productImages, slot.slot)!.download_url" /><el-button :icon="RotateCcw" circle title="重新生成此图片" :loading="imageSlotIsActive(productImages.product_id, slot)" :disabled="!imageSlotCanRetry(productImages, slot)" @click="retryGeneratedImage(productImages.product_id, slot.slot)" /></div>
                    </template>
                    <template v-else>
                      <div class="image-slot-placeholder"><strong>{{ slot.label }}</strong><small>{{ slot.usage }}</small><small class="image-task-progress" :class="{ 'image-load-error': slot.task_status === 'failed' }" role="status"><LoaderCircle v-if="imageSlotIsActive(productImages.product_id, slot)" :size="12" class="spinning" />{{ imageSlotProgressLabel(productImages.product_id, slot, false) }}</small><small v-if="slot.subject_review && slot.subject_review.decision !== 'pass' && !imageSlotIsActive(productImages.product_id, slot)" class="image-load-error">主体复核{{ slot.subject_review.decision === 'fail' ? '失败' : slot.subject_review.decision === 'unavailable' ? '不可用' : '不确定' }} · 置信度 {{ slot.subject_review.confidence ?? 0 }} · {{ slot.subject_review.reason || '结果不确定' }}</small></div>
                      <el-button class="missing-slot-retry" :icon="RotateCcw" circle title="重新生成此图片" :loading="imageSlotIsActive(productImages.product_id, slot)" :disabled="!imageSlotCanRetry(productImages, slot)" @click="retryGeneratedImage(productImages.product_id, slot.slot)" />
                    </template>
                  </article>
                </div>
              </template>
            </el-collapse-item>
          </el-collapse>
        </section>
        <el-table v-if="blockers.data.value?.length" :data="blockers.data.value" class="data-table blocker-table">
          <el-table-column label="商品" min-width="180"><template #default="scope">{{ productDisplayName(scope.row.product_id) }}</template></el-table-column>
          <el-table-column prop="message" label="阻塞原因" min-width="260" />
          <el-table-column label="详细位置" min-width="170"><template #default="scope"><details v-if="scope.row.issues?.length"><summary>{{ scope.row.issue_count ?? scope.row.issues.length }} 个问题</summary><p v-for="(issue, index) in scope.row.issues" :key="index">{{ [issue.sku, issue.field, issue.excel_row ? `Excel ${issue.excel_row} 行` : '', issue.message].filter(Boolean).join(' · ') }}</p></details></template></el-table-column>
        </el-table>
        <el-table id="workspace-result-files" :data="visibleArtifacts" class="data-table" empty-text="流水线完成后将在这里显示产物">
          <el-table-column prop="filename" label="文件" min-width="260" />
          <el-table-column label="商品" min-width="180"><template #default="scope">{{ productDisplayName(scope.row.product_id) }}</template></el-table-column>
          <el-table-column label="类型" min-width="180"><template #default="scope">{{ scope.row.kind === 'batch_full_draft' ? resultFileLabel : scope.row.kind.startsWith('xiaohongshu_package_') ? '小红书妙手导入 ZIP' : scope.row.kind === 'xiaohongshu_report' ? '小红书导出报告' : artifactKindLabel[scope.row.kind] ?? '流水线产物' }}</template></el-table-column>
          <el-table-column width="110" align="right"><template #default="scope"><div class="table-actions"><el-button v-if="!scope.row.filename.endsWith('.zip')" :icon="Eye" circle title="在线预览" @click="openArtifactPreview(asArtifact(scope.row))" /><el-button v-if="!scope.row.kind.startsWith('xiaohongshu_package_') || isCurrentXiaohongshuPackage(scope.row)" :icon="Download" circle title="下载" tag="a" :href="`/api/v1/artifacts/${scope.row.id}/download`" /><el-button v-else :icon="Download" circle disabled title="小红书数据已更新，请重新导出" /></div></template></el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>

    <el-dialog v-model="titleReviewDialog" title="原图名称核对" width="min(1000px, 94vw)" class="title-source-review" destroy-on-close :close-on-click-modal="false" :close-on-press-escape="!save.isPending.value" :show-close="!save.isPending.value">
      <template v-if="localDraft">
        <div class="title-review-intro" :class="{ 'is-pending': titleReviewPending }">
          <component :is="titleReviewPending ? AlertCircle : CheckCircle2" :size="20" aria-hidden="true" />
          <div><strong>{{ titleReviewPending ? '请帮忙确认名称有没有识别错字' : '商品名称已人工确认' }}</strong><p>{{ titleReviewPending ? '两次图片文字识别的结果不一致或不够清楚。请以原图为准，核对后再保存，避免错误名称用于后续处理。' : '这里保留了原图与识别结果，方便再次核对。需要修改时，编辑右侧名称后保存即可。' }}</p></div>
        </div>
        <div class="title-review-content">
          <div class="title-review-reference">
            <h3><span>1</span>查看原图</h3>
            <div v-if="titleSourceAssets.length" class="title-source-images">
              <a v-for="asset in titleSourceAssets" :key="asset.id" :href="`/api/v1/assets/${asset.id}/preview`" target="_blank" rel="noopener noreferrer" :title="`查看原图：${asset.filename}`"><img :src="`/api/v1/assets/${asset.id}/preview`" :alt="`名称核对原图：${asset.filename}`" /><span class="title-source-zoom"><Eye :size="15" aria-hidden="true" />点击查看大图</span></a>
            </div>
            <p v-else>当前没有可查看的原始参考图，请在“图片资产”中补充原图后核对。</p>
            <details v-if="titleExtraction?.title_block?.text" class="title-review-raw-text"><summary>查看完整识别文字</summary><p>{{ titleExtraction.title_block.text }}</p></details>
          </div>
          <div class="title-review-fields">
            <h3><span>2</span>核对并确认名称</h3>
            <div class="title-review-evidence">
              <p v-if="titleExtraction?.title_verification?.selected_text || titleExtraction?.title_block?.selected_text"><strong>模型识别原名：</strong>{{ titleExtraction?.title_verification?.selected_text || titleExtraction?.title_block?.selected_text }}</p>
              <p v-for="(reading, index) in titleExtraction?.title_verification?.readings ?? []" :key="index"><strong>本地文字核验：</strong>{{ reading.text || '未识别到文字' }}</p>
              <p v-if="!titleExtraction?.title_verification?.readings?.length" class="field-source">本地文字核验暂未得到可靠结果，请直接对照原图。</p>
            </div>
            <p class="title-review-instructions">{{ isAmazonForm || isCrossborder ? '原图中的中文名称与英文标题无需逐字一致，请确认英文表达对应同一个商品。' : '请以原图为准检查下方名称，有错字可直接修改。' }}文字正确时无需修改，直接确认即可。</p>
            <p v-if="isAmazonForm" class="title-review-publication-note">此处确认商品名称；导出的英文标题在表单「Listing」中单独编辑。</p>
            <el-form label-position="top" :disabled="editingLocked || save.isPending.value" @submit.prevent="confirmReviewedTitles">
              <el-form-item label="核对商品标题" required><el-input v-model="titleReviewInput.title" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" maxlength="150" show-word-limit /></el-form-item>
              <el-form-item v-if="isMiaoshouForm" label="核对主标题" required><el-input v-model="titleReviewInput.mainTitle" /></el-form-item>
            </el-form>
            <el-alert v-if="titleReviewError" :title="titleReviewError" type="error" show-icon :closable="false" />
          </div>
        </div>
      </template>
      <template #footer>
        <div class="title-review-footer">
          <span>确认时会一并保存当前批次的表单修改。</span>
          <div><el-button id="title-review-cancel" :disabled="save.isPending.value" @click="titleReviewDialog = false">返回表单</el-button><el-button id="title-review-confirm" type="primary" :loading="save.isPending.value" :disabled="editingLocked || !titleReviewInputValid" @click="confirmReviewedTitles">确认以上名称并保存</el-button></div>
        </div>
      </template>
    </el-dialog>

    <el-dialog v-model="bulkDialog" title="批量修改商品" width="640px" class="bulk-edit-dialog" :close-on-click-modal="false">
      <el-form label-position="top" :disabled="editingLocked">
        <el-form-item label="选择商品">
          <el-checkbox :model-value="bulkProductIds.length === products.length" :indeterminate="bulkProductIds.length > 0 && bulkProductIds.length < products.length" @update:model-value="bulkProductIds = $event ? products.map(product => product.id) : []">全选</el-checkbox>
          <el-select v-model="bulkProductIds" multiple filterable placeholder="选择要修改的商品" class="bulk-product-select"><el-option v-for="product in products" :key="product.id" :value="product.id" :label="String(draftCache[product.id]?.title.value || product.title.value || product.spu.value || '未命名商品')" /></el-select>
        </el-form-item>
        <el-form-item label="修改字段"><el-select v-model="bulkField" filterable><el-option v-for="field in bulkFields" :key="field.value" :value="field.value" :label="field.label" /></el-select></el-form-item>
        <el-form-item v-if="selectedBulkField?.clearable !== false" label="清空字段"><el-checkbox v-model="bulkClear">清空所选字段</el-checkbox></el-form-item>
        <el-form-item v-if="!bulkClear" label="批量修改值">
          <el-input-number v-if="selectedBulkField?.input === 'number'" v-model="bulkNumber" :min="selectedBulkField.min" :max="selectedBulkField.max" :precision="selectedBulkField.precision" controls-position="right" />
          <el-select v-else-if="selectedBulkField?.input === 'select'" v-model="bulkValue"><el-option v-for="option in selectedBulkField.options" :key="option.value" :label="option.label" :value="option.value" /></el-select>
          <el-input v-else v-model="bulkValue" :type="selectedBulkField?.input === 'textarea' ? 'textarea' : 'text'" :rows="4" :maxlength="selectedBulkField?.maxLength" clearable />
        </el-form-item>
      </el-form>
      <template #footer><el-button @click="bulkDialog = false">取消</el-button><el-button type="primary" :icon="Check" :disabled="!bulkProductIds.length || editingLocked" @click="applyBulkEdit">应用到所选商品</el-button></template>
    </el-dialog>

    <el-dialog v-model="processingDialog" title="商品处理" width="620px" :close-on-click-modal="!processProducts.isPending.value" :close-on-press-escape="!processProducts.isPending.value" :show-close="!processProducts.isPending.value" @close="clearProcessingSelection">
      <p class="processing-template-note">{{ isAmazonForm ? '识别商品图片，生成白底主图并回填 Amazon 英文 Listing、尺寸与 SKU 规格。类目 ID、品牌 ID、重量、售价和库存请核对后补充；无法确认的信息不自动编造。' : '从图片识别商品事实，生成白底主图并回填当前妙手模板；处理完成后请核对表单再运行。' }}</p>
      <el-form label-position="top">
        <el-alert title="每张图片创建一个商品" description="同一商品有多张参考图时，此处只上传一张主图。处理完成后，在下方商品表单的图片区自行添加补充参考图。" type="info" show-icon :closable="false" />
        <el-upload ref="processingUploadRef" drag multiple :auto-upload="false" accept=".jpg,.jpeg,.png,.webp" :disabled="processProducts.isPending.value" :on-change="onProcessingChange" :on-remove="onProcessingRemove">
          <el-icon class="el-icon--upload"><Upload /></el-icon>
          <div class="el-upload__text">上传商品参考图片</div>
        </el-upload>
      </el-form>
      <template #footer>
        <el-button :disabled="processProducts.isPending.value" @click="processingDialog = false">取消</el-button>
        <el-button type="primary" :icon="Check" :disabled="!processingFiles.length || editingLocked" :loading="processProducts.isPending.value" @click="processProducts.mutate()">开始处理</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="uploadDialog" title="导入商品" width="620px" @close="clearUploadSelection">
      <el-upload ref="uploadRef" drag multiple :auto-upload="false" accept=".zip,.rar,.docx,.txt,.json,.jpg,.jpeg,.png,.webp" :on-change="onFileChange" :on-remove="onFileRemove">
        <el-icon class="el-icon--upload"><Upload /></el-icon>
        <div class="el-upload__text">拖入图片、DOCX、TXT、JSON、单 ZIP/RAR 或多个压缩包</div>
        <template #tip><div class="el-upload__tip">同次散装图片/DOCX/TXT/JSON 合并为一个商品并识别主体；每个 ZIP/RAR 独立形成一个商品</div></template>
      </el-upload>
      <template #footer>
        <el-button @click="uploadDialog = false">取消</el-button>
        <el-button type="primary" :icon="Check" :disabled="!uploadFiles.length" :loading="upload.isPending.value" @click="upload.mutate()">开始解析</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="previewVisible" :title="`在线预览 · ${previewName}`" width="min(1100px, 94vw)" class="preview-dialog">
      <div v-loading="previewLoading" class="artifact-preview">
        <template v-if="artifactPreview?.type === 'table'">
          <el-alert v-if="artifactPreview.truncated" title="为保证页面流畅，仅显示前 52 行、30 列" type="info" :closable="false" />
          <div class="preview-table-wrap"><table class="preview-table"><tbody><tr v-for="(row, rowIndex) in artifactPreview.rows" :key="rowIndex"><td v-for="(cell, cellIndex) in row" :key="cellIndex">{{ cell }}</td></tr></tbody></table></div>
        </template>
        <pre v-else-if="artifactPreview?.type === 'json'">{{ JSON.stringify(artifactPreview.value, null, 2) }}</pre>
        <pre v-else-if="artifactPreview?.type === 'text'">{{ artifactPreview.value }}</pre>
      </div>
    </el-dialog>
    <el-dialog v-model="generatedPreviewVisible" :title="generatedPreviewImage?.label || '生成图片预览'" width="min(960px, 94vw)" class="generated-preview-dialog">
      <div v-if="generatedPreviewImage" class="generated-image-preview">
        <img :key="generatedPreviewImage.preview_url" :src="generatedPreviewImage.preview_url" :alt="generatedPreviewImage.label || generatedPreviewImage.slot" @error="markGeneratedImageFailed(generatedPreviewImage.preview_url)" />
        <div class="generated-preview-controls">
          <el-button :icon="ChevronLeft" circle title="上一张" :disabled="generatedPreviewImages.length < 2" @click="moveGeneratedPreview(-1)" />
          <span>{{ generatedPreviewIndex + 1 }} / {{ generatedPreviewImages.length }} · {{ generatedPreviewImage.usage }}</span>
          <el-button :icon="ChevronRight" circle title="下一张" :disabled="generatedPreviewImages.length < 2" @click="moveGeneratedPreview(1)" />
        </div>
      </div>
    </el-dialog>
  </section>
</template>
