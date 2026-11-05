/* Isolated retranslation UI checks; no live API or model requests. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const root = path.resolve(__dirname, '..')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const output = path.join(root, '.review-artifacts', 'translation')
const field = (value = null) => ({ value, source: 'manual', source_file: null, confidence: 1, confirmed: true, warnings: [] })
const clone = (value) => JSON.parse(JSON.stringify(value))

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  try {
    for (const width of [1440, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 900 } })
      page.on('pageerror', (error) => errors.push(error.message))
      const product = {
        id: 'translation-product', batch_id: 'translation-batch', version: 1, status: 'draft',
        title: field('中文商品标题'), spu: field('SPU-TRANSLATION'), core_keyword: field(),
        main_image_title: field('商品主标题'), main_image_subtitle: field('按压动作'), material: field('PLA'),
        component_colors: [], component_colors_source: 'default',
        category_id: field(), brand_id: field(), weight: field(1), product_length: field(75), product_width: field(65),
        product_height: field(74), size_template_id: field(), dangerous_goods_code: field(),
        listing: { english_title: field(), bullet_points: Array.from({ length: 5 }, () => field()), description: field(), search_terms: field(), raw_text: '', source_lines: {} },
        skus: [{ id: 'sku-1', sku: field('SKU-001'), sku_spec_name: field('Color'), spec_1: field('Blue'), spec_2: field(), spec_3: field(), price: field(8.99), stock: field(100), image: field(), spec_image: field(), upload_sku_image: false }],
        assets: [], conflicts: [], last_error: null, generation_snapshot: {}, measurement_schema_version: 'mm-v1',
        form_data: { attributes: '按下按钮抬起盖子', publication_template: 'miaoshou-crossborder-v1', _crossborder_copy_error: '英文文案未通过检查：attributes' },
      }
      const batch = { id: product.batch_id, name: '跨境英文文案', status: 'draft', sku_count: 1, products: [product], template_key: 'miaoshou-crossborder-v1', image_text_language: 'en', product_source: 'taobao' }
      let attempts = 0
      await page.route('**/api/v1/**', async (route) => {
        const url = new URL(route.request().url())
        const endpoint = url.pathname
        if (endpoint.endsWith('/retranslate')) {
          attempts++
          const incoming = route.request().postDataJSON().draft
          assert.equal(incoming.form_data.attributes, '修改后的中文属性')
          Object.assign(product, clone(incoming), { version: incoming.version + 1 })
          if (attempts > 1) {
            product.title.value = 'Button Figure'
            product.main_image_title.value = 'Button Figure'
            product.main_image_subtitle.value = 'Moving Cover'
            product.form_data.attributes = 'Press the button to lift the cover.'
            delete product.form_data._crossborder_copy_error
          }
          return route.fulfill({ json: product })
        }
        if (endpoint.endsWith('/platform-templates')) return route.fulfill({ json: [] })
        if (endpoint.endsWith('/imports') || endpoint.endsWith('/artifacts') || endpoint.endsWith('/blockers')) return route.fulfill({ json: [] })
        if (endpoint.endsWith('/generated-images')) return route.fulfill({ json: { products: [] } })
        if (endpoint.endsWith('/product-pricing')) return route.fulfill({ json: { final_price: '8.99', currency: 'USD' } })
        if (endpoint === `/api/v1/batches/${product.batch_id}`) return route.fulfill({ json: batch })
        throw new Error(`Unexpected API: ${endpoint}`)
      })
      await page.goto(`http://127.0.0.1:5180/batches/${product.batch_id}`)
      const retry = page.getByRole('button', { name: '重新翻译', exact: true })
      await retry.waitFor()
      const attributes = page.getByLabel('商品属性', { exact: true })
      await attributes.fill('修改后的中文属性')
      await retry.click()
      await page.getByText('翻译未通过，已保留当前文案，可再次重试').waitFor()
      assert.equal(await attributes.inputValue(), '修改后的中文属性')
      assert.equal(await page.getByLabel('英文商品标题', { exact: true }).inputValue(), '中文商品标题')
      await page.screenshot({ path: path.join(output, `failed-${width}.png`), fullPage: true })
      await retry.click()
      await page.getByText('英文文案已更新').waitFor()
      assert.equal(await attributes.inputValue(), 'Press the button to lift the cover.')
      assert.equal(await page.getByLabel('英文商品标题', { exact: true }).inputValue(), 'Button Figure')
      assert.equal(attempts, 2)
      await page.screenshot({ path: path.join(output, `success-${width}.png`), fullPage: true })
      const bounds = await retry.boundingBox()
      assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= width, 'Retry control exceeds viewport')
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), 'Horizontal overflow')
      await page.close()
    }
    assert.deepEqual(errors, [])
    console.log(JSON.stringify({ ok: true, widths: [1440, 390], failuresPreserveChinese: true, retryUpdatesEnglish: true, output }))
  } finally {
    await browser.close()
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1 })
