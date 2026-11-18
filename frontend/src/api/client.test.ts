import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from './client'

afterEach(() => vi.unstubAllGlobals())

describe('API error messages', () => {
  it('sends explicit bounded pagination for history lists', async () => {
    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => [] })
    vi.stubGlobal('fetch', fetch)
    await api.listSingleImageJobs(51, 50)
    await api.listBatches(51, 100)
    expect(fetch).toHaveBeenNthCalledWith(1, '/api/v1/single-image-jobs?limit=51&offset=50', undefined)
    expect(fetch).toHaveBeenNthCalledWith(2, '/api/v1/batches?limit=51&offset=100', undefined)
  })
  it('sends Xiaohongshu settings as JSON accepted by the API', async () => {
    const settings = { brand: '', category: '', freight_template: '', logistics_plan: '',
      size: 'XL', return_policy: '', weight_grams: 1000 }
    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => settings })
    vi.stubGlobal('fetch', fetch)
    await api.saveXiaohongshuSettings('batch', settings)
    expect(fetch).toHaveBeenCalledWith('/api/v1/batches/batch/xiaohongshu-export', {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(settings),
    })
  })
  it('keeps the conflict payload for recovery without displaying the server draft', async () => {
    const body = { detail: { code: 'VERSION_CONFLICT', server_version: 5, server_draft: { title: 'private draft' } } }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 409, json: async () => body }))
    const error = await api.getBatch('batch').catch((cause: Error & { status: number; body: unknown }) => cause)
    expect(error).toBeInstanceOf(Error)
    expect((error as Error).message).toContain('另一台电脑或页面更新')
    expect((error as Error).message).not.toContain('private draft')
    expect(error).toMatchObject({ status: 409, body })
  })

  it.each([
    { detail: '批次执行期间不能修改输入', expected: '批次执行期间不能修改输入' },
    { detail: [{ msg: '输入数据有误', loc: ['body', 'version'] }], expected: '输入数据有误' },
    { detail: [{ message: '库存不能为空', field: 'skus.0.stock' }], expected: '库存不能为空' },
    { detail: { message: '服务繁忙' }, expected: '服务繁忙' },
    { detail: { unexpected: { huge: 'internal data' } }, expected: '请求失败（HTTP 422）' },
  ])('shows readable error details: $expected', async ({ detail, expected }) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 422, json: async () => ({ detail }) }))
    await expect(api.getBatch('batch')).rejects.toThrow(expected)
  })
})
