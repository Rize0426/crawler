// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api, type BatchDetail, type GeneratedImageProduct, type ImportRecord, type ProductDraft, type ProductPricing, type ValidationIssue } from '../api/client'
import { useWorkspaceStore } from '../stores/workspace'
import BatchWorkspaceView from './BatchWorkspaceView.vue'

const confirm = vi.hoisted(() => vi.fn<(...args: unknown[]) => Promise<void>>())
vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('element-plus')>()
  return {
    ...actual,
    ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
    ElMessageBox: { confirm },
  }
})
vi.mock('../api/client', () => ({ api: {
  getBatch: vi.fn(), listPlatformTemplates: vi.fn(), listImports: vi.fn(), saveProduct: vi.fn(), previewProductPricing: vi.fn(),
  uploadProductAssets: vi.fn(), deleteProductAsset: vi.fn(), retranslateProduct: vi.fn(), processProducts: vi.fn(),
  listArtifacts: vi.fn(), listBlockers: vi.fn(), listGeneratedImages: vi.fn(),
  retryGeneratedImage: vi.fn(), refreshBatchExport: vi.fn(),
  getXiaohongshuExport: vi.fn(), saveXiaohongshuSettings: vi.fn(),
  approveGeneratedSubjectReview: vi.fn(),
  validateBatch: vi.fn(), confirmProduct: vi.fn(), runBatch: vi.fn(),
} }))

const copy = <T,>(value: T): T => JSON.parse(JSON.stringify(value))
const field = <T = string,>(value: T | null = null) => ({
  value, source: 'manual' as const, source_file: null, confidence: 1, confirmed: true, warnings: [],
})
const image = (id: string, role = 'main') => ({
  id, role, filename: `${id}.png`, path: `/storage/${id}.png`, mime_type: 'image/png',
  width: 18, height: 24, sha256: 'a'.repeat(64), sku_id: null,
  sku_labels: [], position: 0, processing_requirements: [], valid: true, warnings: [],
  public_url: null, public_verified: false, white_background: false, origin: 'upload', slot: null,
})
function product(): ProductDraft {
  return {
    id: 'product-1', batch_id: 'batch-1', version: 1, status: 'draft',
    title: field('Original title'), spu: field('SPU-1'), core_keyword: field(),
    main_image_title: field('河狸盖个章'), main_image_subtitle: field('创意按压摆件'),
    material: field('PLA'), component_colors_source: 'default',
    category_id: field(), brand_id: field(), weight: field<number>(), product_length: field<number>(),
    product_width: field<number>(), product_height: field<number>(), component_colors: [], size_template_id: field(), dangerous_goods_code: field<number>(),
    listing: { english_title: field(), bullet_points: Array.from({ length: 5 }, () => field()),
      description: field(), search_terms: field(), raw_text: '', source_lines: {} },
    skus: [{ id: 'sku-1', sku: field('SKU-1'), sku_spec_name: field(), spec_1: field(), spec_2: field(), spec_3: field(),
      price: field<number>(), stock: field<number>(), image: field(), spec_image: field(), upload_sku_image: false }],
    assets: [image('original')], conflicts: [], last_error: null, form_data: {},
    created_at: '', updated_at: '', measurement_schema_version: 'mm-v1', generation_snapshot: {},
  }
}

const passthrough = { template: '<div><slot /></div>' }
let server: BatchDetail
let wrapper: VueWrapper
let queryClient: QueryClient
class TestEventSource {
  static instances: TestEventSource[] = []
  onerror: (() => Promise<void>) | null = null
  onopen: (() => void) | null = null
  close = vi.fn()
  addEventListener = vi.fn()
  constructor(public url: string) { TestEventSource.instances.push(this) }
}

async function mountPage() {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/batches/:batchId', component: BatchWorkspaceView },
  ] })
  await router.push('/batches/batch-1')
  wrapper = shallowMount(BatchWorkspaceView, { global: {
    plugins: [createPinia(), router, [VueQueryPlugin, { queryClient }]],
    directives: { loading: {} },
    stubs: {
      PageHeader: false, StatusBadge: false, UnsavedChangesDialog: false,
      ElTabs: { name: 'ElTabs', props: ['beforeLeave'], template: '<div><slot /></div>' }, ElTabPane: passthrough, ElForm: passthrough, ElTooltip: passthrough,
      ElCollapse: passthrough,
      ElCollapseItem: { props: ['name'], template: '<section class="generated-product-results"><header><slot name="title" /></header><slot /></section>' },
      ElSegmented: true, ElAlert: true, ElTag: passthrough, ElInputNumber: true, ElCheckbox: true,
      ElEmpty: true, ElTable: true, ElTableColumn: true, ElIcon: true, ElUpload: true,
      ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue" class="test-dialog"><slot /><slot name="footer" /></div>' },
      ElFormItem: { props: ['label'], template: '<label :data-label="label"><slot /></label>' },
      ElButton: { props: ['disabled', 'loading'], template: '<button :disabled="disabled || loading"><slot /></button>' },
      ElInput: { props: ['modelValue'], emits: ['update:modelValue'],
        template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />' },
      ElSelect: { name: 'ElSelect', props: ['modelValue', 'disabled'], emits: ['change', 'update:modelValue'],
        template: '<select :value="modelValue" :disabled="disabled" @change="$emit(\'change\', $event.target.value)"><slot /></select>' },
      ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' },
    },
  } })
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  TestEventSource.instances = []
  vi.stubGlobal('EventSource', TestEventSource)
  server = { id: 'batch-1', name: 'Batch', status: 'draft', sku_count: 1, template_key: 'amazon-us-v1',
    image_text_language: 'en', products: [product()] } as BatchDetail
  vi.mocked(api.getBatch).mockImplementation(async () => copy(server))
  vi.mocked(api.listPlatformTemplates).mockResolvedValue([{
    key: 'amazon-us-v1', label: 'Amazon 美国站表单', platform: 'amazon', marketplace: 'us',
    language: 'en-US', rules_summary: '英文 Listing 与 Amazon 美国站字段限制',
    form_profile: 'amazon-us-v1', title_label: '英文标题', title_min_length: 30,
    title_max_length: 150, title_language: 'en', spec_format: 'key:value', spec_required: true, max_spec_dimensions: 3,
    image_profile: 'amazon-detail-four-v1', export_profile: 'amazon-us',
  }])
  vi.mocked(api.listImports).mockResolvedValue([])
  vi.mocked(api.listArtifacts).mockResolvedValue([])
  vi.mocked(api.listBlockers).mockResolvedValue([])
  vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [] })
  vi.mocked(api.getXiaohongshuExport).mockResolvedValue({
    status: 'pending', ready_count: 0, packages: [], issues: [], settings: {
      brand: '奇思', category: '家居饰品 > 摆件类 > 桌面摆件', freight_template: '偏远不包邮不可寄',
      logistics_plan: '自制物流模板（萝岗万达）', size: 'XL', return_policy: '支持', weight_grams: 1000,
    },
  })
  vi.mocked(api.saveXiaohongshuSettings).mockImplementation(async (_id, settings) => copy(settings))
  vi.mocked(api.retryGeneratedImage).mockResolvedValue({ message: 'Queued' })
  vi.mocked(api.approveGeneratedSubjectReview).mockResolvedValue({ message: 'Approved' })
  confirm.mockResolvedValue(undefined)
  vi.mocked(api.uploadProductAssets).mockImplementation(async (_id, _version, _files, role) => {
    server.products[0].assets.push(image('new', role))
    server.products[0].version++
    return copy(server.products[0])
  })
  vi.mocked(api.deleteProductAsset).mockImplementation(async (_id, assetId) => {
    server.products[0].assets = server.products[0].assets.filter((asset) => asset.id !== assetId)
    server.products[0].version++
    return copy(server.products[0])
  })
  vi.mocked(api.saveProduct).mockImplementation(async (draft) => {
    const index = server.products.findIndex((item) => item.id === draft.id)
    server.products[index] = copy(draft)
    server.products[index].version++
    return copy(server.products[index])
  })
})

afterEach(() => {
  wrapper?.unmount()
  queryClient?.clear()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const importRecord = (id: string, status = 'completed', summary: ImportRecord['summary'] = {}): ImportRecord => ({
  id, status, summary, kind: 'product_processing', filename: `${id}.png`, created_at: '', updated_at: '',
})

const validationIssue = (overrides: Partial<ValidationIssue> = {}): ValidationIssue => ({
  code: 'REQUIRED_FIELD', level: 'error', message: '第 1 个变体的库存不能为空',
  product_id: 'product-1', field: 'skus.0.stock', ...overrides,
})
function mockValidation(issues: ValidationIssue[]) {
  vi.mocked(api.validateBatch).mockResolvedValue({
    valid: !issues.some(issue => issue.level === 'error'), product_count: server.products.length,
    sku_count: server.products.length, import_ready_count: 0, issues,
  })
}

const validationTemplates = ['amazon-us-v1', 'douyin-miaoshou-v1', 'miaoshou-crossborder-v1']
const pricingResult: ProductPricing = {
  currency: 'CNY', mode: 'domestic', target_margin: '84.00', exchange_rate: '6.6644',
  volume_cm3: '360.75', production_cost: '2.0613255', production_cost_display: '2.06',
  raw_price: '12.883284375', rounded_price: '12.88', final_price: '12.99', actual_margin: '84.13',
}

describe('template form repairs', () => {
  it.each(['Updated copy', ''])('saves manual Listing edits including intentional clearing (%s)', async (value) => {
    const listing = server.products[0].listing
    for (const target of [...listing.bullet_points, listing.description, listing.search_terms]) {
      Object.assign(target, { value: 'Old generated copy', source: 'llm', confirmed: false })
    }
    await mountPage()
    for (const path of [
      ...[0, 1, 2, 3, 4].map((index) => `listing.bullet_points.${index}`),
      'listing.description', 'listing.search_terms',
    ]) {
      await wrapper.find(`[data-validation-field="${path}"] input`).setValue(value)
    }
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    const saved = server.products[0].listing
    for (const target of [...saved.bullet_points, saved.description, saved.search_terms]) {
      expect(target).toMatchObject({ value, source: 'manual', confirmed: true })
    }
  })

  it('distinguishes the source name from the actual Amazon publication title', async () => {
    server.products[0].listing.english_title.value = 'Current English Publication Title'
    await mountPage()
    expect(wrapper.find('[data-validation-field="title"]').attributes('data-label')).toBe('商品原始名称')
    expect(wrapper.find('[data-validation-field="title"]').text()).toContain('导出使用 Listing 发布英文标题')
    await wrapper.find('[data-validation-field="title"] input').setValue('核对后的原始名称')
    await wrapper.find('[data-validation-field="listing.english_title"] input').setValue('Updated English Publication Title')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].title.value).toBe('核对后的原始名称')
    expect(server.products[0].listing.english_title).toMatchObject({
      value: 'Updated English Publication Title', source: 'manual', confirmed: true,
    })
  })

  it.each(validationTemplates)('limits new spec fields and bulk options to the template for %s', async (key) => {
    server.template_key = key
    await mountPage()
    const crossborder = key === 'miaoshou-crossborder-v1'
    expect(wrapper.find('[data-validation-field="skus.0.spec_3"]').exists()).toBe(!crossborder)
    await wrapper.find('#workspace-bulk-edit').trigger('click')
    const fieldSelect = wrapper.find('[data-label="修改字段"]')
    expect(fieldSelect.find('option[value="spec_3"]').exists()).toBe(!crossborder)
    expect(wrapper.find('.sku-row-actions').findComponent({ name: 'ElCheckbox' }).exists()).toBe(true)
  })

  it('keeps a historical crossborder third spec visible for explicit cleanup', async () => {
    server.template_key = 'miaoshou-crossborder-v1'
    server.products[0].skus[0].spec_3.value = 'Large'
    await mountPage()
    const third = wrapper.find('[data-validation-field="skus.0.spec_3"]')
    expect(third.text()).toContain('仅支持两列规格')
    expect(third.find<HTMLInputElement>('input').element.value).toBe('Large')
    await third.find('input').setValue('')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].skus[0].spec_3).toMatchObject({ value: '', source: 'manual', confirmed: true })
    expect(wrapper.find('[data-validation-field="skus.0.spec_3"]').exists()).toBe(false)
  })
})

