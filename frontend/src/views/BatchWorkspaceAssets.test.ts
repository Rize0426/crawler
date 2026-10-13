// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api, type BatchDetail, type ProductDraft } from '../api/client'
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
  getBatch: vi.fn(), listPlatformTemplates: vi.fn(), listImports: vi.fn(), saveProduct: vi.fn(),
  uploadProductAssets: vi.fn(), deleteProductAsset: vi.fn(),
} }))

const copy = <T,>(value: T): T => JSON.parse(JSON.stringify(value))
const field = <T = string,>(value: T | null = null) => ({
  value, source: 'manual' as const, source_file: null, confidence: 1, confirmed: true, warnings: [],
})
const image = (id: string, role = 'main') => ({
  id, role, filename: `${id}.png`, path: `/storage/${id}.png`, mime_type: 'image/png',
  width: 18, height: 24, sha256: 'a'.repeat(64), sku_id: null,
  sku_labels: [], position: 0, processing_requirements: [], valid: true, warnings: [],
  public_url: null, public_verified: false, white_background: false,
})
function product(): ProductDraft {
  return {
    id: 'product-1', batch_id: 'batch-1', version: 1, status: 'draft',
    title: field('Original title'), spu: field('SPU-1'), core_keyword: field(),
    category_id: field(), brand_id: field(), weight: field<number>(), product_length: field<number>(),
    product_width: field<number>(), product_height: field<number>(), component_colors: [], size_template_id: field(), dangerous_goods_code: field<number>(),
    listing: { english_title: field(), bullet_points: Array.from({ length: 5 }, () => field()),
      description: field(), search_terms: field(), raw_text: '', source_lines: {} },
    skus: [{ id: 'sku-1', sku: field('SKU-1'), spec_1: field(), spec_2: field(), spec_3: field(),
      price: field<number>(), stock: field<number>(), image: field(), spec_image: field(), upload_sku_image: false }],
    assets: [image('original')], conflicts: [], last_error: null, form_data: {},
    created_at: '', updated_at: '', measurement_schema_version: 'mm-v1',
  }
}

const passthrough = { template: '<div><slot /></div>' }
let server: BatchDetail
let wrapper: VueWrapper
let queryClient: QueryClient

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
      ElTabs: passthrough, ElTabPane: passthrough, ElForm: passthrough, ElTooltip: passthrough,
      ElSegmented: true, ElAlert: true, ElTag: true, ElInputNumber: true, ElCheckbox: true,
      ElEmpty: true, ElTable: true, ElTableColumn: true, ElIcon: true, ElUpload: true, ElDialog: true,
      ElFormItem: { props: ['label'], template: '<label :data-label="label"><slot /></label>' },
      ElButton: { props: ['disabled', 'loading'], template: '<button :disabled="disabled || loading"><slot /></button>' },
      ElInput: { props: ['modelValue'], emits: ['update:modelValue'],
        template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />' },
      ElSelect: { props: ['modelValue', 'disabled'], emits: ['change'],
        template: '<select :value="modelValue" :disabled="disabled" @change="$emit(\'change\', $event.target.value)"><slot /></select>' },
      ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' },
    },
  } })
  await flushPromises()
}

beforeEach(() => {
  vi.clearAllMocks()
  server = { id: 'batch-1', name: 'Batch', status: 'draft', sku_count: 1,
    image_text_language: 'en', products: [product()] } as BatchDetail
  vi.mocked(api.getBatch).mockImplementation(async () => copy(server))
  vi.mocked(api.listPlatformTemplates).mockResolvedValue([{
    key: 'amazon-us-v1', label: 'Amazon 美国站表单', platform: 'amazon', marketplace: 'us',
    language: 'en-US', rules_summary: '英文 Listing 与 Amazon 美国站字段限制',
  }])
  vi.mocked(api.listImports).mockResolvedValue([])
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
    server.products[0] = copy(draft)
    server.products[0].version++
    return copy(server.products[0])
  })
})

afterEach(() => {
  wrapper?.unmount()
  queryClient?.clear()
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

describe('single-product image actions', () => {
  it('uploads into an empty section and preserves unsaved text and image roles through refresh', async () => {
    await mountPage()
    const title = wrapper.find<HTMLInputElement>('[data-label="商品标题"] input')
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
