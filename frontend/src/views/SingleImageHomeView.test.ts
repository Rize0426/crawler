// 以源码契约锁定历史首页的列表、删除和新建任务导航。
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const source = readFileSync(new URL('./SingleImageHomeView.vue', import.meta.url), 'utf8')
const generationSource = readFileSync(new URL('./SingleImageGenerationView.vue', import.meta.url), 'utf8')
const routerSource = readFileSync(new URL('../router.ts', import.meta.url), 'utf8')
const clientSource = readFileSync(new URL('../api/client.ts', import.meta.url), 'utf8')

describe('单图生图首页', () => {
  it('加载历史任务并提供删除操作', () => {
    expect(source).toContain('api.listSingleImageJobs(pageSize + 1, append ? jobs.value.length : 0)')
    expect(source).toContain('loadJobs(true)')
    expect(source).toContain('api.deleteSingleImageJob(job.id)')
    expect(source).toContain('删除生图任务')
    expect(source).toContain(':disabled="!terminalStatuses.has(scope.row.status)"')
    expect(clientSource).toContain('listSingleImageJobs: (limit = 50, offset = 0)')
    expect(clientSource).toContain("method: 'DELETE'")
  })

  it('从首页新建或打开指定历史任务', () => {
    expect(source).toContain("name: 'single-image-new'")
    expect(source).toContain("name: 'single-image-job', params: { jobId: job.id }")
    expect(routerSource).toContain("path: '/single-image/new'")
    expect(routerSource).toContain("path: '/single-image/jobs/:jobId'")
  })

  it('任务页仅保留返回首页入口', () => {
    expect(generationSource).toContain('返回首页')
    expect(generationSource).not.toContain('>新建任务</el-button>')
  })
})
