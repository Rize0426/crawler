// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import WorkspaceHelp from './WorkspaceHelp.vue'
import { tutorialSteps, type HelpContext } from '../utils/helpContent'

const contexts: HelpContext[] = ['workspace-review', 'workspace-progress', 'workspace-results', 'batch-home', 'batch-create', 'single-home', 'single-create', 'single-job']
const mountHelp = (context: HelpContext) => shallowMount(WorkspaceHelp, {
  props: { context },
  global: { stubs: {
    ElButton: { template: '<button><slot /></button>' },
    ElTour: { name: 'ElTour', props: ['modelValue', 'appendTo', 'zIndex'], template: '<div><slot /></div>' },
    ElTourStep: { name: 'ElTourStep', props: ['target', 'title', 'description'], template: '<span />' },
  } },
})

afterEach(() => { document.body.innerHTML = ''; vi.restoreAllMocks() })

describe('contextual tutorials', () => {
  it.each(contexts)('offers a safe tour without duplicating documentation in %s', async context => {
    const wrapper = mountHelp(context)
    expect(wrapper.findAll('button')).toHaveLength(1)
    expect(wrapper.findComponent({ name: 'ElTour' }).exists()).toBe(false)
    await wrapper.find('button').trigger('click')
    await flushPromises()
    expect(wrapper.findComponent({ name: 'ElTour' }).props('modelValue')).toBe(true)
    expect(wrapper.emitted('start')).toHaveLength(1)
    expect(wrapper.findAllComponents({ name: 'ElTourStep' })).toHaveLength(
      context === 'workspace-review' ? 10 : context === 'workspace-progress' || context === 'workspace-results' ? 4 : 3,
    )
    wrapper.unmount()
  })

  it('creates the tour inside the active dialog and restores focus on close', async () => {
    const dialog = document.createElement('div')
    dialog.className = 'el-dialog'
    document.body.append(dialog)
    const wrapper = mountHelp('batch-create')
    dialog.append(wrapper.element)
    await wrapper.find('button').trigger('click')
    await flushPromises()
    const tour = wrapper.findComponent({ name: 'ElTour' })
    expect(tour.props('appendTo')).toBe(dialog)
    expect(tour.props('zIndex')).toBeGreaterThan(2000)
    tour.vm.$emit('update:modelValue', false)
    await flushPromises()
    expect(wrapper.emitted('active')).toEqual([[true], [false]])
    expect(document.activeElement).toBe(wrapper.find('button').element)
    wrapper.unmount()
  })

  it('uses stable target functions and centers missing or oversized targets', async () => {
    const wrapper = mountHelp('batch-home')
    await wrapper.find('button').trigger('click')
    await flushPromises()
    const step = wrapper.findAllComponents({ name: 'ElTourStep' })[2]
    const target = step.props('target') as () => HTMLElement | null
    expect(target()).toBeNull()
    const heading = document.createElement('h2')
    heading.id = 'batch-history-heading'
    document.body.append(heading)
    vi.spyOn(heading, 'getClientRects').mockReturnValue([{}] as unknown as DOMRectList)
    vi.spyOn(heading, 'getBoundingClientRect').mockReturnValue({ width: 200, height: 30 } as DOMRect)
    expect(target()).toBe(heading)
    await wrapper.findComponent({ name: 'ElTour' }).vm.$emit('update:current', 2)
    expect(wrapper.findAllComponents({ name: 'ElTourStep' })[2].props('target')).toBe(target)
    vi.spyOn(heading, 'getBoundingClientRect').mockReturnValue({ width: 200, height: 10000 } as DOMRect)
    expect(target()).toBeNull()
    expect(tutorialSteps('single-home')[2].target).toBe('#single-history-heading')
    wrapper.unmount()
  })

  it('keeps the current tutorial target steady while allowing the tutorial panel to scroll', async () => {
    const wrapper = mountHelp('batch-home')
    await wrapper.find('button').trigger('click')
    await flushPromises()
    const pageWheel = new WheelEvent('wheel', { bubbles: true, cancelable: true, deltaY: 120 })
    document.body.dispatchEvent(pageWheel)
    expect(pageWheel.defaultPrevented).toBe(true)

    const content = document.createElement('div')
    content.className = 'el-tour__content'
    document.body.append(content)
    const panelWheel = new WheelEvent('wheel', { bubbles: true, cancelable: true, deltaY: 120 })
    content.dispatchEvent(panelWheel)
    expect(panelWheel.defaultPrevented).toBe(false)
    wrapper.unmount()
  })

  it('separates review, progress and results targets without crossing tabs', () => {
    const review = tutorialSteps('workspace-review').map((step) => step.target)
    const progress = tutorialSteps('workspace-progress').map((step) => step.target)
    const results = tutorialSteps('workspace-results', 'douyin-miaoshou-v1').map((step) => step.target)
    expect(review).toContain('#workspace-import')
    expect(review).toContain('#workspace-run')
    expect(progress).toContain('#workspace-cancel')
    expect(progress).toContain('#workspace-progress-summary')
    expect(results).toContain('.result-actions')
    expect(results).toContain('.generated-product-heading')
    expect(review.some((target) => progress.includes(target) || results.includes(target))).toBe(false)
    expect(progress.some((target) => results.includes(target))).toBe(false)
  })

  it('only includes Xiaohongshu results guidance for domestic Miaoshou', () => {
    expect(tutorialSteps('workspace-results', 'douyin-miaoshou-v1').map((step) => step.target)).toContain('.xiaohongshu-heading')
    for (const template of ['amazon-us-v1', 'miaoshou-crossborder-v1']) {
      const steps = tutorialSteps('workspace-results', template)
      expect(steps.map((step) => step.target)).not.toContain('.xiaohongshu-heading')
      expect(steps.map((step) => step.description).join('')).not.toContain('小红书')
    }
  })

  it.each([
    { template: 'amazon-us-v1', count: 12, field: '30-150 字符英文标题', translation: '补全英文文案', pricing: 'Amazon 默认使用自定义价格', sku: 'key:value', images: '四张详情图', download: 'Amazon 批量导入 XLSX' },
    { template: 'douyin-miaoshou-v1', count: 10, field: '17 列中文模板', translation: '', pricing: '国内 CNY 定价', sku: '规格名称', images: '中文六图', download: '小红书妙手 ZIP' },
    { template: 'miaoshou-crossborder-v1', count: 11, field: '22 列英文模板', translation: '重新翻译跨境文案', pricing: 'USD/CNY', sku: '英文规格名称', images: '1024×1024', download: '跨境 22 列英文 XLSX' },
  ])('matches review and result guidance to $template', ({ template, count, field, translation, pricing, sku, images, download }) => {
    const review = tutorialSteps('workspace-review', template)
    expect(review).toHaveLength(count)
    expect(review.find((step) => step.target === '.product-form-heading')?.description).toContain(field)
    expect(review.find((step) => step.target === '#workspace-translate')?.title ?? '').toBe(translation)
    expect(review.find((step) => step.target === '#workspace-pricing-heading')?.description).toContain(pricing)
    expect(review.find((step) => step.target === '#workspace-sku-heading')?.description).toContain(sku)
    expect(review.some((step) => step.target === '#workspace-assets-heading')).toBe(true)
    expect(review.some((step) => step.target === '#workspace-listing-heading')).toBe(template === 'amazon-us-v1')
    const results = tutorialSteps('workspace-results', template)
    expect(results.find((step) => step.target === '.generated-product-heading')?.description).toContain(images)
    expect(results[0].description).toContain(download)
  })

  it('closes an active tour and resets its step when the tab changes', async () => {
    const wrapper = mountHelp('workspace-review')
    await wrapper.find('button').trigger('click')
    await flushPromises()
    wrapper.findComponent({ name: 'ElTour' }).vm.$emit('update:current', 3)
    await wrapper.setProps({ context: 'workspace-results', templateKey: 'douyin-miaoshou-v1' })
    expect(wrapper.findComponent({ name: 'ElTour' }).exists()).toBe(false)
    expect(wrapper.emitted('active')).toEqual([[true], [false]])
    await wrapper.find('button').trigger('click')
    await flushPromises()
    const steps = wrapper.findAllComponents({ name: 'ElTourStep' })
    expect(steps).toHaveLength(5)
    expect(steps[0].props('title')).toBe('1. 下载或刷新平台文件')
    wrapper.unmount()
  })

  it('closes an active tour when the template changes', async () => {
    const wrapper = mountHelp('workspace-review')
    await wrapper.setProps({ templateKey: 'amazon-us-v1' })
    await wrapper.find('button').trigger('click')
    await flushPromises()
    expect(wrapper.findAllComponents({ name: 'ElTourStep' })).toHaveLength(12)
    await wrapper.setProps({ templateKey: 'miaoshou-crossborder-v1' })
    expect(wrapper.findComponent({ name: 'ElTour' }).exists()).toBe(false)
    await wrapper.find('button').trigger('click')
    await flushPromises()
    expect(wrapper.findAllComponents({ name: 'ElTourStep' })).toHaveLength(11)
    wrapper.unmount()
  })
})