describe('bulk editing and editable formula pricing', () => {
  it.each(validationTemplates)('preserves manual prices against late formula results and can resume formula pricing for %s', async (templateKey) => {
    server.template_key = templateKey
    const draft = server.products[0]
    draft.form_data = { price_mode: 'formula', pricing: { final_price: '12.99' }, pricing_settings: { currency: 'CNY' } }
    draft.product_length.value = 74
    draft.product_width.value = 65
    draft.product_height.value = 75
    draft.skus.push({ ...copy(draft.skus[0]), id: 'sku-2' })
    vi.mocked(api.previewProductPricing).mockResolvedValue(pricingResult)
    await mountPage()
    const price = (index = 0) => wrapper.find(`[data-validation-field="skus.${index}.price"]`).findComponent({ name: 'ElInputNumber' })
    const priceModeSelect = (index = 0) => wrapper.find(`[data-validation-field="skus.${index}.price"]`).findComponent({ name: 'ElSelect' })
    expect(wrapper.find('[aria-label="价格设置"] [aria-label="商品定价"]').exists()).toBe(true)
    expect(wrapper.findAll('[aria-label="价格设置"] .sku-price-controls')).toHaveLength(2)
    expect(priceModeSelect().props('modelValue')).toBe('formula')
    expect(priceModeSelect(1).props('modelValue')).toBe('formula')
    expect(price().attributes('modelvalue')).toBe('12.99')
    expect(price().attributes('disabled')).toBeUndefined()
    let resolve!: (result: ProductPricing) => void
    vi.mocked(api.previewProductPricing).mockImplementationOnce(() => new Promise((done) => { resolve = done }))
    wrapper.find('[data-validation-field="product_height"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', 80)
    await flushPromises()
    price().vm.$emit('update:modelValue', 45.5)
    await flushPromises()
    expect(wrapper.find('[aria-label="价格设置"]').findComponent({ name: 'ElSelect' }).props('modelValue')).toBe('custom')
    expect(priceModeSelect(1).props('modelValue')).toBe('custom')
    expect(wrapper.find('[aria-label="商品定价"]').exists()).toBe(false)
    resolve({ ...pricingResult, final_price: '99.99' })
    await flushPromises()
    wrapper.find('[data-validation-field="product_width"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', 70)
    await flushPromises()
    expect(price().attributes('modelvalue')).toBe('45.5')
    expect(price(1).attributes('modelvalue')).toBe('12.99')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.price_mode).toBe('custom')
    expect(server.products[0].form_data).not.toHaveProperty('pricing')
    expect(server.products[0].skus.map((sku) => sku.price.value)).toEqual([45.5, 12.99])
    expect(server.products[0].skus[0].price).toMatchObject({ source: 'manual', confirmed: true })
    priceModeSelect(1).vm.$emit('update:modelValue', 'formula')
    await flushPromises()
    expect(wrapper.find('[aria-label="商品定价"]').exists()).toBe(true)
    expect(priceModeSelect().props('modelValue')).toBe('formula')
    expect(price().attributes('modelvalue')).toBe('12.99')
    expect(price(1).attributes('modelvalue')).toBe('12.99')
    expect(api.previewProductPricing).toHaveBeenLastCalledWith([74, 70, 80], expect.objectContaining({
      mode: templateKey === 'douyin-miaoshou-v1' ? 'domestic' : 'overseas',
    }))
  })

  it.each(validationTemplates)('bulk updates prices for all selected SKUs while retaining other product edits for %s', async (templateKey) => {
    server.template_key = templateKey
    server.products[0].form_data.price_mode = 'formula'
    const second = copy(server.products[0])
    second.id = 'product-2'
    second.skus.push({ ...copy(second.skus[0]), id: 'sku-2' })
    const third = copy(second)
    third.id = 'product-3'
    server.products.push(second, third)
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('Keep current unsaved title')
    await wrapper.find('#workspace-bulk-edit').trigger('click')
    wrapper.find('[data-label="选择商品"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', ['product-2'])
    wrapper.find('[data-label="修改字段"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'price')
    await flushPromises()
    wrapper.find('[data-label="批量修改值"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', 35.5)
    await flushPromises()
    await wrapper.findAll('button').find((button) => button.text() === '应用到所选商品')!.trigger('click')
    await wrapper.findAll('.product-item')[1].trigger('click')
    expect(wrapper.find('[aria-label="价格设置"]').findComponent({ name: 'ElSelect' }).props('modelValue')).toBe('custom')
    expect(wrapper.findAll('[data-validation-field$=".price"] el-input-number-stub').map((input) => input.attributes('modelvalue'))).toEqual(['35.5', '35.5'])
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].title.value).toBe('Keep current unsaved title')
    expect(server.products[0].form_data.price_mode).toBe('formula')
    expect(server.products[1].form_data.price_mode).toBe('custom')
    expect(server.products[1].skus.map((sku) => sku.price.value)).toEqual([35.5, 35.5])
    expect(server.products[2]).toEqual(third)
  })

  it('validates bulk values before applying any changes and resets the input on field changes', async () => {
    await mountPage()
    await wrapper.find('#workspace-bulk-edit').trigger('click')
    wrapper.find('[data-label="选择商品"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', ['product-1'])
    const fieldSelect = wrapper.find('[data-label="修改字段"]').findComponent({ name: 'ElSelect' })
    fieldSelect.vm.$emit('update:modelValue', 'stock')
    await flushPromises()
    const input = () => wrapper.find('[data-label="批量修改值"]').findComponent({ name: 'ElInputNumber' })
    expect(input().attributes('modelvalue')).toBe('100')
    input().vm.$emit('update:modelValue', -1)
    await flushPromises()
    await wrapper.findAll('button').find((button) => button.text() === '应用到所选商品')!.trigger('click')
    expect(wrapper.find('.test-dialog').exists()).toBe(true)
    expect(wrapper.find('.workspace-actions').text()).not.toContain('未保存')
    fieldSelect.vm.$emit('update:modelValue', 'pricing_settings.discount')
    await flushPromises()
    expect(input().attributes('modelvalue')).toBe('10')
    expect(wrapper.find('[data-label="清空字段"]').exists()).toBe(false)
    fieldSelect.vm.$emit('update:modelValue', 'price_mode')
    await flushPromises()
    expect(wrapper.find('[data-label="批量修改值"]').findComponent({ name: 'ElSelect' }).text()).toContain('公式定价')
    expect(wrapper.find('[data-label="清空字段"]').exists()).toBe(false)
  })
})

