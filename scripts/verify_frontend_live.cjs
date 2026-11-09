/* Read-only deployment smoke check. Paid actions and business writes are blocked. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const root = path.resolve(__dirname, '..')
const output = path.join(root, '.review-artifacts', 'ui-refinement')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const base = process.env.UI_BASE_URL || 'http://127.0.0.1'

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  const failedResponses = []
  try {
    const context = await browser.newContext({ viewport: { width: 1366, height: 768 } })
    await context.route('**/api/**', (route) => {
      const request = route.request()
      if (['GET', 'HEAD'].includes(request.method()) || new URL(request.url()).pathname === '/api/v1/product-pricing') return route.continue()
      return route.abort('blockedbyclient')
    })
    const page = await context.newPage()
    page.on('pageerror', (error) => errors.push(error.message))
    page.on('response', (response) => {
      if (response.status() >= 400) failedResponses.push({ status: response.status(), path: new URL(response.url()).pathname })
    })
    const batchesResponse = await context.request.get(base + '/api/v1/batches')
    assert.equal(batchesResponse.ok(), true, 'Live batch API unavailable')
    const batches = await batchesResponse.json()
    const schemaResponse = await context.request.get(base + '/api/v1/openapi.json')
    assert.equal(schemaResponse.ok(), true)
    const schema = await schemaResponse.json()
    assert.ok(schema.paths['/api/v1/products/{product_id}/retranslate'], 'Deployed API must expose retranslation')
    for (const [name, url, anchor] of [
      ['batches', '/', '.batch-table'],
      ['images', '/single-image', '.single-image-history-table'],
      ['studio', '/single-image/new', '.generation-controls'],
    ]) {
      await page.goto(base + url)
      await page.locator(anchor).waitFor()
      await page.screenshot({ path: path.join(output, `live-${name}.png`), fullPage: true })
    }
    const candidate = batches.find((batch) => batch.name === '测试62' && batch.product_count)
      || batches.find((batch) => batch.template_key === 'miaoshou-crossborder-v1' && batch.product_count)
    let workspace = null
    if (candidate) {
      await page.goto(`${base}/batches/${candidate.id}`)
      await page.locator('.review-layout > .editor').waitFor()
      await page.getByRole('button', { name: '重新翻译', exact: true }).waitFor()
      await page.locator('.import-monitor-summary').waitFor()
      await page.waitForTimeout(500)
      workspace = await page.evaluate(() => {
        const editor = document.querySelector('.review-layout > .editor').getBoundingClientRect()
        return {
          viewport: { width: innerWidth, height: innerHeight },
          editor: { top: editor.top, height: editor.height, bottom: editor.bottom },
          label: getComputedStyle(document.querySelector('.el-form-item__label')).fontSize,
          input: getComputedStyle(document.querySelector('.el-input__inner')).fontSize,
          overflow: document.documentElement.scrollWidth > innerWidth,
        }
      })
      assert.equal(workspace.label, '15px')
      assert.equal(workspace.input, '15px')
      assert.equal(workspace.overflow, false)
      await page.screenshot({ path: path.join(output, 'live-crossborder-1366.png'), fullPage: true })
      assert.ok(workspace.editor.height >= workspace.viewport.height / 2, JSON.stringify(workspace))
      assert.ok(workspace.editor.bottom <= workspace.viewport.height + 1, JSON.stringify(workspace))
      await page.setViewportSize({ width: 1600, height: 900 })
      await page.screenshot({ path: path.join(output, 'live-crossborder-1600.png'), fullPage: true })
    }
    assert.deepEqual(errors, [], 'Live JavaScript errors')
    assert.deepEqual(failedResponses, [], 'Live failed responses')
    const result = { base, batchCount: batches.length, retranslationEndpoint: true, workspace, errors, failedResponses, writes: 'blocked; no paid generation or translation submitted' }
    fs.writeFileSync(path.join(output, 'live-results.json'), JSON.stringify(result, null, 2))
    console.log(JSON.stringify(result, null, 2))
  } finally {
    await browser.close()
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1 })
