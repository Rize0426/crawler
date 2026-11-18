/* Browser-level pagination checks with mocked API responses only. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const base = process.env.WORKSPACE_PREVIEW_URL || 'http://127.0.0.1:5195'
const output = path.resolve(__dirname, '../.review-artifacts/history-pagination')
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=='

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  try {
    for (const width of [1440, 390]) for (const kind of ['batches', 'single-image-jobs']) {
      const page = await browser.newPage({ viewport: { width, height: 900 } })
      const reads = []
      page.on('pageerror', error => errors.push(error.message))
      await page.route('**/api/v1/**', async route => {
        const url = new URL(route.request().url())
        if (url.pathname === `/api/v1/${kind}`) {
          reads.push(Object.fromEntries(url.searchParams))
          const offset = Number(url.searchParams.get('offset') || 0)
          const limit = Number(url.searchParams.get('limit') || 50)
          const rows = Array.from({ length: 52 }, (_, index) => ({
            id: `history-${index}`, name: `History batch ${index + 1}`, product_name: `Display stand ${index + 1}`,
            product_count: 1, sku_count: 2, status: 'completed', product_source: 'amazon',
            image_text_language: 'en', template_key: 'amazon-us-v1', created_at: '2026-11-17T08:00:00Z',
            files: [{ id: `file-${index}`, kind: 'input', url: `/api/v1/files/file-${index}` }],
            result: { images_ok: 6 },
          }))
          return route.fulfill({ json: rows.slice(offset, offset + limit) })
        }
        if (url.pathname.startsWith('/api/v1/files/')) {
          return route.fulfill({ contentType: 'image/png', body: Buffer.from(png, 'base64') })
        }
        if (url.pathname.endsWith('/platform-templates')) return route.fulfill({ json: [] })
        throw new Error(`Unexpected request: ${url.pathname}`)
      })
      await page.goto(`${base}${kind === 'batches' ? '/' : '/single-image'}`)
      const loadMore = page.getByRole('button', { name: '加载更多', exact: true })
      await loadMore.waitFor()
      assert.deepEqual(reads[0], { limit: '51', offset: '0' })
      await page.screenshot({ path: path.join(output, `${kind}-${width}-top.png`) })
      await loadMore.click()
      await page.waitForFunction(() => ![...document.querySelectorAll('button')].some(button => button.textContent.trim() === '加载更多'))
      assert.deepEqual(reads[1], { limit: '51', offset: '50' })
      assert.match(await page.locator('.metric-strip').innerText(), /52/)
      assert.equal(await page.locator('.el-table__body-wrapper tbody tr').count(), 52)
      await page.screenshot({ path: path.join(output, `${kind}-${width}-loaded.png`) })
      await page.close()
    }
    assert.deepEqual(errors, [])
    console.log(JSON.stringify({ ok: true, viewports: [1440, 390], pages: 2, screenshots: output }))
  } finally {
    await browser.close()
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
