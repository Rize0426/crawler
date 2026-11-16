/* Isolated fixtures verify validation and multi-client recovery without production writes. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const root = path.resolve(__dirname, '..')
const output = path.join(root, '.review-artifacts', 'run-validation')
const base = process.env.WORKSPACE_PREVIEW_URL || 'http://127.0.0.1:5191'
const templates = [
  { key: 'amazon-us-v1', label: 'Amazon 美国站表单', title_min_length: 30, title_max_length: 150 },
  { key: 'douyin-miaoshou-v1', label: '妙手国内模板', title_min_length: 1, title_max_length: 150 },
  { key: 'miaoshou-crossborder-v1', label: '妙手跨境模板', title_min_length: 1, title_max_length: 150 },
]
const copy = value => JSON.parse(JSON.stringify(value))
const field = (value = null) => ({ value, source: 'manual', confirmed: true, confidence: 1, warnings: [], source_file: null })
const issue = (field, code, message, level = 'error') => ({ product_id: 'product-2', field, code, message, level })
function product(index) {
  return {
    id: `product-${index}`, batch_id: 'validation-preview', version: 1, status: 'draft',
    title: field(`3D Printed Desktop Organizer With Compartments ${index}`), spu: field(`SPU-${index}`),
    core_keyword: field(), main_image_title: field('Desktop Organizer'), main_image_subtitle: field('Creative Desk Toy'),
    material: field('PLA'), category_id: field('123'), brand_id: field('0'), weight: field(1),
    product_length: field(80), product_width: field(60), product_height: field(75),
    component_colors: ['White'], component_colors_source: 'manual', size_template_id: field(), dangerous_goods_code: field(),
    listing: { english_title: field('3D Printed Desktop Organizer With Compartments'),
      bullet_points: Array.from({ length: 5 }, () => field()), description: field(), search_terms: field(), raw_text: '', source_lines: {} },
    skus: [{ id: `sku-${index}`, sku: field(`SKU-${index}`), sku_spec_name: field('Color'), spec_1: field('color:White'),
      spec_2: field(), spec_3: field(), price: field(22), stock: field(100), image: field(), spec_image: field(), upload_sku_image: false }],
    assets: [{ id: `source-${index}`, role: 'detail', filename: 'original.jpg', path: '/storage/original.jpg',
      width: 600, height: 600, mime_type: 'image/jpeg', valid: true, origin: 'product_processing', sha256: 'a'.repeat(64),
      sku_id: null, sku_labels: [], position: 0, warnings: [], processing_requirements: [], slot: null }],
    conflicts: [], last_error: null, form_data: {}, stage_snapshot: {}, generation_snapshot: {},
  }
}
function fixture(template) {
  const amazon = template.key === 'amazon-us-v1'
  const domestic = template.key === 'douyin-miaoshou-v1'
  const batch = { id: 'validation-preview', name: '运行校验与多端提交验证', status: 'draft',
    template_key: template.key, image_text_language: domestic ? 'zh-CN' : 'en', product_source: 'amazon',
    products: [product(1), product(2)], product_count: 2, sku_count: 2 }
  if (domestic) for (const draft of batch.products) {
    draft.title.value = '3D打印桌面收纳盒'
    draft.main_image_title.value = '桌面收纳盒'
    draft.main_image_subtitle.value = '分格收纳'
  }
  batch.products[1].main_image_title = {
    ...field(amazon ? null : batch.products[1].main_image_title.value), source: 'vision', confirmed: false,
  }
  batch.products[1].title.source = 'vision'
  batch.products[1].title.confirmed = false
  batch.products[1].skus[0].stock.value = null
  batch.products[1].form_data._processing_extraction = {
    title_verification: { status: 'uncertain', source_sha256: 'a'.repeat(64), reason: '原图文字未完成自动核验，请人工确认。' },
    title_block: { text: 'Desktop Organizer' },
  }
  const requests = []
  const validations = () => {
    const draft = batch.products[1]
    const issues = []
    const fields = amazon ? [draft.title] : [draft.title, draft.main_image_title]
    if (!fields.every(field => field.value && field.confirmed)) {
      issues.push(issue(amazon ? 'title' : 'main_image_title', 'TITLE_SOURCE_REVIEW_REQUIRED',
        `商品名称原图文字核验未通过，请确认${amazon ? '商品标题' : '商品标题和主标题'}`))
    }
    if (draft.skus[0].stock.value === null) issues.push(issue('skus.0.stock', 'REQUIRED_FIELD', '第 1 个变体的库存不能为空'))
    issues.push(issue('title', 'PREPARATION_PUBLICATION_PENDING', '发布文案待更新，确认运行后自动更新', 'warning'))
    return { valid: issues.every(item => item.level !== 'error'), issues, product_count: 2, sku_count: 2, import_ready_count: 0 }
  }
  async function routeApi(route) {
    const request = route.request()
    const endpoint = new URL(request.url()).pathname
    requests.push([request.method(), endpoint])
    if (endpoint.includes('/assets/') && endpoint.endsWith('/preview')) return route.fulfill({
      contentType: 'image/jpeg', body: fs.readFileSync(path.join(root, 'resources/initial-samples/图片1.jpg')),
    })
    if (endpoint.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: ': ready\n\n' })
    if (endpoint.endsWith('/platform-templates')) return route.fulfill({ json: templates })
    if (endpoint.endsWith('/xiaohongshu-export')) return route.fulfill({ json: {
      status: 'pending', ready_count: 0, packages: [], issues: [], settings: {
        brand: 'Test Brand', category: 'Test Category', freight_template: 'Test Freight',
        logistics_plan: 'Test Logistics', return_policy: '支持', size: 'XL', weight_grams: 1000,
      },
    } })
    if (endpoint.endsWith('/imports')) return route.fulfill({ json: Array.from({ length: 12 }, (_, index) => ({
      id: `import-${index}`, filename: `商品资料-${index + 1}.png`, status: 'completed', kind: 'product_processing',
      summary: { image_count: 2, missing_fields: ['库存'], vision: { warnings: ['文字待核对'] } },
    })) })
    if (endpoint.endsWith('/generated-images')) return route.fulfill({ json: { products: [] } })
    if (endpoint.endsWith('/artifacts') || endpoint.endsWith('/blockers')) return route.fulfill({ json: [] })
    if (endpoint.endsWith('/validate')) return route.fulfill({ json: validations() })
    if (endpoint.endsWith('/confirm')) return route.fulfill({ json: batch.products.find(item => endpoint.includes(item.id)) })
    if (endpoint.endsWith('/run')) return route.fulfill({ json: { message: 'Queued' } })
    if (request.method() === 'PATCH') {
      const { draft, version } = request.postDataJSON()
      const index = batch.products.findIndex(item => item.id === draft.id)
      if (version !== batch.products[index].version) return route.fulfill({ status: 409, json: { detail: {
        code: 'VERSION_CONFLICT', server_version: batch.products[index].version, server_draft: batch.products[index],
      } } })
      batch.products[index] = { ...draft, version: version + 1 }
      return route.fulfill({ json: copy(batch.products[index]) })
    }
    if (endpoint === '/api/v1/batches/validation-preview') return route.fulfill({ json: copy(batch) })
    throw new Error(`Unexpected fixture request: ${request.method()} ${endpoint}`)
  }
  return { batch, requests, routeApi }
}
async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  try {
    const scenarios = templates.flatMap(template => [[1440, 900], [390, 844], [320, 568]]
      .map(([width, height]) => ({ template, width, height })))
    for (const { template, width, height } of scenarios) {
      const page = await browser.newPage({ viewport: { width, height } })
      page.on('pageerror', error => errors.push(error.message))
      const state = fixture(template)
      await page.route('**/api/v1/**', state.routeApi)
      await page.goto(`${base}/batches/validation-preview`)
      await page.locator('.product-item').first().waitFor()
      await page.locator('.import-monitor-actions button').first().click()
      await page.locator('.review-overview').evaluate(element => { element.scrollTop = element.scrollHeight })
      await page.locator('.editor').evaluate(element => { element.scrollTop = element.scrollHeight })
      await page.locator('#workspace-run').click()
      const dialog = page.getByRole('dialog', { name: '运行前请先处理以下问题' })
      await dialog.waitFor()
      assert.match(await dialog.innerText(), /还有 2 个运行阻塞项/)
      assert.match(await dialog.innerText(), /运行提醒 · 1 项/)
      await page.screenshot({ path: path.join(output, `${template.key}-checklist-${width}.png`), fullPage: true, animations: 'disabled' })
      await dialog.getByRole('button', { name: '去处理', exact: true }).click()
      const stock = page.locator('[data-validation-field="skus.0.stock"] input')
      await page.waitForFunction(() => document.activeElement?.closest('[data-validation-field]')?.getAttribute('data-validation-field') === 'skus.0.stock')
      assert.match(await page.locator('.product-item.active').getAttribute('title'), /SPU-2/)
      const bounds = await stock.boundingBox()
      await page.screenshot({ path: path.join(output, `${template.key}-field-location-${width}.png`), fullPage: true, animations: 'disabled' })
      assert.ok(bounds.y > 0 && bounds.y + bounds.height <= height, `Stock input must be visible at ${width}: ${JSON.stringify(bounds)}`)
      await page.locator('.review-overview').evaluate(element => { element.scrollTop = element.scrollHeight })
      await page.locator('.editor').evaluate(element => { element.scrollTop = element.scrollHeight })
      assert.ok(await page.locator('.run-validation-summary').isVisible())
      await page.locator('.run-validation-summary button').click()
      await dialog.getByRole('button', { name: '去核对名称', exact: true }).click()
      await page.locator('.title-source-review.validation-target').waitFor()
      const amazon = template.key === 'amazon-us-v1'
      assert.equal(await page.getByLabel('核对主标题', { exact: true }).count(), amazon ? 0 : 1)
      if (amazon) assert.ok(!(await page.locator('.title-source-review').innerText()).includes('主标题'))
      else assert.match(await page.locator('.title-source-review').innerText(), /下方两项/)
      await page.getByLabel('核对商品标题', { exact: true }).scrollIntoViewIfNeeded()
      await page.screenshot({ path: path.join(output, `${template.key}-title-form-${width}.png`), fullPage: true, animations: 'disabled' })
      await page.getByRole('button', { name: '确认以上名称并保存', exact: true }).click()
      await page.waitForFunction(() => document.querySelector('.run-validation-summary')?.textContent.includes('还有 1 个运行阻塞项'))
      assert.equal(state.batch.products[1].title.confirmed, true)
      assert.equal(state.batch.products[1].main_image_title.confirmed, !amazon)
      if (amazon) assert.equal(state.batch.products[1].main_image_title.value, null)
      await page.screenshot({ path: path.join(output, `${template.key}-title-review-${width}.png`), fullPage: true, animations: 'disabled' })
      await page.locator('.run-validation-summary button').click()
      await dialog.getByRole('button', { name: '去处理', exact: true }).click()
      await stock.fill('100')
      await page.locator('#workspace-save').click()
      await page.waitForFunction(() => document.querySelector('.run-validation-summary')?.textContent.includes('没有运行阻塞项'))
      await page.locator('#workspace-run').click()
      await page.waitForFunction(() => document.querySelector('.el-tabs__item.is-active')?.textContent.includes('执行进度'))
      assert.ok(state.requests.some(([method, endpoint]) => method === 'POST' && endpoint.endsWith('/run')))
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `Horizontal overflow at ${width}`)
      await page.close()
    }
    for (const template of templates) {
      const page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
      page.on('pageerror', error => errors.push(error.message))
      const state = fixture(template)
      await page.route('**/api/v1/**', state.routeApi)
      await page.goto(`${base}/batches/validation-preview`)
      const titleInput = page.locator('[data-validation-field="title"] input')
      await titleInput.fill('Local edited title with sufficient English characters')
      state.batch.products[0].title.value = 'Remote version updated on the first computer'
      state.batch.products[0].version = 5
      await page.locator('#workspace-run').click()
      await page.locator('.workspace-conflict').waitFor()
      assert.ok(!(await page.locator('body').innerText()).includes('server_draft'))
      assert.match(await titleInput.inputValue(), /Local edited/)
      await page.screenshot({ path: path.join(output, `${template.key}-version-conflict.png`), fullPage: true })
      await page.locator('.workspace-conflict').getByRole('button', { name: '载入服务器版本' }).click()
      await page.getByRole('button', { name: '放弃当前修改并载入', exact: true }).click()
      await page.waitForFunction(() => !document.querySelector('.workspace-conflict'))
      assert.match(await titleInput.inputValue(), /Remote version/)
      await page.close()
      console.log(`Passed ${template.key}: all three viewports, blocker location, template-specific title confirmation, run, and conflict recovery.`)
    }
    assert.deepEqual(errors, [])
    console.log('Passed all three templates without page errors.')
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
