/* Isolated editing fixtures; no production API or image generation calls. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const root = path.resolve(__dirname, '..')
const modules = process.env.CODEX_NODE_MODULES || 'C:/Users/Lei Lab/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules'
const { chromium } = require(path.join(modules, 'playwright'))
const output = path.join(root, '.review-artifacts', 'product-editing')
const copy = value => JSON.parse(JSON.stringify(value))
const field = (value = null) => ({ value, source: 'manual', confirmed: true, confidence: 1, warnings: [], source_file: null })
const product = index => ({
  id: `product-${index}`, batch_id: 'editing-preview', version: 1, status: 'draft',
  title: field(`桌面收纳摆件 ${index}`), spu: field(`SPU-${index}`), core_keyword: field(),
  main_image_title: field('桌面收纳'), main_image_subtitle: field('创意摆件'), material: field('PLA'),
  category_id: field(), brand_id: field(), size_template_id: field(), dangerous_goods_code: field(),
  weight: field(), product_length: field(80), product_width: field(60), product_height: field(75),
  component_colors: [], component_colors_source: 'default',
  listing: { english_title: field(), bullet_points: [], description: field(), search_terms: field(), raw_text: '', source_lines: {} },
  skus: [{ id: `sku-${index}`, sku: field(`SKU-${index}`), sku_spec_name: field('颜色'), spec_1: field('白'),
    spec_2: field(), spec_3: field(), price: field(22), stock: field(100), image: field(), spec_image: field(), upload_sku_image: false }],
  assets: [], conflicts: [], form_data: {}, stage_snapshot: {}, generation_snapshot: {},
})
async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  try {
    for (const width of [1440, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 900 } })
      page.on('pageerror', error => errors.push(error.message))
      const batch = { id: 'editing-preview', name: '商品批量编辑验证', status: 'draft',
        template_key: 'douyin-miaoshou-v1', image_text_language: 'zh-CN', product_source: 'amazon',
        products: [product(1), product(2)], product_count: 2, sku_count: 2 }
      let saves = 0
      await page.route('**/api/v1/**', async route => {
        const request = route.request()
        const endpoint = new URL(request.url()).pathname
        if (endpoint === '/api/v1/batches') return route.fulfill({ json: [batch] })
        if (endpoint === '/api/v1/single-image-jobs') return route.fulfill({ json: [] })
        if (endpoint.endsWith('/platform-templates')) return route.fulfill({ json: [{
          key: 'douyin-miaoshou-v1', label: '妙手模板（支持抖音抖店、小红书千帆）', title_max_length: 150,
        }] })
        if (endpoint.endsWith('/imports') || endpoint.endsWith('/artifacts') || endpoint.endsWith('/blockers')) return route.fulfill({ json: [] })
        if (endpoint.endsWith('/generated-images')) return route.fulfill({ json: { products: [] } })
        if (endpoint.endsWith('/xiaohongshu-export')) return route.fulfill({ json: {
          status: 'pending', ready_count: 0, packages: [], issues: [],
          settings: { brand: '奇思', category: '家居饰品 > 摆件', freight_template: '运费模板', logistics_plan: '物流方案',
            return_policy: '支持', size: 'XL', weight_grams: 1000 },
        } })
        if (request.method() === 'PATCH' && endpoint.includes('/products/')) {
          const draft = request.postDataJSON().draft
          const index = batch.products.findIndex(item => item.id === draft.id)
          batch.products[index] = { ...draft, version: draft.version + 1 }
          saves++
          return route.fulfill({ json: batch.products[index] })
        }
        if (endpoint === '/api/v1/batches/editing-preview') return route.fulfill({ json: copy(batch) })
        throw new Error(`Unexpected request ${endpoint}`)
      })
      await page.goto('http://127.0.0.1:5189/batches/editing-preview')
      const title = page.getByLabel('中文商品标题', { exact: true })
      await title.fill('第一个商品已修改')
      await page.locator('.product-item').nth(1).click()
      await title.fill('第二个商品已修改')
      await page.locator('.product-item').nth(0).click()
      assert.equal(await title.inputValue(), '第一个商品已修改')
      assert.ok(await page.locator('.workspace-actions').getByText('2 个商品未保存').isVisible())
      await page.locator('#workspace-bulk-edit').click()
      const dialog = page.getByRole('dialog', { name: '批量修改商品' })
      await dialog.getByText('全选', { exact: true }).click()
      await dialog.getByLabel('批量修改值').fill('新品 ')
      await dialog.getByRole('button', { name: '应用到所选商品' }).click()
      assert.equal(await title.inputValue(), '新品 第一个商品已修改')
      await page.locator('#workspace-save').click()
      await page.getByText('全部修改已保存', { exact: true }).waitFor()
      assert.equal(saves, 2)
      assert.equal(batch.products[1].title.value, '新品 第二个商品已修改')
      assert.equal(batch.products[0].form_data.xiaohongshu.size, 'XL')
      assert.equal(batch.products[0].form_data.xiaohongshu.weight_grams, 1000)
      assert.equal(await page.getByRole('checkbox', { name: '自定义价格' }).isChecked(), true)
      await page.screenshot({ path: path.join(output, `workspace-${width}.png`), fullPage: true })
      await page.locator('#workspace-bulk-edit').click()
      await dialog.screenshot({ path: path.join(output, `bulk-${width}.png`) })
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `Overflow at ${width}`)
      await dialog.getByRole('button', { name: '取消', exact: true }).click()
      await page.locator('#workspace-process').click()
      const processing = page.getByRole('dialog', { name: '商品处理', exact: true })
      await processing.getByText('每张图片创建一个商品', { exact: true }).waitFor()
      assert.equal(await processing.getByRole('radio').count(), 0)
      await processing.getByRole('button', { name: '取消', exact: true }).click()
      for (const [url, name] of [
        ['/', '批次任务使用指南'], ['/single-image', '单图生图使用指南'], ['/single-image/new', '单图生图使用指南'],
      ]) {
        await page.goto(`http://127.0.0.1:5189${url}`)
        await page.locator('.page-header').getByRole('button', { name: '操作文档', exact: true }).click()
        const documentation = page.getByRole('dialog', { name, exact: true })
        await documentation.locator('.help-step-list > li').first().waitFor()
        assert.ok(await documentation.locator('.help-step-list > li').count() >= 4)
        await documentation.getByRole('button', { name: '大字阅读', exact: true }).click()
        assert.equal(await documentation.locator('.workspace-help-content').evaluate(element => getComputedStyle(element).fontSize), '18px')
        assert.equal(await documentation.locator('.help-step-list p').first().evaluate(element => getComputedStyle(element).fontSize), '18px')
        await documentation.screenshot({ path: path.join(output, `help-${url === '/' ? 'batch' : url.endsWith('new') ? 'single-new' : 'single-home'}-${width}.png`) })
        await documentation.getByText('常见问题', { exact: true }).click()
        await documentation.locator('.help-faq section').first().waitFor()
        await documentation.getByRole('button', { name: '关闭', exact: true }).click()
        await page.locator('.page-header').getByRole('button', { name: '实操教学', exact: true }).click()
        await page.getByRole('button', { name: '下一步', exact: true }).waitFor()
        for (let index = 0; index < 2; index++) await page.getByRole('button', { name: '下一步', exact: true }).click()
        await page.getByRole('button', { name: '完成教学', exact: true }).click()
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `Tutorial overflow at ${width}`)
      }
      await page.goto('http://127.0.0.1:5189/')
      await page.locator('#batch-create').click()
      const create = page.getByRole('dialog', { name: '新建批次', exact: true })
      await create.getByRole('button', { name: '操作文档', exact: true }).click()
      const createHelp = page.getByRole('dialog', { name: '批次任务使用指南', exact: true })
      await createHelp.getByRole('button', { name: '关闭', exact: true }).click()
      await create.getByRole('button', { name: '实操教学', exact: true }).click()
      for (let index = 0; index < 2; index++) await page.getByRole('button', { name: '下一步', exact: true }).click()
      await page.getByRole('button', { name: '完成教学', exact: true }).click()
      assert.equal(saves, 2, 'Tutorial must never save or submit')
      await page.close()
    }
    assert.deepEqual(errors, [])
    console.log('Desktop and mobile: draft retention, bulk selection, save, import, tutorials, reading controls and layout passed.')
  } finally { await browser.close() }
}
main().catch(error => { console.error(error); process.exitCode = 1 })
