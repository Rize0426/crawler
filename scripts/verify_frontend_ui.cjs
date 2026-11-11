/* Isolated browser fixtures never change production data or API clients. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { execFileSync } = require('node:child_process')
const { pathToFileURL } = require('node:url')

const root = path.resolve(__dirname, '..')
const frontend = path.join(root, 'frontend')
const output = path.join(root, '.review-artifacts', 'ui-refinement')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const copy = (value) => JSON.parse(JSON.stringify(value))
const field = (value = null) => ({ value, source: 'manual', source_file: null, confidence: 1, confirmed: true, warnings: [] })
const asset = { id: 'original', role: 'main', filename: 'product.jpg', path: '/storage/product.jpg', mime_type: 'image/jpeg', width: 600, height: 600, sha256: 'a'.repeat(64), sku_id: null, sku_labels: [], position: 0, processing_requirements: [], valid: true, warnings: [], public_url: null, public_verified: false, white_background: false, origin: 'upload', slot: null }
const products = Array.from({ length: 24 }, (_, index) => ({
  id: `product-${index + 1}`, batch_id: 'ui-preview', version: 1, status: 'draft',
  title: field(`3D打印创意桌面摆件 ${index + 1}`), spu: field(`SPU-${String(index + 1).padStart(3, '0')}`),
  core_keyword: field(), main_image_title: field('创意桌面摆件'), main_image_subtitle: field('桌面生活灵感'),
  material: field('PLA'), component_colors_source: 'manual', component_colors: ['白色'],
  category_id: field(), brand_id: field(), weight: field(1), product_length: field(80), product_width: field(65), product_height: field(75), size_template_id: field(), dangerous_goods_code: field(),
  listing: { english_title: field(), bullet_points: Array.from({ length: 5 }, () => field()), description: field(), search_terms: field(), raw_text: '', source_lines: {} },
  skus: Array.from({ length: 3 }, (_, n) => ({ id: `sku-${index}-${n}`, sku: field(`SKU-${index + 1}-${n + 1}`), sku_spec_name: field('颜色'), spec_1: field('白色'), spec_2: field(), spec_3: field(), price: field(19.99), stock: field(100), image: field(), spec_image: field(), upload_sku_image: false })),
  assets: index < 3 ? [copy(asset)] : [], conflicts: [], last_error: null, form_data: {}, created_at: '', updated_at: '', measurement_schema_version: 'mm-v1', generation_snapshot: {},
}))
const templates = [
  { key: 'douyin-miaoshou-v1', label: '抖音 · 妙手模板 v1', platform: 'douyin', marketplace: 'cn', language: 'zh-CN', title_min_length: 1, title_max_length: 150 },
  { key: 'amazon-us-v1', label: 'Amazon 美国站 · 当前模板', platform: 'amazon', marketplace: 'us', language: 'en-US', title_min_length: 30, title_max_length: 150 },
  { key: 'miaoshou-crossborder-v1', label: '跨境电商 · 妙手英文模板', platform: 'miaoshou', marketplace: 'global', language: 'en', title_min_length: 1, title_max_length: 150 },
]
const slots = ['00_product_main_plain', '00_product_main_text', '01_lifestyle_atmosphere', '02_detail_closeup', '03_features_function', '04_dimensions_specs']
const slotLabels = ['纯白商品主图', '图文商品主图', '生活方式', '细节特写', '卖点功能', '尺寸规格']
const summary = { id: 'ui-preview', name: '秋冬家居 · 商品物料第一批', status: 'draft', product_count: 24, sku_count: 72, template_key: 'douyin-miaoshou-v1', image_text_language: 'zh-CN', product_source: 'taobao' }
const batch = { ...summary, products }
const batches = [summary, ...['running', 'completed', 'completed_with_blockers', 'failed', 'queued', 'cancelled'].map((status, index) => ({ ...summary, id: `batch-${index + 2}`, name: ['桌面摆件 · 跨境系列', '收纳好物 · 九月上新', '生活方式 · 视觉素材补充', '新品采集 · 待修正', 'Amazon 英文商品物料', '家居装饰 · 长批次名称展示与截断验证'][index], status, product_count: 8 + index, sku_count: 18 + index * 3, template_key: index % 2 ? 'amazon-us-v1' : 'miaoshou-crossborder-v1', product_source: index % 2 ? 'amazon' : 'taobao' }))]
const file = (slot, kind = 'generated') => ({ id: `${kind}-${slot}`, kind, slot, filename: `${slot}.jpg`, mime_type: 'image/jpeg', url: `/api/v1/ui-test-images/${slot}.jpg`, public_url: null, public_verified: false })
const jobs = ['completed', 'generating', 'partial', 'failed', 'cancelled'].map((status, index) => ({
  id: `image-job-${index + 1}`, created_at: '2026-11-05T02:30:00Z', updated_at: '2026-11-05T03:00:00Z', status,
  product_source: index % 2 ? 'amazon' : 'taobao', image_text_language: 'zh-CN', product_title: '创意桌面摆件', product_name: ['桌面摆件 · 生活系列', '几何收纳盒', '创意商品主图', '家居新品 · 待重试', '场景素材'][index], product_info: '', upload_to_oss: false,
  stage_snapshot: { progress: status === 'generating' ? 45 : 100, current_image_slot: slots[2] }, result: { images_ok: status === 'completed' ? 6 : status === 'partial' ? 4 : 0, images: slots.map((slot, n) => ({ slot, ok: status === 'completed' || (status === 'partial' && n < 4), error: status === 'partial' && n >= 4 ? '图片服务连接超时，请重试此图片' : undefined })) },
  retry_count: 0, next_retry_at: null, error_code: status === 'failed' ? 'IMAGE_GENERATION_FAILED' : null, error_message: status === 'failed' ? '图片服务连接超时，请检查服务后重试' : null,
  files: [file('input', 'input'), ...(status === 'completed' ? slots : status === 'partial' ? slots.slice(0, 4) : []).map((slot) => file(slot))],
}))

async function attachFixtures(page, options = {}) {
  let list = copy(batches)
  let currentJobs = copy(jobs)
  const currentBatch = copy(batch)
  if (options.crossborder) {
    currentBatch.template_key = 'miaoshou-crossborder-v1'
    currentBatch.image_text_language = 'en'
  }
  if (options.amazon) {
    currentBatch.template_key = 'amazon-us-v1'
    currentBatch.image_text_language = 'en'
  }
  await page.route('**/api/v1/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const p = url.pathname
    if (p.includes('/ui-test-images/') || p.endsWith('/preview') && p.includes('/assets/')) {
      return route.fulfill({ contentType: 'image/jpeg', body: fs.readFileSync(path.join(root, 'resources', 'initial-samples', '图片1.jpg')) })
    }
    if (p.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: ': ready\n\n' })
    if (p.endsWith('/retranslate')) {
      if (options.translationGate) await options.translationGate()
      if (options.translationFailure) return route.fulfill({ status: 503, json: { detail: '翻译服务暂不可用' } })
      const translated = { ...request.postDataJSON().draft, version: 2, title: field('Creative Desktop Ornament') }
      currentBatch.products[0] = translated
      return route.fulfill({ json: translated })
    }
    if (p === '/api/v1/product-pricing') return route.fulfill({ json: {
      currency: 'CNY', mode: 'crossborder', target_margin: '84.00', exchange_rate: '6.6644',
      volume_cm3: '390.00', production_cost: '2.06', production_cost_display: '2.06',
      raw_price: '12.88', rounded_price: '12.88', final_price: '12.99', usd_price: '1.95', actual_margin: '84.13',
    } })
    if (options.error && p === '/api/v1/batches') return route.fulfill({ status: 503, json: { detail: 'UI test: API temporarily unavailable' } })
    if (options.empty && p === '/api/v1/batches') return route.fulfill({ json: [] })
    if (p === '/api/v1/batches') {
      if (request.method() === 'POST') {
        const created = { ...summary, ...request.postDataJSON(), id: 'created-batch', product_count: 0, sku_count: 0 }
        list.push(created)
        return route.fulfill({ json: created })
      }
      return route.fulfill({ json: list })
    }
    if (request.method() === 'DELETE' && p.includes('/batches/')) {
      list = list.filter((item) => item.id !== p.split('/').pop())
      return route.fulfill({ json: { message: 'Deleted' } })
    }
    if (p === '/api/v1/platform-templates') return route.fulfill({ json: templates })
    if (p === '/api/v1/single-image-jobs') {
      if (request.method() === 'POST') return route.fulfill({ json: jobs[1] })
      return route.fulfill({ json: currentJobs })
    }
    if (p.includes('/single-image-jobs/')) {
      if (request.method() === 'DELETE') {
        currentJobs = currentJobs.filter((item) => item.id !== p.split('/').pop())
        return route.fulfill({ json: { message: 'Deleted' } })
      }
      return route.fulfill({ json: currentJobs.find((item) => p.endsWith(item.id)) || jobs[1] })
    }
    if (p.endsWith('/imports')) return route.fulfill({ json: [
      { id: 'import-1', status: 'completed', kind: 'product_processing', filename: '商品参考素材.jpg', summary: { image_count: 3, detected_fields: ['title', 'material'], missing_fields: options.cleanImports ? [] : ['商品重量'] }, created_at: '2026-11-05T02:30:00Z', updated_at: '2026-11-05T03:00:00Z' },
    ] })
    if (p.endsWith('/generated-images')) return route.fulfill({ json: { products: [{ product_id: 'product-1', expected_count: 6, strategy_version: 'miaoshou-six-v1', slots: slots.map((slot, n) => ({ slot, order: n, label: slotLabels[n], usage: slotLabels[n], width: 1024, height: 1024, task_status: 'succeeded' })), images: slots.map((slot, n) => ({ id: `result-${n}`, product_id: 'product-1', slot, filename: `${slot}.jpg`, preview_url: file(slot).url, download_url: file(slot).url, copy_url: file(slot).url, address_type: 'local', status: 'generated', order: n })) }] } })
    if (p.endsWith('/blockers')) return route.fulfill({ json: [{ id: 'blocker-1', product_id: 'product-2', code: 'MISSING_REQUIRED', message: '商品重量尚未填写，请返回批次审核补充。' }] })
    if (p.endsWith('/artifacts')) return route.fulfill({ json: [{ id: 'artifact-1', product_id: null, filename: '商品物料数据包.xlsx', kind: 'batch_full_draft' }] })
    if (p.endsWith('/xiaohongshu-export')) return route.fulfill({ json: { status: 'pending', ready_count: 0, packages: [], issues: [], settings: { brand: '奇思', category: '家居饰品 > 摆件类', freight_template: '运费模板', logistics_plan: '物流方案', size: 'XL', return_policy: '支持', weight_grams: 1000 } } })
    if (p.includes('/batches/')) return route.fulfill({ json: p.endsWith('created-batch') ? { ...currentBatch, id: 'created-batch', products: [], sku_count: 0 } : currentBatch })
    if (request.method() === 'PATCH' && p.includes('/products/')) return route.fulfill({ json: request.postDataJSON().draft })
    throw new Error(`Unhandled test fixture: ${request.method()} ${p}`)
  })
}