describe('run validation and conflict recovery', () => {
  it.each(validationTemplates)('opens a blocking checklist outside the import scroller and counts only errors for %s', async (templateKey) => {
    server.template_key = templateKey
    vi.mocked(api.listImports).mockResolvedValue([importRecord('finished')])
    mockValidation([
      validationIssue(),
      validationIssue({ level: 'warning', code: 'PREPARATION_PUBLICATION_PENDING', field: 'title', message: '发布文案待更新' }),
    ])
    await mountPage()
    wrapper.find<HTMLElement>('.editor').element.scrollTop = 900
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(wrapper.find('.run-validation-summary').text()).toContain('还有 1 个运行阻塞项')
    expect(wrapper.find('.run-validation-summary').text()).toContain('1 项运行提醒')
    expect(wrapper.find('.review-overview .run-validation-summary').exists()).toBe(false)
    expect(wrapper.findAll('.run-validation-issue')).toHaveLength(2)
    expect(wrapper.find('.run-validation-issue').text()).toContain('库存不能为空')
    expect(wrapper.find('.run-validation-issue.is-warning').text()).toContain('此项不阻止启动')
    expect(api.runBatch).not.toHaveBeenCalled()
  })

  it.each(validationTemplates)('selects the affected product and highlights the exact field without losing other edits for %s', async (templateKey) => {
    server.template_key = templateKey
    const second = product()
    second.id = 'product-2'
    second.spu.value = 'SPU-2'
    server.products.push(second)
    mockValidation([validationIssue({ product_id: 'product-2', field: 'skus.0.sku', message: 'SKU 编码不能为空' })])
    await mountPage()
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    await wrapper.find('[data-validation-field="title"] input').setValue('Preserve first edit')
    const scroll = vi.fn()
    const target = wrapper.find<HTMLElement>('[data-validation-field="skus.0.sku"]')
    target.element.scrollIntoView = scroll
    await wrapper.find('.run-validation-issue button').trigger('click')
    await flushPromises()
    expect(useWorkspaceStore().selectedProductId).toBe('product-2')
    expect(wrapper.find('[data-validation-field="skus.0.sku"]').classes()).toContain('validation-target')
    expect(scroll).toHaveBeenCalledWith({ block: 'center', behavior: 'instant' })
    expect(wrapper.findAll('.run-validation-issue')).toHaveLength(0)
    await wrapper.findAll('.product-item')[0].trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Preserve first edit')
  })

  it.each(validationTemplates)('runs with publication warnings and does not write a clean stale draft for %s', async (templateKey) => {
    server.template_key = templateKey
    mockValidation([validationIssue({ level: 'warning', code: 'PREPARATION_PUBLICATION_PENDING', field: 'title' })])
    await mountPage()
    server.products[0].version = 5
    server.products[0].title.value = 'Latest remote title'
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(api.saveProduct).not.toHaveBeenCalled()
    expect(api.runBatch).toHaveBeenCalledWith('batch-1')
    expect(server.products[0].title.value).toBe('Latest remote title')
    expect(wrapper.find('.run-validation-summary').text()).toContain('没有运行阻塞项')
  })

  it.each(validationTemplates)('syncs a remotely started batch without attempting to save or start it twice for %s', async (templateKey) => {
    server.template_key = templateKey
    await mountPage()
    server.status = 'running'
    server.products[0].status = 'collecting'
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(api.saveProduct).not.toHaveBeenCalled()
    expect(api.validateBatch).not.toHaveBeenCalled()
    expect(api.runBatch).not.toHaveBeenCalled()
    expect(useWorkspaceStore().activeTab).toBe('progress')
  })

  it.each(validationTemplates)('confirms only the name fields used by %s', async (templateKey) => {
    server.template_key = templateKey
    const amazon = templateKey === 'amazon-us-v1'
    const draft = server.products[0]
    draft.title = { ...field('Current title'), source: 'vision' as ProductDraft['title']['source'], confirmed: false }
    draft.main_image_title = { ...field(amazon ? null : 'Current main title'), source: 'vision' as ProductDraft['main_image_title']['source'], confirmed: false }
    const originalMainTitle = copy(draft.main_image_title)
    draft.form_data._processing_extraction = {
      title_verification: {
        status: 'uncertain', source_sha256: draft.assets[0].sha256, selected_text: '小猪揉面上班',
        readings: [{ text: '小猪抒面上班', confidence: .7292 }],
      },
      title_block: { text: 'Original printed title' },
    }
    mockValidation([validationIssue({ code: 'TITLE_SOURCE_REVIEW_REQUIRED', field: amazon ? 'title' : 'main_image_title' })])
    await mountPage()
    expect(wrapper.find('.title-source-review').exists()).toBe(false)
    expect(wrapper.find('.editor [data-validation-field="title"] input').exists()).toBe(true)
    expect(wrapper.find('.editor .title-source-images').exists()).toBe(false)
    expect(wrapper.find('.title-review-trigger').text()).toContain('待人工确认')
    expect(wrapper.find('.title-review-trigger').text()).toContain('避免用错字')
    expect(wrapper.find('#workspace-title-review').text()).toBe('对照原图确认')
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    if (amazon) expect(wrapper.find('.run-validation-issue').text()).not.toContain('主标题')
    await wrapper.find('.run-validation-issue button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.title-source-review').exists()).toBe(true)
    expect(wrapper.find('.title-review-evidence').text()).toContain('模型识别原名：小猪揉面上班')
    expect(wrapper.find('.title-review-evidence').text()).toContain('本地文字核验：小猪抒面上班')
    expect(wrapper.find('.title-review-evidence').text()).not.toContain('Current title')
    expect(wrapper.find('[data-label="核对商品标题"] input').exists()).toBe(true)
    expect(wrapper.find('[data-label="核对主标题"] input').exists()).toBe(!amazon)
    if (amazon) expect(wrapper.find('.title-source-review').text()).not.toContain('主标题')
    expect(wrapper.find('.title-source-images a').attributes('href')).toContain('/assets/original/preview')
    expect(wrapper.find('#title-review-confirm').attributes('disabled')).toBeUndefined()
    mockValidation([])
    await wrapper.find('#title-review-confirm').trigger('click')
    await flushPromises()
    expect(server.products[0].title).toMatchObject({ value: 'Current title', source: 'manual', confirmed: true })
    if (amazon) expect(server.products[0].main_image_title).toEqual(originalMainTitle)
    else expect(server.products[0].main_image_title).toMatchObject({ value: 'Current main title', source: 'manual', confirmed: true })
    expect(wrapper.find('.title-source-review').exists()).toBe(false)
    expect(wrapper.find('.title-review-trigger').text()).toContain('已确认')
    expect(wrapper.find('#workspace-title-review').text()).toBe('查看核对详情')
    expect(wrapper.find('.run-validation-summary').exists()).toBe(false)
    expect(api.runBatch).not.toHaveBeenCalled()
  })

  it('shows an Amazon title as confirmed when the unused main image title is empty', async () => {
    server.products[0].main_image_title = { ...field(null), source: 'vision', confirmed: false }
    server.products[0].form_data._processing_extraction = { title_verification: { status: 'uncertain' } }
    mockValidation([])
    await mountPage()
    expect(wrapper.find('.title-review-trigger').text()).toContain('已确认')
    expect(wrapper.find('[data-label="核对主标题"] input').exists()).toBe(false)
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(api.runBatch).toHaveBeenCalledWith('batch-1')
    expect(api.saveProduct).not.toHaveBeenCalled()
  })

  it.each(validationTemplates)('discards cancelled name review edits while preserving the form for %s', async (templateKey) => {
    server.template_key = templateKey
    server.products[0].form_data._processing_extraction = { title_verification: { status: 'uncertain' } }
    await mountPage()
    await wrapper.find('.editor [data-validation-field="title"] input').setValue('Unsaved form title')
    await wrapper.find('#workspace-title-review').trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-label="核对商品标题"] input').element.value).toBe('Unsaved form title')
    await wrapper.find('[data-label="核对商品标题"] input').setValue('Cancelled title')
    if (templateKey !== 'amazon-us-v1') {
      await wrapper.find('[data-label="核对主标题"] input').setValue('Cancelled main title')
    }
    await wrapper.find('#title-review-cancel').trigger('click')
    expect(wrapper.find('.title-source-review').exists()).toBe(false)
    expect(wrapper.find<HTMLInputElement>('.editor [data-validation-field="title"] input').element.value).toBe('Unsaved form title')
    expect(api.saveProduct).not.toHaveBeenCalled()
    await wrapper.find('#workspace-title-review').trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-label="核对商品标题"] input').element.value).toBe('Unsaved form title')
    if (templateKey !== 'amazon-us-v1') {
      expect(wrapper.find<HTMLInputElement>('[data-label="核对主标题"] input').element.value).toBe('河狸盖个章')
    }
  })

  it.each(validationTemplates)('validates and saves names from the review dialog for %s', async (templateKey) => {
    server.template_key = templateKey
    const amazon = templateKey === 'amazon-us-v1'
    const draft = server.products[0]
    draft.title = { ...field('Current title'), source: 'vision', confirmed: false }
    draft.main_image_title = { ...field(amazon ? null : 'Current main title'), source: 'vision', confirmed: false }
    const originalMainTitle = copy(draft.main_image_title)
    draft.form_data._processing_extraction = { title_verification: { status: 'uncertain' } }
    await mountPage()
    await wrapper.find('#workspace-title-review').trigger('click')
    await wrapper.find('[data-label="核对商品标题"] input').setValue('   ')
    expect(wrapper.find('#title-review-confirm').attributes('disabled')).toBeDefined()
    await wrapper.find('#title-review-confirm').trigger('click')
    expect(api.saveProduct).not.toHaveBeenCalled()
    await wrapper.find('[data-label="核对商品标题"] input').setValue('Reviewed title')
    if (!amazon) {
      await wrapper.find('[data-label="核对主标题"] input').setValue('')
      expect(wrapper.find('#title-review-confirm').attributes('disabled')).toBeDefined()
      await wrapper.find('[data-label="核对主标题"] input').setValue('Reviewed main title')
    }
    expect(wrapper.find('.title-review-trigger').text()).toContain('待人工确认')
    await wrapper.find('#title-review-confirm').trigger('click')
    await flushPromises()
    expect(server.products[0].title).toMatchObject({ value: 'Reviewed title', source: 'manual', confirmed: true })
    if (amazon) expect(server.products[0].main_image_title).toEqual(originalMainTitle)
    else expect(server.products[0].main_image_title).toMatchObject({ value: 'Reviewed main title', source: 'manual', confirmed: true })
    expect(wrapper.find('.title-source-review').exists()).toBe(false)
    expect(wrapper.find('.title-review-trigger').text()).toContain('已确认')
    expect(wrapper.find<HTMLInputElement>('.editor [data-validation-field="title"] input').element.value).toBe('Reviewed title')
  })

  it('retains dialog input and pending review after a failed save so the user can retry', async () => {
    server.products[0].title = { ...field('Current title'), source: 'vision', confirmed: false }
    server.products[0].form_data._processing_extraction = { title_verification: { status: 'uncertain' } }
    vi.mocked(api.saveProduct).mockRejectedValueOnce(new Error('保存失败，请稍后重试'))
    await mountPage()
    await wrapper.find('#workspace-title-review').trigger('click')
    await wrapper.find('[data-label="核对商品标题"] input').setValue('Reviewed title')
    await wrapper.find('#title-review-confirm').trigger('click')
    await flushPromises()
    expect(wrapper.find('.title-source-review').exists()).toBe(true)
    expect(wrapper.find('.title-source-review el-alert-stub').attributes('title')).toBe('保存失败，请稍后重试')
    expect(wrapper.find<HTMLInputElement>('[data-label="核对商品标题"] input').element.value).toBe('Reviewed title')
    expect(wrapper.find<HTMLInputElement>('.editor [data-validation-field="title"] input').element.value).toBe('Current title')
    expect(wrapper.find('.title-review-trigger').text()).toContain('待人工确认')
    await wrapper.find('#title-review-confirm').trigger('click')
    await flushPromises()
    expect(server.products[0].title).toMatchObject({ value: 'Reviewed title', source: 'manual', confirmed: true })
    expect(wrapper.find('.title-source-review').exists()).toBe(false)
  })

  it('closes the name review when the selected product changes', async () => {
    const second = copy(server.products[0])
    second.id = 'product-2'
    second.title.value = 'Second product title'
    server.products.push(second)
    server.products.forEach((draft) => {
      draft.form_data._processing_extraction = { title_verification: { status: 'uncertain' } }
    })
    await mountPage()
    await wrapper.find('#workspace-title-review').trigger('click')
    await wrapper.find('[data-label="核对商品标题"] input').setValue('Cancelled first product title')
    useWorkspaceStore().selectedProductId = 'product-2'
    await flushPromises()
    expect(wrapper.find('.title-source-review').exists()).toBe(false)
    await wrapper.find('#workspace-title-review').trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-label="核对商品标题"] input').element.value).toBe('Second product title')
    expect(api.saveProduct).not.toHaveBeenCalled()
  })

  it.each(validationTemplates)('preserves local changes on a version conflict and confirms before loading the latest server draft for %s', async (templateKey) => {
    server.template_key = templateKey
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('Local title')
    server.products[0].title.value = 'Remote title'
    server.products[0].version = 5
    vi.mocked(api.saveProduct).mockRejectedValueOnce(Object.assign(new Error('此商品已在另一台电脑更新'), {
      status: 409, body: { detail: { code: 'VERSION_CONFLICT', server_version: 5, server_draft: copy(server.products[0]) } },
    }))
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Local title')
    expect(wrapper.find('.workspace-conflict').exists()).toBe(true)
    expect(wrapper.find('.editor .workspace-conflict').exists()).toBe(false)
    expect(api.runBatch).not.toHaveBeenCalled()
    confirm.mockRejectedValueOnce('cancel')
    await wrapper.find('.workspace-conflict button').trigger('click')
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Local title')
    await wrapper.find('.workspace-conflict button').trigger('click')
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Remote title')
    expect(wrapper.find('.workspace-conflict').exists()).toBe(false)
  })
})

