const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const { pathToFileURL } = require('node:url');

async function main() {
  const { chromium } = require(path.join(process.argv[2], 'playwright'));
  const outputDir = path.dirname(__dirname);
  const browser = await chromium.launch({ headless: true });
  const checks = [];
  try {
    for (const [name, width, height] of [['desktop', 1440, 1050], ['mobile', 390, 844]]) {
      const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1 });
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      await page.goto(pathToFileURL(path.join(outputDir, '项目说明.html')).href);
      await page.evaluate(() => document.fonts.ready);
      const state = await page.evaluate(() => {
        const headings = [...document.querySelectorAll('main h1, main h2, main h3')];
        const nav = [...document.querySelectorAll('nav a')];
        const jsonBlocks = [...document.querySelectorAll('code.language-json')];
        for (const block of jsonBlocks) JSON.parse(block.textContent);
        return {
          titleCount: document.querySelectorAll('h1').length,
          chapters: document.querySelectorAll('h2').length,
          headingCount: headings.length,
          duplicateIds: headings.length !== new Set(headings.map(h => h.id)).size,
          badLinks: nav.filter(a => !document.getElementById(a.hash.slice(1))).length,
          viewportWidth: innerWidth, contentWidth: document.documentElement.scrollWidth,
          jsonExamples: jsonBlocks.length,
          tables: document.querySelectorAll('table').length,
          textLength: document.querySelector('main').innerText.length,
          hasUnexpectedReplacement: document.querySelector('main').innerText.includes('\uFFFD'),
        };
      });
      assert.equal(state.titleCount, 1);
      assert.equal(state.chapters, 11);
      assert.equal(state.headingCount, 39);
      assert.equal(state.duplicateIds, false);
      assert.equal(state.badLinks, 0);
      assert.equal(state.hasUnexpectedReplacement, false);
      assert.equal(state.jsonExamples, 2);
      assert.ok(state.contentWidth <= width + 1, 'Page has horizontal overflow');
      assert.ok(state.textLength > 16000, 'Document appears incomplete');
      assert.deepEqual(errors, []);
      await page.screenshot({ path: path.join(__dirname, `qa-${name}-top.png`) });
      for (const [label, heading] of [['outputs', '5 输出内容与文件位置'], ['api', '6 API 输入输出与调用方式']]) {
        await page.getByRole('heading', { name: heading, exact: true }).evaluate(el => el.scrollIntoView());
        await page.screenshot({ path: path.join(__dirname, `qa-${name}-${label}.png`) });
      }
      checks.push({ viewport: name, ...state, pageErrors: errors });
      await page.close();
    }
  } finally {
    await browser.close();
  }
  fs.writeFileSync(path.join(__dirname, 'html-validation.json'), JSON.stringify(checks, null, 2) + '\n');
  console.log(JSON.stringify(checks, null, 2));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
