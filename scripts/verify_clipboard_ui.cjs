// Mocked API data; clipboard writes and reads use the real browser clipboard.
const assert = require('node:assert/strict')
const path = require('node:path')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const base = process.env.WORKSPACE_PREVIEW_URL || 'http://127.0.0.1:5189'
const field = value => ({ value, source: 'manual', confirmed: true, confidence: 1, warnings: [], source_file: null })
const slots = ['00_product_main_plain', '00_product_main_text']
const local = '/api/v1/assets/local/preview?v=abc123&name=product'
const publicUrl = 'https://images.example/product.png?v=456&signature=abc%2F123'
const product = {
  id: 'clipboard-product', batch_id: 'clipboard-preview', version: 1, status: 'completed',
  title: field('Clipboard verification product'), spu: field('SPU-1'), main_image_title: field('Product'),
  main_image_subtitle: field('Details'), material: field('PLA'), core_keyword: field(null),
  category_id: field(null), brand_id: field(null), size_template_id: field(null), dangerous_goods_code: field(null),
  weight: field(null), product_length: field(80), product_width: field(60), product_height: field(75),
  component_colors: [], component_colors_source: 'default', conflicts: [], assets: [], skus: [], form_data: {},
  listing: { english_title: field(null), bullet_points: [], description: field(null), search_terms: field(null), raw_text: '', source_lines: {} },
}
const batch = {
  id: 'clipboard-preview', name: 'Clipboard verification', status: 'completed',
  template_key: 'amazon-us-v1', image_text_language: 'en', product_source: 'amazon',
  products: [product], product_count: 1, sku_count: 0,
}
const generated = {
  product_id: product.id, expected_count: 2, strategy_version: 'amazon-detail-four-v1',
  slots: slots.map((slot, index) => ({ slot, order: index + 1, label: `Image ${index + 1}`, usage: 'Details', width: 1024, height: 1024, task_status: 'succeeded' })),
  images: slots.map((slot, index) => ({
    id: `image-${index}`, product_id: product.id, slot, filename: `${slot}.png`,
    preview_url: `/mock-image/${index}`, download_url: `/mock-image/${index}`,
    copy_url: index ? publicUrl : local, address_type: index ? 'public' : 'local', status: index ? 'uploaded' : 'generated',
  })),
}
const job = {
  id: 'clipboard-job', status: 'completed', product_source: 'amazon', image_text_language: 'en',
  upload_to_oss: false, stage_snapshot: { progress: 100 }, result: { images_ok: 2 }, retry_count: 0,
  files: slots.map((slot, index) => ({
    id: `single-${index}`, kind: 'generated', slot, filename: `${slot}.png`, mime_type: 'image/png',
    url: local, public_verified: Boolean(index), public_url: index ? publicUrl : null,
  })),
}

async function main() {
  const browser = await chromium.launch({ headless: true })
  const errors = []
  let checks = 0
  try {
    for (const width of [1440, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 900 }, permissions: ['clipboard-read', 'clipboard-write'] })
      const page = await context.newPage()
      page.on('pageerror', error => errors.push(error.message))
      await page.addInitScript(() => {
        const original = navigator.clipboard
        window.readCopiedText = () => original.readText()
        window.setClipboardMode = mode => Object.defineProperty(navigator, 'clipboard', {
          configurable: true,
          value: mode === 'missing' ? undefined : mode === 'denied'
            ? { writeText: () => Promise.reject(new DOMException('Denied', 'NotAllowedError')) }
            : original,
        })
      })
      await page.route('**/api/v1/**', async route => {
        const endpoint = new URL(route.request().url()).pathname
        if (endpoint.endsWith('/generated-images')) return route.fulfill({ json: { products: [generated] } })
        if (endpoint.endsWith('/batches/clipboard-preview')) return route.fulfill({ json: batch })
        if (endpoint.endsWith('/single-image-jobs/clipboard-job')) return route.fulfill({ json: job })
        if (endpoint.endsWith('/xiaohongshu-export')) return route.fulfill({ json: { packages: [], issues: [] } })
        if (endpoint.includes('/assets/')) return route.fulfill({ status: 204 })
        return route.fulfill({ json: [] })
      })
      await page.route('**/mock-image/**', route => route.fulfill({ status: 204 }))
      for (const view of ['batch', 'single']) {
        await page.goto(`${base}${view === 'batch' ? '/batches/clipboard-preview' : '/single-image/jobs/clipboard-job'}`)
        if (view === 'batch') await page.getByRole('tab', { name: '结果中心', exact: true }).click()
        const buttons = page.locator('button[title="复制 URL"]')
        await buttons.first().waitFor()
        for (const mode of ['native', 'missing', 'denied']) {
          await page.evaluate(value => window.setClipboardMode(value), mode)
          for (const [index, expected] of [new URL(local, base).href, publicUrl].entries()) {
            await buttons.nth(index).click()
            await page.waitForFunction(value => window.readCopiedText().then(text => text === value), expected)
            assert.equal(await page.evaluate(() => window.readCopiedText()), expected)
            checks++
          }
        }
        assert.equal(await page.locator('textarea[readonly]').count(), 0)
      }
      await context.close()
    }
    assert.deepEqual(errors, [])
    console.log(`Passed ${checks} real clipboard checks across both result views, desktop/mobile, native/missing/denied APIs and public/local URLs.`)
  } finally {
    await browser.close()
  }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
