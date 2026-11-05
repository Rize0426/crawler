// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { h } from 'vue'
import { Boxes } from 'lucide-vue-next'
import PageHeader from './PageHeader.vue'
import StatCard from './StatCard.vue'
import StatusBadge from './StatusBadge.vue'
import EmptyState from './EmptyState.vue'
import { statusTone } from '../utils/statusTone'

describe('workspace design components', () => {
  it('keeps page actions interactive and exposes metadata slots', async () => {
    const clicked = vi.fn()
    const wrapper = mount(PageHeader, {
      props: { title: 'Batch', eyebrow: 'PRODUCTION', compact: true },
      slots: { leading: '<a href="/">Back</a>', description: '<p>SKU metadata</p>', default: () => h('button', { onClick: clicked }, 'Save') },
    })
    expect(wrapper.find('h1').text()).toBe('Batch')
    expect(wrapper.find('.page-header').classes()).toContain('compact')
    expect(wrapper.find('.title-row').text()).toContain('SKU metadata')
    await wrapper.find('.header-actions button').trigger('click')
    expect(clicked).toHaveBeenCalledOnce()
    wrapper.unmount()
  })

  it('does not invent counts while statistics are loading', () => {
    const wrapper = mount(StatCard, { props: { label: 'Batches', value: 0, icon: Boxes, loading: true } })
    expect(wrapper.attributes('aria-busy')).toBe('true')
    expect(wrapper.find('strong').text()).toBe('—')
    wrapper.unmount()
  })

  it('renders real counts, including zero', () => {
    const wrapper = mount(StatCard, { props: { label: 'SKU', value: 0, icon: Boxes } })
    expect(wrapper.find('strong').text()).toBe('0')
    wrapper.unmount()
  })

  it.each([
    ['completed', 'success'], ['failed', 'danger'], ['completed_with_blockers', 'warning'],
    ['partial', 'warning'], ['waiting_rate_limit', 'warning'], ['review_pending', 'warning'],
    ['running', 'active'], ['generating', 'active'], ['draft', 'neutral'],
    ['cancelled', 'neutral'], ['queued', 'neutral'], ['ready', 'neutral'], ['new_backend_state', 'neutral'],
  ])('maps %s without changing the underlying status', (status, tone) => {
    expect(statusTone(status)).toBe(tone)
    const wrapper = mount(StatusBadge, { props: { status, label: 'Stage label' } })
    expect(wrapper.classes()).toContain(`status-${tone}`)
    expect(wrapper.text()).toBe('Stage label')
    wrapper.unmount()
  })

  it('keeps empty-state actions available', async () => {
    const wrapper = mount(EmptyState, { props: { title: 'No batches', icon: Boxes }, slots: { default: '<button>Create</button>' } })
    expect(wrapper.text()).toContain('No batches')
    expect(wrapper.find('button').exists()).toBe(true)
    wrapper.unmount()
  })
})