describe('workspace navigation and import monitor', () => {
  it.each(['amazon-us-v1', 'douyin-miaoshou-v1', 'miaoshou-crossborder-v1'])('starts the tutorial for the active tab and template %s without switching back to review', async (templateKey) => {
    server.template_key = templateKey
    await mountPage()
    const store = useWorkspaceStore()
    for (const tab of ['review', 'progress', 'results'] as const) {
      store.activeTab = tab
      await flushPromises()
      const help = wrapper.findComponent({ name: 'WorkspaceHelp' })
      expect(help.props('context')).toBe(`workspace-${tab}`)
      expect(help.props('templateKey')).toBe(templateKey)
      help.vm.$emit('start')
      await flushPromises()
      expect(store.activeTab).toBe(tab)
    }
  })

  it('retains edits across products and saves all changed products together', async () => {
    const second = product()
    second.id = 'product-2'
    second.title.value = 'Second title'
    server.products.push(second)
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('Edited first title')
    await wrapper.findAll('.product-item')[1].trigger('click')
    await wrapper.find('[data-label="品牌 ID"] input').setValue('22')
    await wrapper.findAll('.product-item')[0].trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Edited first title')
    expect(wrapper.find('.workspace-actions').text()).toContain('2 个商品未保存')
    expect(api.saveProduct).not.toHaveBeenCalled()
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(api.saveProduct).toHaveBeenCalledTimes(2)
    expect(server.products[0].title.value).toBe('Edited first title')
    expect(server.products[1].brand_id.value).toBe('22')
    expect(wrapper.find('.workspace-actions').text()).not.toContain('未保存')
  })

  it('preserves unsaved edits when polling receives a newer server version', async () => {
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('Local edited title')
    server.products[0].title.value = 'Remote edited title'
    server.products[0].version++
    await queryClient.invalidateQueries({ queryKey: ['batch', 'batch-1'] })
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Local edited title')
    expect(wrapper.findComponent({ name: 'ElAlert' }).attributes('title')).toContain('服务器版本已更新')
    await wrapper.findAll('button').find(button => button.text() === '载入服务器版本')!.trigger('click')
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Remote edited title')
    expect(wrapper.find('.workspace-actions').text()).not.toContain('未保存')
  })

  it('keeps failed and unattempted drafts while remembering successful saves', async () => {
    const second = product()
    second.id = 'product-2'
    server.products.push(second)
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('First edit')
    await wrapper.findAll('.product-item')[1].trigger('click')
    await wrapper.find('[data-validation-field="title"] input').setValue('Second edit')
    vi.mocked(api.saveProduct).mockImplementationOnce(async (draft) => {
      server.products[0] = { ...copy(draft), version: 2 }
      return copy(server.products[0])
    }).mockRejectedValueOnce(new Error('Network unavailable'))
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Second edit')
    expect(wrapper.find('.workspace-actions').text()).toContain('1 个商品未保存')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[1].title.value).toBe('Second edit')
    expect(api.saveProduct).toHaveBeenCalledTimes(3)
  })

  it('warns before leaving review and keeps changes if saving fails or the user stays', async () => {
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('Pending edit')
    const leave = wrapper.findComponent({ name: 'ElTabs' }).props('beforeLeave') as (next: string) => Promise<boolean>
    const cancelled = leave('results')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '留在当前页面')!.trigger('click')
    expect(await cancelled).toBe(false)
    expect(api.saveProduct).not.toHaveBeenCalled()
    vi.mocked(api.saveProduct).mockRejectedValueOnce(new Error('Offline'))
    const saved = leave('results')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '保存并继续')!.trigger('click')
    await flushPromises()
    expect(wrapper.findAllComponents({ name: 'ElAlert' }).some(alert => alert.attributes('title') === 'Offline')).toBe(true)
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Pending edit')
    await wrapper.findAll('button').find(button => button.text() === '保存并继续')!.trigger('click')
    expect(await saved).toBe(true)
    expect(server.products[0].title.value).toBe('Pending edit')
  })

  it('discards every product edit on tab changes without writing to the server', async () => {
    const second = product()
    second.id = 'product-2'
    server.products.push(second)
    await mountPage()
    await wrapper.find('[data-validation-field="title"] input').setValue('Discard first')
    await wrapper.findAll('.product-item')[1].trigger('click')
    await wrapper.find('[data-validation-field="title"] input').setValue('Discard second')
    const leave = wrapper.findComponent({ name: 'ElTabs' }).props('beforeLeave') as () => Promise<boolean>
    const pending = leave()
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '放弃修改并继续')!.trigger('click')
    expect(await pending).toBe(true)
    expect(api.saveProduct).not.toHaveBeenCalled()
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Original title')
    await wrapper.findAll('.product-item')[0].trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Original title')
    expect(wrapper.find('.workspace-actions').text()).not.toContain('未保存')
    expect(await leave()).toBe(true)
  })

  it('lets common settings be discarded when returning to review', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    const settings = wrapper.findAll('[data-label="小红书品牌"] input')
    expect(settings).toHaveLength(2)
    await settings[1].setValue('Discard brand')
    const leave = wrapper.findComponent({ name: 'ElTabs' }).props('beforeLeave') as (next: string) => Promise<boolean>
    const pending = leave('review')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '放弃修改并继续')!.trigger('click')
    expect(await pending).toBe(true)
    expect(api.saveXiaohongshuSettings).not.toHaveBeenCalled()
    expect((settings[1].element as HTMLInputElement).value).toBe('奇思')
  })

  it('saves common settings before leaving an empty batch', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.products = []
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    await wrapper.find('[data-label="小红书品牌"] input').setValue('New shared brand')
    const leave = wrapper.findComponent({ name: 'ElTabs' }).props('beforeLeave') as (next: string) => Promise<boolean>
    const pending = leave('review')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '保存并继续')!.trigger('click')
    expect(await pending).toBe(true)
    expect(api.saveXiaohongshuSettings).toHaveBeenCalledWith('batch-1', expect.objectContaining({ brand: 'New shared brand' }))
    expect(api.saveProduct).not.toHaveBeenCalled()
  })

  it('only warns on browser unload when there are pending changes', async () => {
    await mountPage()
    const clean = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(clean)
    expect(clean.defaultPrevented).toBe(false)
    await wrapper.find('[data-validation-field="title"] input').setValue('Pending edit')
    const dirty = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(dirty)
    expect(dirty.defaultPrevented).toBe(true)
  })

  it('applies bulk prefixes only to selected products and keeps existing form edits', async () => {
    const second = product()
    second.id = 'product-2'
    server.products.push(second)
    await mountPage()
    await wrapper.find('[data-label="品牌 ID"] input').setValue('42')
    await wrapper.find('#workspace-bulk-edit').trigger('click')
    wrapper.find('[data-label="选择商品"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', ['product-1'])
    await wrapper.find('[data-label="批量修改值"] input').setValue('New ')
    await wrapper.findAll('button').find((button) => button.text() === '应用到所选商品')!.trigger('click')
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="title"] input').element.value).toBe('Original title')
    expect(wrapper.find<HTMLInputElement>('[data-validation-field="listing.english_title"] input').element.value).toBe('New Original title')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].brand_id.value).toBe('42')
    expect(server.products[0].title.value).toBe('Original title')
    expect(server.products[0].listing.english_title.value).toBe('New Original title')
    expect(server.products[1].title.value).toBe('Original title')
    expect(server.products[1].listing.english_title.value).toBeNull()
  })

  it('bulk clearing removes product Xiaohongshu overrides for shared inheritance', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.products[0].form_data.xiaohongshu = { brand: 'Local brand' }
    await mountPage()
    await wrapper.find('#workspace-bulk-edit').trigger('click')
    wrapper.find('[data-label="选择商品"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', ['product-1'])
    wrapper.find('[data-label="修改字段"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'xiaohongshu.brand')
    await flushPromises()
    wrapper.find('[data-label="清空字段"]').findComponent({ name: 'ElCheckbox' }).vm.$emit('update:modelValue', true)
    await flushPromises()
    await wrapper.findAll('button').find((button) => button.text() === '应用到所选商品')!.trigger('click')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.xiaohongshu).toEqual({ size: 'XL', weight_grams: 1000 })
  })

  it('lets Miaoshou switch to custom pricing without losing entered SKU prices', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.products[0].form_data.product_processing_profile = 'miaoshou-v1'
    await mountPage()
    wrapper.find('[aria-label="价格设置"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', 'custom')
    await flushPromises()
    expect(wrapper.find('[aria-label="商品定价"]').exists()).toBe(false)
    wrapper.find('[data-label="SKU价格"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', 45)
    await flushPromises()
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.price_mode).toBe('custom')
    expect(server.products[0].skus[0].price.value).toBe(45)
  })

  it('keeps supplied Miaoshou import prices editable by default', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.products[0].skus[0].price.value = 38
    await mountPage()
    expect(api.previewProductPricing).not.toHaveBeenCalled()
    expect(wrapper.find('[aria-label="价格设置"]').findComponent({ name: 'ElSelect' }).props('modelValue')).toBe('custom')
    await wrapper.find('#workspace-save').trigger('click')
    await flushPromises()
    expect(server.products[0].skus[0].price.value).toBe(38)
  })

  it('enables Amazon product processing without submitting during navigation', async () => {
    await mountPage()
    const processing = wrapper.find('#workspace-process')
    expect(processing.attributes('disabled')).toBeUndefined()
    await processing.trigger('click')
    expect(wrapper.find('.processing-template-note').text()).toContain('Amazon 英文 Listing')
    expect(wrapper.text()).not.toContain('一个商品，多张参考图')
    expect(wrapper.find('.test-dialog').findComponent({ name: 'ElAlert' }).attributes('description')).toContain('在下方商品表单的图片区自行添加')
    expect(api.processProducts).not.toHaveBeenCalled()
    expect(api.runBatch).not.toHaveBeenCalled()
  })

  it('allows Amazon English completion with current edits and preserves manual fields', async () => {
    server.products[0].form_data.product_processing_profile = 'amazon-us-v1'
    server.products[0].form_data._amazon_copy_error = 'Amazon 英文文案待核对'
    vi.mocked(api.retranslateProduct).mockImplementation(async (draft) => {
      const translated = copy(draft)
      translated.version++
      translated.listing.english_title.value = 'Faithful English Product Title For Amazon'
      delete translated.form_data._amazon_copy_error
      return translated
    })
    await mountPage()
    await wrapper.find('[data-label="平台类目 ID"] input').setValue('12345')
    await wrapper.findAll('button').find((button) => button.text() === '补全英文文案')!.trigger('click')
    await flushPromises()
    expect(api.retranslateProduct).toHaveBeenCalledWith(expect.objectContaining({ category_id: expect.objectContaining({ value: '12345' }) }))
    expect(wrapper.find<HTMLInputElement>('[data-label="平台类目 ID"] input').element.value).toBe('12345')
    expect(api.runBatch).not.toHaveBeenCalled()
  })

  it('retranslates the current edited Chinese draft and preserves it on translation failure', async () => {
    server.template_key = 'miaoshou-crossborder-v1'
    server.products[0].title.value = '中文商品标题'
    server.products[0].form_data.attributes = '中文属性'
    server.products[0].form_data._crossborder_copy_error = '首次翻译失败'
    let finish!: (draft: ProductDraft) => void
    vi.mocked(api.retranslateProduct).mockImplementation(() => new Promise((resolve) => { finish = resolve }))
    await mountPage()
    await wrapper.find('[data-label="商品属性"] input').setValue('修改后的中文属性')
    const button = wrapper.findAll('button').find((item) => item.text() === '重新翻译')!
    await button.trigger('click')
    await flushPromises()
    expect(api.retranslateProduct).toHaveBeenCalledWith(expect.objectContaining({
      id: 'product-1', version: 1, form_data: expect.objectContaining({ attributes: '修改后的中文属性' }),
    }))
    expect(button.attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('button').find((item) => item.text() === '保存草稿')!.attributes('disabled')).toBeDefined()
    const failed = copy(vi.mocked(api.retranslateProduct).mock.calls[0][0])
    failed.version = 2
    failed.form_data._crossborder_copy_error = '英文文案未通过检查'
    server.products[0] = failed
    finish(copy(failed))
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-label="英文商品标题"] input').element.value).toBe('中文商品标题')
    expect(wrapper.find<HTMLInputElement>('[data-label="商品属性"] input').element.value).toBe('修改后的中文属性')
    expect(button.attributes('disabled')).toBeUndefined()
    const english = copy(failed)
    english.version = 3
    english.title.value = 'English Product'
    english.form_data.attributes = 'English attributes'
    delete english.form_data._crossborder_copy_error
    vi.mocked(api.retranslateProduct).mockImplementation(async () => {
      server.products[0] = english
      return copy(english)
    })
    await button.trigger('click')
    await flushPromises()
    expect(wrapper.find<HTMLInputElement>('[data-label="英文商品标题"] input').element.value).toBe('English Product')
    expect(wrapper.find<HTMLInputElement>('[data-label="商品属性"] input').element.value).toBe('English attributes')
    expect(api.saveProduct).not.toHaveBeenCalled()
  })

  it('hides English retranslation on domestic templates', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    await mountPage()
    expect(wrapper.findAll('button').some((button) => button.text() === '重新翻译')).toBe(false)
  })

  it('offers combined re-export for historical Miaoshou batches without a package', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.status = 'completed'
    server.products[0].status = 'completed'
    vi.mocked(api.refreshBatchExport).mockResolvedValue({ message: 'Exported' })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    expect(wrapper.find('.result-actions').text()).toContain('下载妙手抖店 XLSX')
    expect(wrapper.find('.result-actions').text()).not.toContain('重新生成最新 XLSX')
    expect(wrapper.find('.result-actions').text()).not.toContain('下载小红书妙手 ZIP')
    const refresh = wrapper.findAll('button').find((button) => button.text() === '重新导出抖音与小红书')!
    expect(refresh.attributes('disabled')).toBeUndefined()
    await refresh.trigger('click')
    await flushPromises()
    expect(api.refreshBatchExport).toHaveBeenCalledWith('batch-1')
  })

  it('offers current Xiaohongshu downloads and keeps stale packages visible with refresh guidance', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    queryClient.setQueryData(['artifacts', 'batch-1'], [
      { id: 'zip-1', kind: 'xiaohongshu_package_001', filename: 'package-001.zip' },
      { id: 'zip-2', kind: 'xiaohongshu_package_002', filename: 'package-002.zip' },
    ])
    const current = { ...await api.getXiaohongshuExport('batch-1'), status: 'ready', packages: [
      { filename: 'package-001.zip', product_count: 1, sku_count: 1, bytes: 100 },
      { filename: 'package-002.zip', product_count: 1, sku_count: 1, bytes: 100 },
    ] }
    queryClient.setQueryData(['xiaohongshu-export', 'batch-1'], current)
    await flushPromises()
    const links = wrapper.findAll('.result-actions a').filter((link) => link.text().includes('下载小红书妙手 ZIP'))
    expect(links.map((link) => link.attributes('href'))).toEqual([
      '/api/v1/artifacts/zip-1/download', '/api/v1/artifacts/zip-2/download',
    ])
    queryClient.setQueryData(['xiaohongshu-export', 'batch-1'], { ...current, status: 'stale', packages: [] })
    await flushPromises()
    expect(wrapper.find('.result-actions').text()).toContain('package-001.zip · 需刷新')
    expect(wrapper.find('.result-actions').text()).toContain('package-002.zip · 需刷新')
    expect(wrapper.findAll('.result-actions a').filter((link) => (
      link.attributes('href')?.includes('/artifacts/zip-')
    ))).toHaveLength(0)
  })

  it('guides historical domestic batches with no Xiaohongshu package to refresh exports', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.status = 'completed'
    server.products[0].status = 'completed'
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    expect(wrapper.find('.result-actions').text()).toContain('重新导出抖音与小红书')
    expect(wrapper.find('.xiaohongshu-export-guide').exists()).toBe(true)
  })

  it('saves Xiaohongshu public settings after batch creation and preserves unsaved changes on refetch', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.image_text_language = 'zh-CN'
    server.status = 'completed'
    server.products[0].status = 'completed'
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    expect(wrapper.find('[data-label="缺省库存"]').exists()).toBe(false)
    expect(wrapper.find('[data-label="尺码"]').exists()).toBe(false)
    expect(wrapper.find('[data-label="重量（g）"]').exists()).toBe(false)
    const publicBrand = () => wrapper.findAll('[data-label="小红书品牌"] input')[1]
    await publicBrand().setValue('独立品牌')
    await queryClient.invalidateQueries({ queryKey: ['xiaohongshu-export', 'batch-1'] })
    await flushPromises()
    expect((publicBrand().element as HTMLInputElement).value).toBe('独立品牌')
    await wrapper.findAll('button').find((button) => button.text() === '保存公共信息')!.trigger('click')
    await flushPromises()
    expect(api.saveXiaohongshuSettings).toHaveBeenCalledWith('batch-1', expect.objectContaining({ brand: '独立品牌' }))
    expect(api.refreshBatchExport).not.toHaveBeenCalled()
  })

  it('keeps Xiaohongshu category independent and clearing restores inheritance', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.products[0].category_id.value = '12345'
    await mountPage()
    await wrapper.find('[data-label="小红书类目"] input').setValue('家居 > 摆件')
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.xiaohongshu).toEqual({ category: '家居 > 摆件', size: 'XL', weight_grams: 1000 })
    expect(server.products[0].category_id.value).toBe('12345')
    await wrapper.find('[data-label="小红书类目"] input').setValue('')
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.xiaohongshu).toEqual({ size: 'XL', weight_grams: 1000 })
  })

  it('collapses completed imports by default and keeps their details and actions accessible', async () => {
    vi.mocked(api.listImports).mockResolvedValue([importRecord('finished'), importRecord('cancelled', 'cancelled')])
    await mountPage()
    expect(wrapper.findAll('.import-job')).toHaveLength(0)
    expect(wrapper.find('.import-monitor-summary').text()).toContain('2 项已结束')
    const toggle = wrapper.find('.import-monitor-actions button')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    await wrapper.findAll('.import-monitor-actions button').find((button) => button.text().includes('展开已结束'))!.trigger('click')
    expect(wrapper.findAll('.import-job')).toHaveLength(2)
    expect(wrapper.findAll('.import-job button[title="删除导入文件"]')).toHaveLength(2)
    await toggle.trigger('click')
    expect(wrapper.findAll('.import-job')).toHaveLength(0)
  })

  it('keeps active imports, failures, missing fields and subject warnings visible', async () => {
    vi.mocked(api.listImports).mockResolvedValue([
      importRecord('finished'),
      importRecord('working', 'waiting_rate_limit'),
      importRecord('failed', 'failed'),
      importRecord('missing', 'completed', { missing_fields: ['商品长度'] }),
      importRecord('mismatch', 'completed', { vision: { same_subject: false } }),
    ])
    await mountPage()
    expect(wrapper.findAll('.import-job')).toHaveLength(0)
    await wrapper.find('.import-monitor-actions button').trigger('click')
    expect(wrapper.findAll('.import-job-title strong').map((node) => node.text())).toEqual([
      'working.png', 'failed.png', 'missing.png', 'mismatch.png',
    ])
    expect(wrapper.find('.import-monitor-summary').text()).toContain('1 项解析中 · 1 项失败 · 2 项待核对 · 1 项已结束')
    expect(wrapper.find('.missing-fields').text()).toContain('商品长度')
    expect(wrapper.findAll('button').find((button) => button.text() === '确认并运行')!.attributes('disabled')).toBeDefined()
  })

  it('keeps low-confidence import warnings visible after parsing completes', async () => {
    vi.mocked(api.listImports).mockResolvedValue([
      importRecord('finished'),
      { ...importRecord('review'), error_code: 'VISION_REVIEW_REQUIRED', error_message: '图片分类需要人工确认' },
      importRecord('warning', 'completed', { vision: { warnings: ['主图分类置信度较低'] } }),
    ])
    await mountPage()
    expect(wrapper.findAll('.import-job')).toHaveLength(0)
    await wrapper.find('.import-monitor-actions button').trigger('click')
    expect(wrapper.findAll('.import-job-title strong').map((node) => node.text())).toEqual(['review.png', 'warning.png'])
    expect(wrapper.find('.import-monitor-summary').text()).toContain('2 项待核对 · 1 项已结束')
  })

  it('automatically collapses finished records when the last active import completes', async () => {
    vi.mocked(api.listImports).mockResolvedValue([importRecord('finished'), importRecord('working', 'parsing')])
    await mountPage()
    await wrapper.find('.import-monitor-actions button').trigger('click')
    await wrapper.findAll('.import-monitor-actions button').find((button) => button.text().includes('展开已结束'))!.trigger('click')
    expect(wrapper.findAll('.import-job')).toHaveLength(2)
    queryClient.setQueryData(['imports', 'batch-1'], [importRecord('finished'), importRecord('working')])
    await flushPromises()
    expect(wrapper.findAll('.import-job')).toHaveLength(0)
    expect(wrapper.findAll('.import-monitor-actions button')[1].attributes('aria-expanded')).toBe('false')
    expect(wrapper.findAll('button').find((button) => button.text() === '确认并运行')!.attributes('disabled')).toBeUndefined()
  })

  it('preserves manual expansion across polling and shows newly queued imports immediately', async () => {
    vi.mocked(api.listImports).mockResolvedValue([importRecord('finished')])
    await mountPage()
    await wrapper.find('.import-monitor-actions button').trigger('click')
    await wrapper.findAll('.import-monitor-actions button').find((button) => button.text().includes('展开已结束'))!.trigger('click')
    queryClient.setQueryData(['imports', 'batch-1'], [importRecord('finished')])
    await flushPromises()
    expect(wrapper.find('.import-job-title strong').text()).toBe('finished.png')
    queryClient.setQueryData(['imports', 'batch-1'], [importRecord('finished'), importRecord('new', 'pending')])
    await flushPromises()
    expect(wrapper.findAll('.import-job-title strong').map((node) => node.text())).toEqual(['new.png'])
    expect(wrapper.findAll('.import-monitor-actions button')[1].attributes('aria-expanded')).toBe('false')
  })

  it('returns the form to the top only when switching products', async () => {
    const second = product()
    second.id = 'product-2'
    second.spu.value = 'SPU-2'
    server.products.push(second)
    await mountPage()
    const editor = wrapper.find<HTMLElement>('.editor')
    const list = wrapper.find<HTMLElement>('.product-list-scroll')
    editor.element.scrollTop = 420
    list.element.scrollTop = 80
    queryClient.setQueryData(['batch', 'batch-1'], copy(server))
    await flushPromises()
    expect(editor.element.scrollTop).toBe(420)
    await wrapper.findAll('.product-item')[1].trigger('click')
    await flushPromises()
    expect(editor.element.scrollTop).toBe(0)
    expect(list.element.scrollTop).toBe(80)
    expect(wrapper.find('.product-item.active').attributes('aria-current')).toBe('true')
  })
})