async function layoutCheck(page, label, width, height) {
  await page.waitForTimeout(220)
  const metrics = await page.evaluate(() => {
    const rect = (element) => {
      const box = element.getBoundingClientRect()
      return { x: box.x, y: box.y, width: box.width, height: box.height, bottom: box.bottom }
    }
    const editor = document.querySelector('.review-layout > .editor')
    return { documentWidth: document.documentElement.scrollWidth, documentHeight: document.documentElement.scrollHeight,
      editor: editor && editor.getBoundingClientRect().height > 0 ? rect(editor) : null,
      brokenImages: [...document.images].filter((img) => img.complete && img.naturalWidth === 0).map((img) => img.src),
      overlappingActions: [...document.querySelectorAll('.page-header .el-button')].some((button) => {
        const r = rect(button)
        return r.x < 0 || r.x + r.width > innerWidth + 1
      }) }
  })
  assert.ok(metrics.documentWidth <= width + 1, `${label} ${width}: horizontal overflow ${JSON.stringify(metrics)}`)
  assert.equal(metrics.overlappingActions, false, `${label} ${width}: actions overflow`)
  assert.deepEqual(metrics.brokenImages, [], `${label}: broken images`)
  if (metrics.editor) {
    assert.ok(metrics.editor.height > 80, `${label} ${width}: editor too short ${JSON.stringify(metrics)}`)
    assert.ok(metrics.editor.bottom <= height + 1, `${label}: editor below viewport`)
    assert.ok(metrics.documentHeight <= height + 1, `${label}: unintended workspace page scroll`)
  }
  return metrics
}

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const baseline = path.join(output, 'baseline')
  fs.mkdirSync(baseline, { recursive: true })
  fs.cpSync(path.join(frontend, 'src'), path.join(baseline, 'src'), { recursive: true })
  for (const name of ['package.json', 'index.html', 'vite.config.ts', 'tsconfig.json']) fs.copyFileSync(path.join(frontend, name), path.join(baseline, name))
  for (const name of ['App.vue', 'main.ts', 'styles.css', 'components/PageHeader.vue', 'components/StatCard.vue', ...['BatchListView', 'BatchWorkspaceView', 'SingleImageHomeView', 'SingleImageGenerationView'].map((name) => `views/${name}.vue`)]) {
    fs.writeFileSync(path.join(baseline, 'src', name), execFileSync('git', ['show', `HEAD:frontend/src/${name}`], { cwd: root }))
  }
  if (!fs.existsSync(path.join(baseline, 'node_modules'))) fs.symlinkSync(path.join(frontend, 'node_modules'), path.join(baseline, 'node_modules'), 'junction')
  const { createServer } = await import(pathToFileURL(path.join(frontend, 'node_modules', 'vite', 'dist', 'node', 'index.js')).href)
  const servers = []
  const browser = await chromium.launch({ headless: true })
  const results = []
  const errors = []
  const warnings = []
  const workspaceComparison = {}
  try {
    for (const [name, directory, port] of [['before', baseline, 5187], ['after', frontend, 5188]]) {
      const server = await createServer({ root: directory, configFile: path.join(directory, 'vite.config.ts'), server: { host: '127.0.0.1', port, strictPort: true } })
      await server.listen()
      servers.push(server)
      const context = await browser.newContext()
      const page = await context.newPage()
      page.setDefaultNavigationTimeout(90000)
      page.on('pageerror', (error) => errors.push(`${name}: ${error.message}`))
      page.on('console', (message) => { if (message.type() === 'warning') warnings.push(`${name}: ${message.text()}`) })
      await attachFixtures(page)
      const base = `http://127.0.0.1:${port}`
      for (const [width, height] of name === 'before' ? [[1600, 900], [390, 844]] : [[1920, 1080], [1600, 900], [1366, 768], [1024, 768], [768, 1024], [390, 844], [320, 568], [1440, 600]]) {
        await page.setViewportSize({ width, height })
        for (const [label, url, anchor] of [
          ['batches', '/', '.batch-table .el-table__row'],
          ['images', '/single-image', '.single-image-history-table .el-table__row'],
          ['studio', '/single-image/new', '.generation-controls'],
          ['image-results', '/single-image/jobs/image-job-3', '.single-results'],
          ['workspace', '/batches/ui-preview', '.product-item'],
        ]) {
          await page.goto(base + url)
          await page.locator(anchor).first().waitFor()
          if (name === 'after') results.push({ page: label, width, height, ...await layoutCheck(page, label, width, height) })
          if ([1600, 390].includes(width)) await page.screenshot({ path: path.join(output, `${name}-${label}-${width}.png`), fullPage: true })
          if (label === 'workspace') {
            await page.getByRole('tab', { name: '执行进度' }).click()
            await page.locator('.progress-summary').waitFor()
            if (name === 'after') await layoutCheck(page, 'progress', width, height)
            await page.getByRole('tab', { name: '结果中心' }).click()
            await page.locator('.generated-product-grid').waitFor()
            if (name === 'after') await layoutCheck(page, 'batch-results', width, height)
            if ([1600, 390].includes(width)) await page.screenshot({ path: path.join(output, `${name}-batch-results-${width}.png`), fullPage: true })
          }
        }
      }
      const cleanPage = await context.newPage()
      cleanPage.setDefaultNavigationTimeout(90000)
      await attachFixtures(cleanPage, { cleanImports: true })
      workspaceComparison[name] = []
      for (const [width, height] of [[1600, 900], [1366, 768]]) {
        await cleanPage.setViewportSize({ width, height })
        await cleanPage.goto(base + '/batches/ui-preview')
        await cleanPage.locator('.product-item').first().waitFor()
        await cleanPage.locator('.import-monitor-summary').waitFor()
        const layout = await layoutCheck(cleanPage, 'clean-workspace', width, height)
        const typography = await cleanPage.evaluate(() => ({
          label: parseFloat(getComputedStyle(document.querySelector('.el-form-item__label')).fontSize),
          input: parseFloat(getComputedStyle(document.querySelector('.el-input__inner')).fontSize),
          body: parseFloat(getComputedStyle(document.body).fontSize),
          importHeight: document.querySelector('.import-monitor').getBoundingClientRect().height,
        }))
        workspaceComparison[name].push({ width, height, ...layout, ...typography })
        if (name === 'after') {
          assert.ok(typography.label >= 14 && typography.input >= 14, 'Form text must be at least 14px')
          assert.ok(typography.importHeight <= 40, 'Finished imports must remain compact')
          assert.ok(layout.editor.height >= height * .65, 'Desktop form must occupy at least 65% of viewport')
          assert.ok(layout.editor.height >= workspaceComparison.before.find((item) => item.width === width).editor.height + 60, 'Form must gain at least 60px')
        }
        await cleanPage.screenshot({ path: path.join(output, `${name}-workspace-clean-${width}.png`), fullPage: true })
      }
      if (name === 'after') {
        await cleanPage.getByRole('button', { name: '展开已结束 1 项' }).click()
        await cleanPage.locator('.import-job').waitFor()
        await cleanPage.getByRole('button', { name: '收起已结束' }).click()
        assert.equal(await cleanPage.locator('.import-job').isVisible(), false)
      }
      await cleanPage.close()
      if (name === 'after') {
        const translationPage = await context.newPage()
        let releaseTranslation
        const translationOptions = { crossborder: true, cleanImports: true, translationGate: () => new Promise((resolve) => { releaseTranslation = resolve }) }
        await attachFixtures(translationPage, translationOptions)
        for (const [width, height] of [[1600, 900], [1366, 768], [390, 844], [320, 568]]) {
          await translationPage.setViewportSize({ width, height })
          await translationPage.goto(base + '/batches/ui-preview')
          const translate = translationPage.getByRole('button', { name: '重新翻译', exact: true })
          await translate.waitFor()
          await layoutCheck(translationPage, 'crossborder-workspace', width, height)
          const headerLayout = await translationPage.locator('.product-form-heading').evaluate((header) => {
            const title = header.querySelector('h2').getBoundingClientRect()
            const button = header.querySelector('button').getBoundingClientRect()
            return { overlap: title.left < button.right && title.right > button.left && title.top < button.bottom && title.bottom > button.top }
          })
          assert.equal(headerLayout.overlap, false, 'Retranslation button overlaps the form title')
          await translationPage.screenshot({ path: path.join(output, `after-crossborder-${width}.png`), fullPage: true })
        }
        const translate = translationPage.getByRole('button', { name: '重新翻译', exact: true })
        const titleInput = translationPage.locator('.el-form-item').filter({ has: translationPage.getByText('英文商品标题', { exact: true }) }).locator('input').first()
        await titleInput.fill('修改后的中文标题')
        await translate.click()
        await translationPage.locator('.product-form-heading button.is-loading').waitFor()
        assert.equal(await titleInput.isDisabled(), true)
        assert.equal(await translationPage.getByRole('button', { name: '保存草稿', exact: true }).isDisabled(), true)
        releaseTranslation()
        await translationPage.getByText('英文文案已更新', { exact: true }).waitFor()
        assert.equal(await titleInput.inputValue(), 'Creative Desktop Ornament')
        translationOptions.translationGate = null
        translationOptions.translationFailure = true
        await translate.click()
        await translationPage.getByText('翻译服务暂不可用', { exact: true }).first().waitFor()
        assert.equal(await titleInput.inputValue(), 'Creative Desktop Ornament')
        assert.equal(await translate.isEnabled(), true)
        await translationPage.close()
        await page.setViewportSize({ width: 1366, height: 768 })
        await page.goto(base)
        await page.locator('.batch-table .el-table__row').first().waitFor()
        await page.getByRole('button', { name: '收起导航', exact: true }).click()
        assert.equal(await page.locator('.sidebar').evaluate((element) => element.getBoundingClientRect().width), 64)
        await page.getByRole('button', { name: '展开导航', exact: true }).click()
        assert.equal(await page.locator('.sidebar').evaluate((element) => element.getBoundingClientRect().width), 216)
        const initialRows = await page.locator('.batch-table .el-table__row').count()
        await page.getByRole('button', { name: '删除批次', exact: true }).first().click()
        await page.getByRole('button', { name: '取消', exact: true }).click()
        assert.equal(await page.locator('.batch-table .el-table__row').count(), initialRows)
        await page.getByRole('button', { name: '删除批次', exact: true }).last().click()
        await page.getByRole('button', { name: '删除', exact: true }).click()
        await page.waitForFunction((count) => document.querySelectorAll('.batch-table .el-table__row').length === count - 1, initialRows)
        await page.getByRole('button', { name: '新建批次', exact: true }).click()
        await page.getByPlaceholder('例如：秋冬家居 · 第一期').fill('UI isolated test')
        await page.getByRole('button', { name: '创建', exact: true }).click()
        await page.waitForURL('**/batches/created-batch')
        await page.goto(base + '/single-image/new')
        await page.locator('input[type=file]').setInputFiles(path.join(root, 'resources', 'initial-samples', '图片1.jpg'))
        await page.locator('.upload-surface img').waitFor()
        await page.getByRole('button', { name: '开始生成', exact: true }).click()
        await page.waitForURL('**/single-image/jobs/image-job-2')
        await page.locator('.single-results .result-item').first().waitFor()
        assert.equal(await page.locator('.single-results .result-item').count(), 6)
        for (const state of ['empty', 'error']) {
          const statePage = await context.newPage()
          await attachFixtures(statePage, { [state]: true })
          await statePage.goto(base)
          if (state === 'error') await statePage.getByText('UI test: API temporarily unavailable').waitFor({ timeout: 20000 })
          else await statePage.getByText('创建你的第一个生产批次').waitFor()
          await statePage.screenshot({ path: path.join(output, `after-${state}.png`), fullPage: true })
          await statePage.close()
        }
        results.push({ interactions: ['collapse/expand navigation', 'cancel deletion', 'confirm deletion', 'create batch', 'upload preview', 'submit image job', 'six result slots', 'empty state', 'API error detail', 'finished import expansion', 'retranslation loading locks', 'retranslation success', 'retranslation failure preserves text'] })
      }
      await context.close()
    }
    assert.deepEqual(errors, [], 'Browser JavaScript errors')
    const afterWarnings = [...new Set(warnings.filter((message) => message.startsWith('after:')))]
    assert.deepEqual(afterWarnings, [], 'New frontend console warnings')
    fs.writeFileSync(path.join(output, 'results.json'), JSON.stringify({ testedWith: 'isolated Playwright route fixtures; no live backend writes', results, workspaceComparison, errors, warnings: [...new Set(warnings)] }, null, 2))
    console.log(JSON.stringify({ success: true, layoutChecks: results.length - 1, workspaceComparison, interactions: results.at(-1), errors, afterWarnings, output }, null, 2))
  } finally {
    await browser.close()
    await Promise.all(servers.map((server) => server.close()))
  }
}
module.exports = { attachFixtures }
if (require.main === module) main().catch((error) => { console.error(error); process.exitCode = 1 })
