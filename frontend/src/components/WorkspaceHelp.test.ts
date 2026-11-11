// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import WorkspaceHelp from './WorkspaceHelp.vue'
import { tutorialSteps, type HelpContext } from '../utils/helpContent'

const contexts: HelpContext[] = ['workspace', 'batch-home', 'batch-create', 'single-home', 'single-create', 'single-job']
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
    expect(wrapper.findAllComponents({ name: 'ElTourStep' })).toHaveLength(context === 'workspace' ? 9 : 3)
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
})