describe('live result updates', () => {
  it.each(['failed', 'completed_with_blockers'] as const)('reconfirms a %s product before running the batch again', async (status) => {
    server.status = 'completed_with_blockers'
    server.products[0].status = status
    const ready = product()
    ready.id = 'product-ready'
    ready.status = 'ready'
    server.products.push(ready)
    await mountPage()
    vi.mocked(api.validateBatch).mockResolvedValue({
      valid: true, product_count: 2, sku_count: 2, import_ready_count: 0, issues: [],
    })
    vi.mocked(api.confirmProduct).mockImplementation(async (id) => {
      const current = server.products.find((item) => item.id === id)!
      current.status = 'ready'
      return copy(current)
    })
    vi.mocked(api.runBatch).mockImplementation(async () => {
      expect(server.products.every((item) => item.status === 'ready')).toBe(true)
      return { message: 'Queued' }
    })
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(api.confirmProduct).toHaveBeenCalledExactlyOnceWith('product-1')
    expect(api.runBatch).toHaveBeenCalledExactlyOnceWith('batch-1')
  })

  it('does not queue a failed product when reconfirmation is rejected', async () => {
    server.status = 'completed_with_blockers'
    server.products[0].status = 'failed'
    await mountPage()
    vi.mocked(api.validateBatch).mockResolvedValue({
      valid: true, product_count: 1, sku_count: 1, import_ready_count: 0, issues: [],
    })
    vi.mocked(api.confirmProduct).mockRejectedValueOnce(new Error('Validation failed'))
    await wrapper.find('#workspace-run').trigger('click')
    await flushPromises()
    expect(api.confirmProduct).toHaveBeenCalledWith('product-1')
    expect(api.runBatch).not.toHaveBeenCalled()
  })

  it('starts result polling after confirmation without reloading the page', async () => {
    await mountPage()
    vi.useFakeTimers()
    const result = retryableImages()
    result.images = []
    result.slots.forEach((slot) => { slot.task_status = 'pending' })
    vi.mocked(api.validateBatch).mockResolvedValue({
      valid: true, product_count: 1, sku_count: 1, import_ready_count: 0, issues: [],
    })
    vi.mocked(api.runBatch).mockImplementation(async () => {
      server.status = 'running'
      server.products[0].status = 'collecting'
      vi.mocked(api.listGeneratedImages).mockImplementation(async () => ({ products: [copy(result)] }))
      return { message: 'Queued' }
    })
    await wrapper.findAll('button').find((button) => button.text() === '确认并运行')!.trigger('click')
    await flushPromises()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    expect(wrapper.find('.generated-product-summary').text()).toContain('采集')
    const calls = vi.mocked(api.listGeneratedImages).mock.calls.length
    result.slots[0].task_status = 'running'
    await vi.advanceTimersByTimeAsync(2500)
    await flushPromises()
    expect(api.listGeneratedImages).toHaveBeenCalledTimes(calls + 1)
    expect(queryClient.getQueryData<{ products: GeneratedImageProduct[] }>(['generated-images', 'batch-1'])!
      .products[0].slots[0].task_status).toBe('running')
  })

  it('reconnects events in results and cancels reconnect on unmount', async () => {
    server.status = 'running'
    await mountPage()
    vi.useFakeTimers()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    const first = TestEventSource.instances.at(-1)!
    await first.onerror!()
    await vi.advanceTimersByTimeAsync(2500)
    expect(TestEventSource.instances).toHaveLength(2)
    const second = TestEventSource.instances.at(-1)!
    await second.onerror!()
    wrapper.unmount()
    await vi.advanceTimersByTimeAsync(2500)
    expect(TestEventSource.instances).toHaveLength(2)
  })

  it('uses the batch event snapshot without another full detail request', async () => {
    server.status = 'running'
    await mountPage()
    useWorkspaceStore().activeTab = 'progress'
    await flushPromises()
    const source = TestEventSource.instances.at(-1)!
    source.onopen!()
    const calls = vi.mocked(api.getBatch).mock.calls.length
    const listener = source.addEventListener.mock.calls.find((call) => call[0] === 'batch')![1]
    const detail = { ...copy(server), name: 'Stream update' }
    listener({ data: JSON.stringify(detail) })
    await flushPromises()
    expect(queryClient.getQueryData<BatchDetail>(['batch', 'batch-1'])?.name).toBe('Stream update')
    expect(api.getBatch).toHaveBeenCalledTimes(calls)
  })
})

