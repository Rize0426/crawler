/* Isolated route fixtures; never submit tasks or write production data. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { attachFixtures } = require('./verify_frontend_ui.cjs')

const root = path.resolve(__dirname, '..')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const output = path.join(root, '.review-artifacts', 'workspace-tutorials')

async function main() {
  const { createServer } = await import(pathToFileURL(path.join(root, 'frontend/node_modules/vite/dist/node/index.js')).href)
  const server = await createServer({ root: path.join(root, 'frontend'), server: { host: '127.0.0.1', port: 0, strictPort: false } })
  let browser
  try {
    await server.listen()
    const base = `http://127.0.0.1:${server.httpServer.address().port}`
    browser = await chromium.launch({ headless: true })
    fs.mkdirSync(output, { recursive: true })
    const checks = []
    const errors = []
    for (const width of [1366, 390]) {
      for (const template of ['domestic', 'crossborder', 'amazon']) {
        const page = await browser.newPage({ viewport: { width, height: 844 } })
        page.on('pageerror', (error) => errors.push(error.message))
        await attachFixtures(page, { crossborder: template === 'crossborder', amazon: template === 'amazon' })
        await page.goto(`${base}/batches/ui-preview`)
        await page.locator('#workspace-import').waitFor()
        for (const [label, count, firstTitle] of [
          ['批次审核', template === 'amazon' ? 12 : template === 'crossborder' ? 11 : 10, '已有资料：导入文件'],
          ['执行进度', 4, '查看批次执行状态'],
          ['结果中心', template === 'domestic' ? 5 : 4, '下载或刷新平台文件'],
        ]) {
          const tab = page.getByRole('tab', { name: label, exact: true })
          await tab.click()
          await page.getByRole('button', { name: '实操教学', exact: true }).click()
          const title = page.locator('.el-tour__title')
          await title.waitFor()
          assert.equal(await title.innerText(), `1. ${firstTitle}`)
          assert.equal(await page.locator('.el-tour-indicator').count(), count)
          const titles = []
          const descriptions = []
          for (let index = 0; index < count; index++) {
            assert.equal(await tab.getAttribute('aria-selected'), 'true', 'Tutorial must remain on the selected tab')
            titles.push(await title.innerText())
            descriptions.push(await page.locator('.el-tour__body').innerText())
            const panel = await page.locator('.el-tour__content').boundingBox()
            assert.ok(panel && panel.x >= -1 && panel.x + panel.width <= width + 1, 'Tutorial must fit the viewport')
            assert.ok(panel.y >= -1 && panel.y + panel.height <= 845, 'Tutorial must fit the viewport vertically')
            if (index === 0) {
              await page.screenshot({ path: path.join(output, `${width}-${template}-${label}.png`) })
            }
            if (label === '批次审核' && /核对.*商品信息|核对 Amazon 基础信息/.test(titles[index])) {
              const heading = page.locator('.product-form-heading')
              const before = await heading.boundingBox()
              await page.mouse.move(Math.max(1, before.x + 5), Math.max(1, before.y + 5))
              await page.mouse.wheel(0, 400)
              await page.waitForTimeout(100)
              assert.deepEqual(await heading.boundingBox(), before, 'Wheel must not move the highlighted target')
              await page.screenshot({ path: path.join(output, `${width}-${template}-fields.png`) })
            }
            await page.getByRole('button', { name: index === count - 1 ? '完成教学' : '下一步', exact: true }).click()
          }
          await page.locator('.el-tour__content').waitFor({ state: 'hidden' })
          if (label !== '结果中心') assert.ok(!titles.some((value) => /下载或刷新|小红书导出|检查生成图片/.test(value)))
          if (template !== 'domestic') assert.ok(!descriptions.some((value) => value.includes('小红书')))
          if (label === '批次审核') {
            assert.equal(titles.some((value) => value.includes('补全英文文案')), template === 'amazon')
            assert.equal(titles.some((value) => value.includes('重新翻译')), template === 'crossborder')
            assert.ok(descriptions.some((value) => value.includes(template === 'amazon' ? 'key:value' : template === 'crossborder' ? '22 列英文模板' : '17 列中文模板')))
          }
          checks.push({ width, template, tab: label, steps: titles })
        }
        await page.close()
      }
    }
    assert.deepEqual(errors, [])
    console.log(JSON.stringify({ success: true, checks, errors, output }, null, 2))
  } finally {
    if (browser) await browser.close()
    await server.close()
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1 })
