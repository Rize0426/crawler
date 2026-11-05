// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { flushPromises, shallowMount } from '@vue/test-utils'
import WorkspaceHelp from './WorkspaceHelp.vue'

const mountHelp = (context: 'workspace' | 'batch-home' | 'batch-create' | 'single-home' | 'single-create' | 'single-job') => shallowMount(WorkspaceHelp, {
  props: { context },
  global: { stubs: {
    ElButton: { template: '<button><slot /></button>' },
    ElDialog: { props: ['modelValue', 'title'], template: '<article v-if="modelValue"><h1>{{ title }}</h1><slot /><slot name="footer" /></article>' },
    ElTour: { name: 'ElTour', props: ['modelValue'], template: '<div><slot /></div>' },
    ElTourStep: { name: 'ElTourStep', props: ['title', 'description'], template: '<span />' },
  } },
})

describe('contextual tutorials', () => {
  it.each(['batch-home', 'batch-create', 'single-home', 'single-create', 'single-job'] as const)(
    'offers readable documentation and a safe guided tour in %s before any submission', async (context) => {
      const wrapper = mountHelp(context)
      await wrapper.findAll('button')[0].trigger('click')
      expect(wrapper.find('article h1').text()).toContain(context.startsWith('single') ? '单图生图' : '批次任务')
      expect(wrapper.findAll('.help-step-list > li').length).toBeGreaterThan(2)
      expect(wrapper.find('.help-step-result').text()).toContain('完成标志')
      await wrapper.findAll('button').find(button => button.text() === '大字阅读')!.trigger('click')
      expect(wrapper.find('.workspace-help-content').classes()).toContain('help-large-text')
      await wrapper.findAll('button')[1].trigger('click')
      await flushPromises()
      expect(wrapper.findComponent({ name: 'ElTour' }).props('modelValue')).toBe(true)
      expect(wrapper.emitted('start')).toHaveLength(1)
      wrapper.unmount()
    },
  )

  it('retains the seven-step task tour and documents unified saving and image import', async () => {
    const wrapper = mountHelp('workspace')
    expect(wrapper.findAllComponents({ name: 'ElTourStep' })).toHaveLength(7)
    await wrapper.findAll('button')[0].trigger('click')
    expect(wrapper.find('article').text()).toContain('每张图片创建一个商品')
    expect(wrapper.find('article').text()).toContain('统一保存所有修改过的商品')
    expect(wrapper.find('article').text()).not.toContain('切换商品前先保存')
    wrapper.unmount()
  })
})