async function selectImage(sectionIndex = 2) {
  await wrapper.findAll('.asset-add-button')[sectionIndex].trigger('click')
  const input = wrapper.find<HTMLInputElement>('.asset-file-input')
  const file = new File(['image'], 'new.png', { type: 'image/png' })
  Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
  await input.trigger('change')
  await flushPromises()
  return file
}

describe('template result displays', () => {
  it.each([
    { template: 'amazon-us-v1', count: 4, strategy: 'amazon-detail-four-v1', label: '下载 Amazon 批量导入 XLSX' },
    { template: 'douyin-miaoshou-v1', count: 6, strategy: 'zh-cn-six-v1', label: '下载妙手抖店 XLSX' },
  ])('renders $template results even when template metadata is unavailable', async ({ template, count, strategy, label }) => {
    server.template_key = template
    server.products[0].title.value = 'A long product title with dimensions and material information'
    vi.mocked(api.listPlatformTemplates).mockRejectedValueOnce(new Error('Metadata unavailable'))
    const slots = Array.from({ length: count }, (_, index) => ({
      slot: `slot-${index}`, order: index + 1, label: `Image ${index + 1}`,
      usage: 'Details', width: 960, height: 1280,
    }))
    const result: GeneratedImageProduct = {
      product_id: 'product-1', expected_count: count, strategy_version: strategy, slots,
      images: slots.map((slot) => ({
        id: slot.slot, product_id: 'product-1', filename: `${slot.slot}.png`, slot: slot.slot,
        preview_url: `/preview/${slot.slot}`, download_url: `/download/${slot.slot}`,
        copy_url: `/preview/${slot.slot}`, address_type: 'local' as const, status: 'generated' as const,
      })).reverse(),
    }
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [result] })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()

    const links = wrapper.findAll('.result-actions a')
    expect(links[0].text()).toBe(label)
    expect(links[0].attributes('href')).toBe('/api/v1/batches/batch-1/result.xlsx')
    expect(links).toHaveLength(2)
    const group = wrapper.find('.generated-product-results')
    expect(group.find('.generated-product-heading h3').text()).toBe(server.products[0].title.value)
    expect(group.find('.generated-product-heading').text()).toContain(`已生成 ${count}/${count} 张`)
    const grid = group.find('.generated-product-grid')
    expect(grid.find('h3').exists()).toBe(false)
    expect(grid.findAll('.batch-image-item')).toHaveLength(count)
    expect(grid.findAll('img').map((item) => item.attributes('src'))).toEqual(slots.map((slot) => `/preview/${slot.slot}`))
    expect(group.find('.is-missing').exists()).toBe(false)
  })

  it('keeps missing images visible beneath the product heading', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    const slots = Array.from({ length: 6 }, (_, index) => ({
      slot: `slot-${index}`, order: index + 1, label: `Image ${index + 1}`, usage: 'Details', width: 480, height: 480,
    }))
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [{
      product_id: 'product-1', expected_count: 6, strategy_version: 'zh-cn-six-v1', slots, images: [],
    }] })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    expect(wrapper.findAll('.generated-product-grid .is-missing')).toHaveLength(6)
    expect(wrapper.find('.generated-product-heading').text()).toContain('已生成 0/6 张')
    expect(wrapper.find('.generated-product-warning').exists()).toBe(true)
  })
})

function retryableImages(): GeneratedImageProduct {
  return {
    product_id: 'product-1', expected_count: 2, strategy_version: 'amazon-detail-four-v1',
    slots: ['02_detail_closeup', '03_features_function'].map((slot, index) => ({
      slot, order: index + 1, label: slot, usage: 'Details', width: 960, height: 960,
      task_status: 'succeeded', attempt: 1,
    })),
    images: ['02_detail_closeup', '03_features_function'].map((slot) => ({
      id: slot, product_id: 'product-1', slot, filename: `${slot}.jpg`,
      preview_url: `/preview/${slot}?v=old`, download_url: `/download/${slot}?v=old`,
      copy_url: '/image.jpg', address_type: 'public', status: 'uploaded',
    })),
  }
}

