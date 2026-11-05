const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright')

const base = process.env.WORKSPACE_PREVIEW_URL || 'http://127.0.0.1:5187'
const output = path.resolve(__dirname, '../.review-artifacts/workspace-help')
const field = (value = null) => ({ value, source: 'manual', confidence: 1, confirmed: true, warnings: [] })
const templates = ['amazon-us-v1', 'douyin-miaoshou-v1', 'miaoshou-crossborder-v1'].map((key) => ({
  key, label: key === 'amazon-us-v1' ? 'Amazon 美国站表单' : '妙手模板', title_min_length: key === 'amazon-us-v1' ? 30 : 1,
  title_max_length: 150, title_language: key === 'douyin-miaoshou-v1' ? 'zh-CN' : 'en',
}))
const product = (index) => ({
  id: `product-${index}`, batch_id: 'help-preview', version: 1, status: 'draft',
  title: field('3D Printed Desk Organizer With Compartments'), spu: field(`SPU-${index}`), core_keyword: field(),
  main_image_title: field('桌面收纳'), main_image_subtitle: field('桌面摆件'), material: field('PLA'),
  component_colors: ['白色', '灰色'], component_colors_source: 'manual', category_id: field('123'),
  brand_id: field('0'), weight: field(0.2), product_length: field(80), product_width: field(65),
  product_height: field(75), size_template_id: field(), dangerous_goods_code: field(1),
  listing: { english_title: field('3D Printed Desk Organizer With Compartments'),
    bullet_points: Array.from({ length: 5 }, () => field()), description: field(), search_terms: field() },
  skus: [{ id: `sku-${index}`, sku: field(`SKU-${index}`), sku_spec_name: field('Color'), spec_1: field('color:White'),
    spec_2: field(), spec_3: field(), price: field(19.99), stock: field(100), upload_sku_image: false }],
  assets: [], conflicts: [], last_error: null, form_data: {}, stage_snapshot: {}, generation_snapshot: {},
})
const imports = Array.from({ length: 35 }, (_, index) => ({
  id: `import-${index}`, kind: 'product_processing', status: index === 0 ? 'failed' : 'completed',
  filename: `商品处理资料-${index}.png`, error_message: index === 0 ? '图片服务暂不可用，请重试' : null,
  summary: { image_count: 6, detected_fields: ['title'], missing_fields: index % 2 ? ['重量', '售价'] : [],
    vision: { warnings: index % 2 ? ['图片分类已完成，但低置信度或同主体判断需要人工确认'] : [] } },
  created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
}))

