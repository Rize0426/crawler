/* Mocked API fixtures; no model calls or production data writes. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const output = path.resolve(__dirname, '../.review-artifacts/form-rules')
const base = process.env.WORKSPACE_PREVIEW_URL || 'http://127.0.0.1:5194'
const field = (value = null) => ({ value, source: 'manual', confirmed: true, confidence: 1, warnings: [], source_file: null })
const copy = value => JSON.parse(JSON.stringify(value))
const templates = [
  { key: 'amazon-us-v1', label: 'Amazon', max_spec_dimensions: 3 },
  { key: 'douyin-miaoshou-v1', label: 'Miaoshou Domestic', max_spec_dimensions: 3 },
  { key: 'miaoshou-crossborder-v1', label: 'Miaoshou Crossborder', max_spec_dimensions: 2 },
]

function draft() {
  const generated = () => ({ ...field('Old generated copy'), source: 'llm', confirmed: false })
  return {
    id: 'product-1', batch_id: 'form-rules', version: 1, status: 'draft',
    title: field('Original Desktop Organizer Name'), spu: field('SPU-1'), core_keyword: field(),
    main_image_title: field('Desktop Organizer'), main_image_subtitle: field('Compartments'),
    material: field('PLA'), category_id: field('123'), brand_id: field('0'), weight: field(1),
    product_length: field(80), product_width: field(60), product_height: field(75),
    component_colors: ['White'], component_colors_source: 'manual', size_template_id: field(), dangerous_goods_code: field(),
    listing: { english_title: field('Desktop Organizer With Storage Compartments'),
      bullet_points: Array.from({ length: 5 }, generated), description: generated(), search_terms: generated(),
      raw_text: '', source_lines: {} },
    skus: [{ id: 'sku-1', sku: field('SKU-1'), sku_spec_name: field('Color'), spec_1: field('White'),
      spec_2: field(), spec_3: field(), price: field(22), stock: field(100), image: field(), spec_image: field(),
      upload_sku_image: false }],
    assets: [], conflicts: [], last_error: null, form_data: { price_mode: 'custom' },
    stage_snapshot: {}, generation_snapshot: {}, measurement_schema_version: 'mm-v1',
  }
}

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  try {
    for (const width of [1440, 390]) for (const template of templates) {
      const page = await browser.newPage({ viewport: { width, height: 900 } })
      page.on('pageerror', error => errors.push(error.message))
      const batch = { id: 'form-rules', name: 'Form Rules Verification', status: 'draft', sku_count: 1,
        template_key: template.key, image_text_language: template.key === 'douyin-miaoshou-v1' ? 'zh-CN' : 'en',
        product_source: 'amazon', products: [draft()] }
      let saves = 0
      await page.route('**/api/v1/**', async route => {
        const request = route.request()
        const endpoint = new URL(request.url()).pathname
        if (endpoint.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: ': ready\n\n' })
        if (endpoint.endsWith('/platform-templates')) return route.fulfill({ json: templates })
        if (endpoint.endsWith('/imports') || endpoint.endsWith('/artifacts') || endpoint.endsWith('/blockers')) return route.fulfill({ json: [] })
        if (endpoint.endsWith('/generated-images')) return route.fulfill({ json: { products: [] } })
        if (endpoint.endsWith('/xiaohongshu-export')) return route.fulfill({ json: {
          status: 'pending', ready_count: 0, packages: [], issues: [], settings: {
            brand: 'Test', category: 'Test', freight_template: 'Test', logistics_plan: 'Test',
            return_policy: '支持', size: 'XL', weight_grams: 1000,
          },
        } })
        if (request.method() === 'PATCH' && endpoint.includes('/products/')) {
          batch.products[0] = { ...request.postDataJSON().draft, version: batch.products[0].version + 1 }
          saves++
          return route.fulfill({ json: copy(batch.products[0]) })
        }
        if (endpoint === '/api/v1/batches/form-rules') return route.fulfill({ json: copy(batch) })
        throw new Error(`Unexpected API: ${request.method()} ${endpoint}`)
      })
      await page.goto(`${base}/batches/form-rules`)
      await page.locator('[data-validation-field="skus.0.spec_1"] input').waitFor()
      assert.equal(await page.locator('[data-validation-field="skus.0.spec_3"]').count(), template.max_spec_dimensions === 3 ? 1 : 0)
      await page.locator('.sku-row-actions .el-checkbox').click()
      assert.equal(await page.locator('.sku-row-actions').getByRole('checkbox').isChecked(), true)
      if (template.key === 'amazon-us-v1') {
        await page.getByLabel('商品原始名称', { exact: true }).fill('Verified Original Name')
        await page.getByLabel('发布英文标题', { exact: true }).fill('Confirmed English Product Publication Title')
        for (let index = 0; index < 5; index++) {
          await page.locator(`[data-validation-field="listing.bullet_points.${index}"] textarea`).fill(index === 0 ? 'Manual factual copy.' : '')
        }
        await page.getByLabel('产品描述', { exact: true }).fill('')
        await page.getByLabel('搜索词', { exact: true }).fill('manual search')
        await page.locator('[data-validation-field="title"]').scrollIntoViewIfNeeded()
        await page.screenshot({ path: path.join(output, `amazon-source-${width}.png`) })
        await page.locator('[data-validation-field="listing.english_title"]').scrollIntoViewIfNeeded()
        await page.screenshot({ path: path.join(output, `amazon-listing-${width}.png`) })
      }
      await page.locator('#workspace-save').click()
      await page.getByText('全部修改已保存', { exact: true }).waitFor()
      assert.equal(saves, 1)
      assert.equal(batch.products[0].skus[0].upload_sku_image, true)
      if (template.key === 'amazon-us-v1') {
        const saved = batch.products[0]
        assert.equal(saved.title.value, 'Verified Original Name')
        assert.equal(saved.listing.english_title.value, 'Confirmed English Product Publication Title')
        assert.deepEqual(saved.listing.bullet_points.map(item => item.value), ['Manual factual copy.', '', '', '', ''])
        for (const item of [...saved.listing.bullet_points, saved.listing.description, saved.listing.search_terms]) {
          assert.equal(item.source, 'manual')
          assert.equal(item.confirmed, true)
        }
      }
      await page.locator('#workspace-bulk-edit').click()
      const dialog = page.getByRole('dialog', { name: '批量修改商品' })
      await dialog.getByLabel('修改字段').click()
      const options = page.locator('.el-select-dropdown__item:visible')
      await options.first().waitFor()
      if (template.max_spec_dimensions === 3) await options.filter({ hasText: '全部 SKU 规格 3' }).waitFor()
      assert.equal(await options.filter({ hasText: '全部 SKU 规格 3' }).count(), template.max_spec_dimensions === 3 ? 1 : 0)
      await page.keyboard.press('Escape')
      await dialog.getByRole('button', { name: '取消', exact: true }).click()
      await page.locator('.el-overlay:visible').waitFor({ state: 'hidden' })
      await page.locator('.el-message:visible').waitFor({ state: 'hidden' })
      const skuSection = page.locator('.form-section').filter({ has: page.locator('#workspace-sku-heading') })
      await skuSection.scrollIntoViewIfNeeded()
      await page.screenshot({ path: path.join(output, `${template.key}-${width}.png`) })
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `Overflow: ${template.key} at ${width}`)
      if (template.max_spec_dimensions === 2) {
        batch.products[0].skus[0].spec_3 = field('Historical Size')
        await page.reload()
        const third = page.locator('[data-validation-field="skus.0.spec_3"]')
        await third.getByText('当前模板仅支持两列规格', { exact: false }).waitFor()
        assert.equal(await third.locator('input').inputValue(), 'Historical Size')
        await third.scrollIntoViewIfNeeded()
        await page.screenshot({ path: path.join(output, `historical-spec-${width}.png`) })
        await third.locator('input').fill('')
        await page.locator('#workspace-save').click()
        await page.getByText('全部修改已保存', { exact: true }).waitFor()
        assert.equal(batch.products[0].skus[0].spec_3.value, '')
        assert.equal(await third.count(), 0)
      }
      await page.close()
    }
    assert.deepEqual(errors, [])
    console.log(JSON.stringify({ ok: true, widths: [1440, 390], templates: templates.map(item => item.key), output }))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