describe('image retry progress', () => {
  it.each(['uncertain', 'unavailable'] as const)('offers human approval for %s reviews and keeps existing images', async (decision) => {
    server.products[0].status = 'failed'
    const result = retryableImages()
    result.slots.forEach((slot) => {
      slot.task_status = 'failed'
      slot.subject_review = { decision, confidence: 0, reason: '需要人工确认' }
    })
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [result] })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    const approve = wrapper.findAll('button').find((button) => button.text() === '人工确认主体并继续')!
    expect(approve.exists()).toBe(true)
    expect(wrapper.findAll('.generated-preview-trigger img')).toHaveLength(2)
    await approve.trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(api.approveGeneratedSubjectReview).toHaveBeenCalledWith('product-1')
    expect(api.retryGeneratedImage).not.toHaveBeenCalled()
  })

  it('does not offer human approval for an explicit subject mismatch', async () => {
    server.products[0].status = 'failed'
    const result = retryableImages()
    result.slots[0].subject_review = { decision: 'fail', confidence: 0.2, reason: 'wrong product' }
    result.slots[1].subject_review = { decision: 'uncertain', confidence: 0.5, reason: 'uncertain' }
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [result] })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    expect(wrapper.text()).not.toContain('人工确认主体并继续')
  })

  it('tracks two submissions independently and keeps queued slots disabled', async () => {
    server.products[0].status = 'completed'
    const result = retryableImages()
    vi.mocked(api.listGeneratedImages).mockImplementation(async () => copy({ products: [result] }))
    const finish = new Map<string, () => void>()
    vi.mocked(api.retryGeneratedImage).mockImplementation((_productId, slot) => new Promise((resolve) => {
      finish.set(slot, () => {
        result.slots.find((item) => item.slot === slot)!.task_status = 'queued'
        resolve({ message: 'Queued' })
      })
    }))
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    const buttons = wrapper.findAll('button[title="重新生成此图片"]')
    await buttons[0].trigger('click')
    expect(buttons[0].attributes('disabled')).toBeDefined()
    expect(buttons[1].attributes('disabled')).toBeUndefined()
    await buttons[1].trigger('click')
    expect(wrapper.findAll('.image-task-progress').map((item) => item.text())).toEqual(['正在提交重试', '正在提交重试'])
    expect(api.retryGeneratedImage).toHaveBeenCalledTimes(2)
    finish.get('02_detail_closeup')!()
    await flushPromises()
    expect(wrapper.findAll('.image-task-progress').map((item) => item.text())).toEqual(['已排队', '正在提交重试'])
    expect(buttons.every((button) => button.attributes('disabled') !== undefined)).toBe(true)
    finish.get('03_features_function')!()
    await flushPromises()
    expect(wrapper.findAll('.image-task-progress').map((item) => item.text())).toEqual(['已排队', '已排队'])
    expect(wrapper.findAll('button').find((button) => button.text() === '重新生成最新 XLSX')!.attributes('disabled')).toBeDefined()
  })

  it.each([
    ['waiting_product_slot', '等待同商品其他图片完成'],
    ['preparing_inputs', '准备商品主图'],
    ['waiting_image_slot', '等待图片服务并发位'],
    ['vision_retry_wait', '视觉服务连接失败，等待重试'],
    ['requesting', '主体错误，换策略重新生成'],
    ['awaiting_subject_review', '图片已生成，等待四图主体复核'],
    ['subject_reviewing', '四张详情图主体复核中'],
    ['subject_review_retry_wait', '主体复核服务异常，等待重试'],
    ['subject_retry_queued', '主体错误，等待换策略重生'],
    ['uploading_retry', '上传 OSS 并验证访问'],
  ])('shows the %s phase beside the previous image', async (state, label) => {
    server.products[0].status = 'completed'
    const result = retryableImages()
    result.slots[1].task_status = 'running'
    result.slots[1].progress = {
      state, subject_retry_strategy: state === 'requesting', request_attempt: 2, max_attempts: 3,
    }
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [result] })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    const card = wrapper.findAll('.batch-image-item')[1]
    expect(card.find('.image-task-progress').text()).toContain(label)
    expect(card.find('.image-task-progress').text()).toContain('请求 2/3')
    const reviewStates = ['awaiting_subject_review', 'subject_reviewing', 'subject_review_retry_wait']
    expect(card.text()).toContain(reviewStates.includes(state)
      ? '当前展示已生成图片，尚待主体复核'
      : '当前展示上次生成的图片')
    expect(card.attributes('aria-busy')).toBe('true')
  })

  it('updates both thumbnail and open preview when the same asset gets a new version', async () => {
    server.products[0].status = 'completed'
    const result = retryableImages()
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [result] })
    await mountPage()
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    await wrapper.findAll('.generated-preview-trigger')[1].trigger('click')
    const oldUrl = result.images[1].preview_url
    await wrapper.findAll('.generated-preview-trigger img')[1].trigger('error')
    expect(wrapper.text()).toContain('浏览器加载失败')
    const updated = copy(result)
    updated.images[1].preview_url = '/preview/03_features_function?v=new'
    updated.slots[1].attempt = 2
    queryClient.setQueryData(['generated-images', 'batch-1'], { products: [updated] })
    await flushPromises()
    expect(wrapper.findAll('.generated-preview-trigger img')[1].attributes('src')).toBe(updated.images[1].preview_url)
    expect(wrapper.find('.generated-image-preview img').attributes('src')).toBe(updated.images[1].preview_url)
    expect(wrapper.findAll(`img[src="${oldUrl}"]`)).toHaveLength(0)
    expect(wrapper.text()).not.toContain('浏览器加载失败')
    expect(wrapper.text()).toContain('重试已完成')
  })
})

