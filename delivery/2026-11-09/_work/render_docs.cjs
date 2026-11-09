const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

async function main() {
  const modules = process.argv[2];
  if (!modules) throw new Error('Pass the bundled node_modules directory.');
  const { marked, Renderer } = await import(
    pathToFileURL(path.join(modules, 'marked/lib/marked.esm.js')).href
  );
  const outputDir = path.dirname(__dirname);
  const source = fs.readFileSync(path.join(outputDir, '项目说明.md'), 'utf8');
  const headings = [];
  const renderer = new Renderer();
  renderer.heading = function (token) {
    const id = `section-${headings.length + 1}`;
    headings.push({ id, depth: token.depth, label: token.text });
    return `<h${token.depth} id="${id}">${this.parser.parseInline(token.tokens)}</h${token.depth}>\n`;
  };
  renderer.table = function (token) {
    return `<div class="table-wrap">${Renderer.prototype.table.call(this, token)}</div>`;
  };
  const content = marked.parse(source, { renderer, gfm: true });
  const escape = value => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;').replaceAll('"', '&quot;');
  const nav = headings.filter(h => h.depth === 2).map(h =>
    `<a href="#${h.id}">${escape(h.label)}</a>`
  ).join('\n');
  const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="商品工作台的功能、输入输出、API、部署和交接说明">
<title>商品工作台项目说明 · 2026-11-09</title>
<style>
:root{font-family:"Microsoft YaHei","Noto Sans CJK SC",system-ui,sans-serif;color:#202728;background:#fff;font-size:16px;line-height:1.85;letter-spacing:0}
*{box-sizing:border-box}body{margin:0}a{color:#17664f;text-decoration:none}a:hover{text-decoration:underline}
.layout{max-width:1400px;margin:0 auto;display:grid;grid-template-columns:236px minmax(0,1fr);gap:48px;padding:48px 40px 80px}
nav{position:sticky;top:28px;align-self:start;max-height:calc(100vh - 56px);overflow:auto;padding:18px 18px 22px 0;border-right:1px solid #dde3e0}
nav strong{display:block;font-size:14px;color:#4d5955;margin-bottom:14px}nav a{display:block;padding:5px 10px 5px 0;font-size:14px;line-height:1.7;color:#34443e}
main{min-width:0;max-width:1020px}h1,h2,h3{line-height:1.45;scroll-margin-top:24px;overflow-wrap:anywhere}h1{font-size:30px;margin:0 0 20px;color:#163e30}
h2{font-size:23px;margin:46px 0 18px;padding:0 0 9px;border-bottom:1px solid #ccd9d3}h3{font-size:18px;margin:26px 0 12px}p{margin:0 0 16px}ul,ol{padding-left:25px;margin:0 0 20px}li{margin:5px 0}
code{font-family:Consolas,"Microsoft YaHei",monospace;font-size:.88em;background:#f0f4f2;border-radius:3px;padding:2px 4px;overflow-wrap:anywhere}
pre{background:#f3f6f5;border:1px solid #dfe6e2;border-left:3px solid #28795b;padding:17px 19px;overflow:auto;line-height:1.65;border-radius:3px;margin:18px 0 23px}
pre code{background:none;padding:0;overflow-wrap:normal;font-size:13px}.table-wrap{width:100%;overflow:auto;margin:18px 0 25px}table{width:100%;border-collapse:collapse;font-size:14px;line-height:1.75}
th,td{border:1px solid #d8dfdc;padding:9px 12px;text-align:left;vertical-align:top;min-width:100px;overflow-wrap:anywhere}th{background:#e9f1ed;font-weight:600;color:#244c3d}tr:nth-child(even) td{background:#fafcfb}
blockquote{margin:18px 0;padding:10px 20px;border-left:3px solid #658b7a;background:#f5f8f6}footer{margin-top:48px;padding-top:18px;border-top:1px solid #d8dfdc;color:#65736c;font-size:13px}
@media(max-width:900px){.layout{grid-template-columns:minmax(0,1fr);gap:24px;padding:24px 20px 48px}nav{position:static;max-height:none;border-right:0;border-bottom:1px solid #d8dfdc;padding:0 0 18px;display:flex;flex-wrap:wrap;gap:8px 18px}nav strong{width:100%;margin:0}nav a{padding:0}h1{font-size:27px}h2{font-size:21px;margin-top:36px}pre{padding:13px}th,td{padding:8px}main{max-width:none}}
@media print{@page{size:A4;margin:18mm 16mm}body{font-size:10pt;line-height:1.65}.layout{display:block;max-width:none;padding:0}nav{display:none}main{max-width:none}h1{font-size:22pt}h2{font-size:16pt;break-after:avoid;margin-top:22pt}h3{font-size:12pt;break-after:avoid}pre{white-space:pre-wrap;overflow-wrap:anywhere;break-inside:avoid}pre code{font-size:8pt;white-space:pre-wrap}table{font-size:8.5pt}thead{display:table-header-group}tr{break-inside:avoid}.table-wrap{overflow:visible}code{overflow-wrap:anywhere}a{color:inherit}footer{display:none}}
</style>
</head>
<body>
<div class="layout"><nav aria-label="目录"><strong>项目说明 / 2026-11-09</strong>${nav}</nav>
<main>${content}<footer>基于本次工作区代码整理。实际服务参数以 .env、运行版本和 OpenAPI 为准；本文不包含凭据值。</footer></main></div>
</body></html>
`;
  fs.writeFileSync(path.join(outputDir, '项目说明.html'), html, 'utf8');
  console.log(JSON.stringify({ headings: headings.length, chapters: headings.filter(h => h.depth === 2).length, htmlBytes: Buffer.byteLength(html) }));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