async function main() {
  fs.mkdirSync(output, { recursive: true })
  const browser = await chromium.launch({ headless: true })
  const errors = []
  const mutations = []
  const checks = []
  const batch = { id: 'help-preview', name: 'Amazon 商品工作台', template_key: 'amazon-us-v1',
    product_source: 'amazon', image_text_language: 'en', status: 'draft', sku_count: 20,
    products: Array.from({ length: 20 }, (_, index) => product(index)) }
  try {
    const page = await browser.newPage()
    page.on('pageerror', (error) => errors.push(error.message))
    await page.route('**/api/v1/**', async (route) => {
      const request = route.request()
      const url = new URL(request.url())
      if (request.method() !== 'GET' && url.pathname !== '/api/v1/product-pricing') mutations.push(`${request.method()} ${url.pathname}`)
      let json = []
      if (url.pathname.endsWith('/events')) return route.fulfill({ contentType: 'text/event-stream', body: ': ready\n\n' })
      if (url.pathname.endsWith('/platform-templates')) json = templates
      else if (url.pathname.endsWith('/product-pricing')) json = { final_price: 19.99 }
      else if (url.pathname.endsWith('/imports')) json = imports
      else if (url.pathname.endsWith('/generated-images')) json = { products: [] }
      else if (url.pathname.endsWith('/batches/help-preview')) json = batch
      await route.fulfill({ json })
    })
    for (const template of templates) {
      batch.template_key = template.key
      batch.image_text_language = template.key === 'douyin-miaoshou-v1' ? 'zh-CN' : 'en'
      for (const [width, height] of [[1440, 900], [1024, 768], [390, 844], [320, 568]]) {
        await page.setViewportSize({ width, height })
        await page.goto(`${base}/batches/help-preview`)
        await page.locator('.product-item').first().waitFor()
        await page.locator('.import-monitor-summary').getByText(/1 项失败/).waitFor()
        assert.equal(await page.locator('.import-job').count(), 0)
        assert.equal(await page.locator('#workspace-process').isEnabled(), true)
        assert.equal(await page.locator('#workspace-run').isDisabled(), true)
        const geometry = await page.evaluate(() => {
          const editor = document.querySelector('.editor').getBoundingClientRect()
          return { editorHeight: editor.height, editorBottom: editor.bottom,
            width: document.documentElement.scrollWidth, height: document.documentElement.scrollHeight }
        })
        assert.ok(geometry.width <= width, `${width}: horizontal overflow ${JSON.stringify(geometry)}`)
        assert.ok(geometry.height <= height + 1, `${width}: page overflow ${JSON.stringify(geometry)}`)
        assert.ok(geometry.editorHeight > 80, `${width}: editor too small ${JSON.stringify(geometry)}`)
        const summary = await page.locator('.import-monitor-summary').boundingBox()
        const overview = await page.locator('.review-overview').boundingBox()
        assert.ok(summary.y >= overview.y - 1 && summary.y + summary.height <= overview.y + overview.height + 1, 'Import summary must not be clipped')
        await page.getByRole('button', { name: '查看详情', exact: true }).click()
        await page.locator('.import-job').first().waitFor()
        assert.ok(await page.locator('.editor').evaluate((element) => element.clientHeight > 60))
        await page.getByRole('button', { name: '收起详情', exact: true }).click()
        await page.getByRole('tab', { name: '执行进度', exact: true }).click()
        await page.getByRole('button', { name: '实操教学', exact: true }).click()
        await page.getByRole('button', { name: '下一步', exact: true }).waitFor()
        assert.equal(await page.getByRole('tab', { name: '批次审核', exact: true }).getAttribute('aria-selected'), 'true')
        if (template.key === 'amazon-us-v1') await page.screenshot({ path: path.join(output, `tour-${width}.png`), fullPage: true })
        for (let step = 0; step < 6; step++) {
          await page.getByRole('button', { name: '下一步', exact: true }).click()
        }
        await page.getByRole('button', { name: '完成教学', exact: true }).click()
        await page.getByRole('button', { name: '完成教学', exact: true }).waitFor({ state: 'hidden' })
        await page.getByRole('button', { name: '操作文档', exact: true }).click()
        await page.getByRole('dialog', { name: '工作台操作文档' }).waitFor()
        await page.getByRole('dialog', { name: '工作台操作文档' }).getByRole('button', { name: '关闭', exact: true }).click()
        await page.getByRole('button', { name: '商品处理', exact: true }).click()
        await page.getByRole('dialog', { name: '商品处理' }).waitFor()
        await page.getByRole('dialog', { name: '商品处理' }).getByRole('button', { name: '取消', exact: true }).click()
        await page.getByRole('button', { name: '导入文件', exact: true }).click()
        await page.getByRole('dialog', { name: '导入商品' }).waitFor()
        await page.getByRole('dialog', { name: '导入商品' }).getByRole('button', { name: '取消', exact: true }).click()
        await page.locator('.el-overlay:visible').waitFor({ state: 'hidden' })
        await page.screenshot({ path: path.join(output, `${template.key}-${width}.png`), fullPage: true })
        checks.push({ template: template.key, viewport: `${width}x${height}`, ...geometry })
      }
    }
    await page.goto(`${base}/`)
    await page.getByRole('button', { name: '新建批次', exact: true }).first().click()
    const create = page.getByRole('dialog', { name: '新建批次' })
    await create.waitFor()
    assert.equal(await create.locator('.fixed-product-source').innerText(), '亚马逊源')
    assert.equal((await create.innerText()).includes('淘宝源'), false)
    await page.goto(`${base}/single-image/new`)
    await page.locator('.fixed-product-source').waitFor()
    assert.equal(await page.locator('.fixed-product-source').innerText(), '亚马逊源')
    assert.deepEqual(errors, [])
    assert.deepEqual(mutations, [])
    fs.writeFileSync(path.join(output, 'report.json'), JSON.stringify({ passed: true, checks, errors, mutations }, null, 2))
    console.log(JSON.stringify({ passed: true, viewports: checks.length, errors, mutations, output }, null, 2))
  } finally {
    await browser.close()
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1 })