describe('single-product image actions', () => {
  it.each([undefined, 'USD'])('renders crossborder pricing with default CNY and preserves saved currency (%s)', async (savedCurrency) => {
    server.template_key = 'miaoshou-crossborder-v1'
    server.image_text_language = 'en'
    const draft = server.products[0]
    draft.product_length.value = 74
    draft.product_width.value = 65
    draft.product_height.value = 75
    draft.weight.source = 'default'
    draft.listing.description.value = 'Original hidden description'
    draft.form_data.attributes = 'Press the button to lift the cover.'
    if (savedCurrency) draft.form_data.pricing_settings = { currency: savedCurrency }
    const initialCurrency = savedCurrency ?? 'CNY'
    const nextCurrency = initialCurrency === 'CNY' ? 'USD' : 'CNY'
    vi.mocked(api.previewProductPricing).mockImplementation(async (_dimensions, settings) => ({
      currency: String(settings?.currency ?? 'CNY'), mode: 'overseas', target_margin: '96.56',
      exchange_rate: '6.6644', usd_price: '8.99', volume_cm3: '360.75', production_cost: '2.0613255',
      production_cost_display: '2.06', raw_price: '8.991395', rounded_price: '8.99',
      final_price: settings?.currency === 'CNY' ? '59.99' : '8.99', actual_margin: '96.56',
    }))
    await mountPage()
    expect(wrapper.text()).toContain('妙手跨境商品信息')
    expect(wrapper.text()).toContain('22 列模板')
    expect(wrapper.find('[data-label="英文商品描述"]').exists()).toBe(false)
    expect(wrapper.find<HTMLInputElement>('[data-label="商品属性"] input').element.value).toBe('Press the button to lift the cover.')
    expect(wrapper.find('[data-label="重量（kg）"]').findComponent({ name: 'ElInputNumber' }).attributes('modelvalue')).toBe('1')
    expect(wrapper.find('[data-label="小红书类目"]').exists()).toBe(false)
    expect(wrapper.find('[aria-label="商品定价"]').text()).toContain(`国外定价（${initialCurrency}）`)
    expect(wrapper.find('[aria-label="商品定价"]').text()).toContain(initialCurrency === 'CNY' ? '59.99' : '8.99')
    expect(api.previewProductPricing).toHaveBeenCalledWith([74, 65, 75], expect.objectContaining({
      mode: 'overseas', currency: initialCurrency, target_margin: 0.9656, exchange_rate: 6.6644,
    }))
    await wrapper.find('[data-label="导出货币"]').findComponent({ name: 'ElSegmented' }).vm.$emit('update:modelValue', nextCurrency)
    await flushPromises()
    expect(wrapper.find('[aria-label="商品定价"]').text()).toContain(nextCurrency === 'CNY' ? '59.99' : '8.99')
    expect(wrapper.find('.result-actions').text()).toContain('下载妙手跨境 XLSX')
    expect(wrapper.find('.result-actions').text()).not.toContain('小红书')
    expect(api.getXiaohongshuExport).not.toHaveBeenCalled()
    await wrapper.find('[data-label="商品属性"] input').setValue('Moving lens cover.')
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.pricing_settings).toMatchObject({ currency: nextCurrency, mode: 'overseas' })
    expect(server.products[0].form_data.attributes).toBe('Moving lens cover.')
    expect(server.products[0].listing.description.value).toBe('Original hidden description')
    expect(server.products[0].weight.value).toBe(1)
  })

  it.each([
    [undefined, 'Legacy description', 2.5],
    ['', '', null],
  ])('keeps crossborder attributes and manual weight authoritative (%s)', async (attributes, expected, weight) => {
    server.template_key = 'miaoshou-crossborder-v1'
    server.products[0].listing.description.value = 'Legacy description'
    server.products[0].weight.value = weight
    if (attributes !== undefined) server.products[0].form_data.attributes = attributes
    await mountPage()
    expect(wrapper.find<HTMLInputElement>('[data-label="商品属性"] input').element.value).toBe(expected)
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.attributes).toBe(expected)
    expect(server.products[0].weight.value).toBe(weight)
  })

  it('shows server pricing, updates all SKUs after dimension changes and clears incomplete prices', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    const draft = server.products[0]
    draft.form_data.product_processing_profile = 'miaoshou-v1'
    draft.product_length.value = 74
    draft.product_width.value = 65
    draft.product_height.value = 75
    vi.mocked(api.previewProductPricing).mockResolvedValue({
      currency: 'CNY', mode: 'domestic', target_margin: '84.00', exchange_rate: '6.6644',
      volume_cm3: '360.75', production_cost: '2.0613255',
      production_cost_display: '2.06', raw_price: '12.883284375', rounded_price: '12.88',
      final_price: '12.99', actual_margin: '84.13',
    })
    await mountPage()
    expect(api.previewProductPricing).toHaveBeenCalledWith([74, 65, 75], expect.objectContaining({ mode: 'domestic', currency: 'CNY' }))
    const summary = wrapper.find('[aria-label="商品定价"]')
    expect(summary.text()).toContain('360.75')
    expect(summary.text()).toContain('2.06')
    expect(summary.text()).toContain('12.88')
    expect(summary.text()).toContain('12.99')
    expect(summary.text()).toContain('84.13%')
    const priceInput = () => wrapper.findAll('[data-label="SKU价格"]').map(
      (row) => row.findComponent({ name: 'ElInputNumber' }),
    )
    expect(priceInput()[0].attributes('disabled')).toBeUndefined()
    await wrapper.findAll('button').find((button) => button.text() === '新增变体')!.trigger('click')
    await flushPromises()
    expect(priceInput()).toHaveLength(2)
    expect(priceInput().every((input) => input.attributes('modelvalue') === '12.99')).toBe(true)

    vi.mocked(api.previewProductPricing).mockResolvedValue({
      currency: 'CNY', mode: 'domestic', target_margin: '84.00', exchange_rate: '6.6644',
      volume_cm3: '384.8', production_cost: '2.1987472',
      production_cost_display: '2.20', raw_price: '13.74217', rounded_price: '13.74',
      final_price: '13.99', actual_margin: '84.28',
    })
    await wrapper.find('[data-label="商品高度（mm）"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', 80)
    await flushPromises()
    expect(api.previewProductPricing).toHaveBeenLastCalledWith([74, 65, 80], expect.objectContaining({ mode: 'domestic', currency: 'CNY' }))
    expect(summary.text()).toContain('13.99')
    expect(priceInput().every((input) => input.attributes('modelvalue') === '13.99')).toBe(true)
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].skus.map((sku) => sku.price.value)).toEqual([13.99, 13.99])

    await wrapper.find('[data-label="商品高度（mm）"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(summary.findComponent({ name: 'ElAlert' }).attributes('title')).toContain('请补充完整')
    expect(summary.findAll('dd').every((value) => value.text() === '-')).toBe(true)
    expect(priceInput().every((input) => !input.attributes('modelvalue'))).toBe(true)
  })

  it('leaves ordinary imported SKU prices editable without a pricing request', async () => {
    await mountPage()
    expect(api.previewProductPricing).not.toHaveBeenCalled()
    expect(wrapper.find('[aria-label="商品定价"]').exists()).toBe(false)
    expect(wrapper.find('[data-label="售价"]').findComponent({ name: 'ElInputNumber' }).attributes('disabled')).toBeUndefined()
  })

  it('renders the Miaoshou 17-column input form instead of Amazon-only fields', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.platform = 'douyin'
    server.marketplace = 'cn'
    server.language = 'zh-CN'
    server.image_text_language = 'zh-CN'
    server.products[0].form_data = { selling_points: ['便携耐用', '细节清晰'] }
    vi.mocked(api.listPlatformTemplates).mockResolvedValueOnce([{
      key: 'douyin-miaoshou-v1', label: '抖音 · 妙手模板 v1', platform: 'douyin', marketplace: 'cn',
      language: 'zh-CN', rules_summary: '中文妙手数据包；17 列', form_profile: 'miaoshou-v1',
      title_label: '中文商品标题', title_min_length: 1, title_max_length: 150, title_language: 'zh-CN',
      spec_format: 'value', spec_required: false, max_spec_dimensions: 3,
      image_profile: 'zh-cn-six-v1', export_profile: 'miaoshou-v1',
    }])

    await mountPage()

    const labels = wrapper.findAll('[data-label]').map((item) => item.attributes('data-label'))
    expect(labels).toEqual(expect.arrayContaining(['商品ID', '中文商品标题', '商品属性', 'SKU编码', 'SKU价格', 'SKU库存',
      'SKU规格名称', '规格 1', '商品长度（mm）', '商品宽度（mm）', '商品高度（mm）', '尺寸明细（04 图）',
      '主标题', '副标题', '材质', '组成颜色']))
    expect(labels).not.toEqual(expect.arrayContaining(['平台类目 ID', '品牌 ID', '重量（kg）', '英文标题']))
    expect(wrapper.text()).toContain('17 列模板')
    const attributes = wrapper.find<HTMLInputElement>('[data-label="商品属性"] input')
    expect(attributes.element.value).toBe('便携耐用；细节清晰')
    await attributes.setValue('耐磨；适合桌面摆放')
    await wrapper.find<HTMLInputElement>('[data-label="主标题"] input').setValue('河狸先盖个章')
    await wrapper.find<HTMLInputElement>('[data-label="副标题"] input').setValue('桌面创意摆件')
    await wrapper.find<HTMLInputElement>('[data-label="材质"] input').setValue('PETG')
    wrapper.find('[data-label="组成颜色"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', ['奶茶棕', '白'])
    await wrapper.find<HTMLInputElement>('[data-label="SKU规格名称"] input').setValue('颜色')
    await wrapper.find<HTMLInputElement>('[data-label="规格 1"] input').setValue('白色')
    const dimensions = wrapper.find<HTMLInputElement>('[data-label="尺寸明细（04 图）"] input')
    await dimensions.setValue('下方盒体：12cm × 12cm × 10cm')
    await wrapper.find('[data-label="商品高度（mm）"]').findComponent({ name: 'ElInputNumber' }).vm.$emit('update:modelValue', 140)
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.attributes).toBe('耐磨；适合桌面摆放')
    expect(server.products[0].form_data.dimension_details).toBe('下方盒体：12cm × 12cm × 10cm')
    expect(server.products[0].skus[0].sku_spec_name.value).toBe('颜色')
    expect(server.products[0].skus[0].spec_1.value).toBe('白色')
    expect(server.products[0].product_height.value).toBe(140)
    expect(server.products[0].product_height.confirmed).toBe(true)
    expect(server.products[0].main_image_title.value).toBe('河狸先盖个章')
    expect(server.products[0].main_image_title.source).toBe('manual')
    expect(server.products[0].title.value).toBe('Original title')
    expect(server.products[0].main_image_subtitle.value).toBe('桌面创意摆件')
    expect(server.products[0].material.value).toBe('PETG')
    expect(server.products[0].component_colors).toEqual(['奶茶棕', '白'])
    expect(server.products[0].component_colors_source).toBe('manual')
    await attributes.setValue('')
    await wrapper.find<HTMLInputElement>('[data-label="材质"] input').setValue('')
    wrapper.find('[data-label="组成颜色"]').findComponent({ name: 'ElSelect' }).vm.$emit('update:modelValue', [])
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].form_data.attributes).toBe('')
    expect(attributes.element.value).toBe('')
    expect(server.products[0].material.value).toBe('')
    expect(server.products[0].component_colors).toEqual([])
  })

  it.each([false, true])('checks saved missing fields before running, continue=%s', async (proceed) => {
    server.template_key = 'douyin-miaoshou-v1'
    server.image_text_language = 'zh-CN'
    vi.mocked(api.validateBatch).mockResolvedValue({
      valid: true, product_count: 1, sku_count: 1, import_ready_count: 0, issues: [],
    })
    if (!proceed) confirm.mockRejectedValueOnce('cancel')
    await mountPage()
    await wrapper.find<HTMLInputElement>('[data-label="主标题"] input').setValue('')
    await wrapper.findAll('button').find((button) => button.text() === '确认并运行')!.trigger('click')
    await flushPromises()
    expect(server.products[0].main_image_title.value).toBe('')
    expect(confirm).toHaveBeenCalledWith(
      expect.stringContaining('主标题、组成颜色、完整长×宽×高'), '主图信息不完整', expect.any(Object),
    )
    expect(api.validateBatch).toHaveBeenCalledTimes(proceed ? 1 : 0)
    expect(api.confirmProduct).toHaveBeenCalledTimes(proceed ? 1 : 0)
    expect(api.runBatch).toHaveBeenCalledTimes(proceed ? 1 : 0)
  })

  it('saves edited text before retrying only the template image', async () => {
    server.template_key = 'douyin-miaoshou-v1'
    server.image_text_language = 'zh-CN'
    server.products[0].status = 'completed'
    server.products[0].component_colors = ['棕']
    server.products[0].product_length.value = 86
    server.products[0].product_width.value = 66
    server.products[0].product_height.value = 72
    const result = retryableImages()
    result.strategy_version = 'zh-cn-six-v2'
    result.slots[0].slot = '00_product_main_text'
    result.images[0].slot = '00_product_main_text'
    vi.mocked(api.listGeneratedImages).mockResolvedValue({ products: [result] })
    await mountPage()
    await wrapper.find<HTMLInputElement>('[data-label="主标题"] input').setValue('河狸先来盖个章')
    useWorkspaceStore().activeTab = 'results'
    await flushPromises()
    await wrapper.findAll('button[title="重新生成此图片"]')[0].trigger('click')
    await flushPromises()
    expect(server.products[0].main_image_title.value).toBe('河狸先来盖个章')
    expect(api.retryGeneratedImage).toHaveBeenCalledWith('product-1', '00_product_main_text')
    expect(api.retryGeneratedImage).toHaveBeenCalledTimes(1)
    expect(confirm).not.toHaveBeenCalled()
  })

  it('uploads into an empty section and preserves unsaved text and image roles through refresh', async () => {
    await mountPage()
    const title = wrapper.find<HTMLInputElement>('[data-validation-field="title"] input')
    await title.setValue('Unsaved title')
    await wrapper.find('.asset-meta select').setValue('style_reference')
    const file = await selectImage()
    expect(api.uploadProductAssets).toHaveBeenCalledWith('product-1', 1, [file], 'spec_2_image')
    expect(wrapper.findAll('.asset-item')).toHaveLength(2)
    expect(title.element.value).toBe('Unsaved title')
    expect(wrapper.findAll('.asset-section')[6].findAll('.asset-item')).toHaveLength(1)
    expect(server.products[0].title.value).toBe('Original title')
    await wrapper.findAll('button').find((button) => button.text() === '保存草稿')!.trigger('click')
    await flushPromises()
    expect(server.products[0].title.value).toBe('Unsaved title')
    expect(server.products[0].assets[0].role).toBe('style_reference')
  })

  it('confirms deletion and can upload after the last image is removed', async () => {
    await mountPage()
    await wrapper.find('.asset-delete-button').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalled()
    expect(api.deleteProductAsset).toHaveBeenCalledWith('product-1', 'original', 1)
    expect(wrapper.findAll('.asset-item')).toHaveLength(0)
    expect(wrapper.findAll('.asset-add-button')).toHaveLength(8)
    await selectImage(0)
    expect(api.uploadProductAssets).toHaveBeenCalledWith('product-1', 2, expect.any(Array), 'main')
    expect(wrapper.findAll('.asset-item')).toHaveLength(1)
  })

  it('keeps the image when deletion is cancelled or fails', async () => {
    await mountPage()
    confirm.mockRejectedValueOnce('cancel')
    await wrapper.find('.asset-delete-button').trigger('click')
    await flushPromises()
    expect(api.deleteProductAsset).not.toHaveBeenCalled()
    vi.mocked(api.deleteProductAsset).mockRejectedValueOnce(new Error('Delete failed'))
    await wrapper.find('.asset-delete-button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.asset-item')).toHaveLength(1)
  })

  it('disables image changes while the batch executes', async () => {
    server.status = 'running'
    await mountPage()
    expect(wrapper.find<HTMLButtonElement>('.asset-add-button').element.disabled).toBe(true)
    expect(wrapper.find<HTMLButtonElement>('.asset-delete-button').element.disabled).toBe(true)
    expect(api.uploadProductAssets).not.toHaveBeenCalled()
    expect(api.deleteProductAsset).not.toHaveBeenCalled()
  })
})
