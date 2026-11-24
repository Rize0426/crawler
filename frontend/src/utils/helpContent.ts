export type HelpContext = 'workspace-review' | 'workspace-progress' | 'workspace-results' | 'batch-home' | 'batch-create' | 'single-home' | 'single-create' | 'single-job'
export interface GuideStep {
  target: string
  title: string
  description: string
  result: string
}

export const batchGuide: GuideStep[] = [
  { target: '#batch-create', title: '新建批次，选择平台', description: '填写批次名称，选择 Amazon 美国站、妙手模板（抖音抖店 / 小红书千帆）或妙手跨境英文模板。按模板选择图片文案语言，创建时不会启动生图。', result: '进入批次审核页面。' },
  { target: '#workspace-import', title: '准备商品资料', description: '有 TXT、JSON、DOCX 或压缩包时使用“导入文件”。散装文件合并为一个商品，每个压缩包独立形成一个商品。只有图片时使用“商品处理”，每张图片创建一个商品，同一商品只上传一张主图；处理后可在商品表单的图片区自行导入更多参考图。', result: '解析结束，左侧商品列表出现商品。' },
  { target: '#review-heading', title: '核对商品与价格', description: '左侧切换商品，核对标题、尺寸、材质、SKU、库存与图片角色。“批量修改”可以选择部分商品和字段。Amazon 默认自定义价格；妙手默认公式定价，导入文件自带价格会保留。价格模式通过下拉框选择，直接修改 SKU 售价会自动切换为自定义价格。', result: '所有商品表单符合预期，需要修改的商品显示“未保存”。' },
  { target: '#workspace-save', title: '统一保存草稿', description: '切换商品会保留本页修改。点击“保存草稿”统一保存所有修改过的商品。离开时可保存并继续、放弃修改并继续，或留在当前页面。保存失败会保留尚未保存的内容。', result: '看到“全部修改已保存”。' },
  { target: '#workspace-run', title: '确认并运行', description: '核对完成后点击“确认并运行”。系统先保存并校验整批商品，按提示处理缺失字段与失败的导入记录后运行。执行期间表单锁定。', result: '在执行进度看到各商品的当前阶段。' },
  { target: '#tab-results', title: '检查结果并下载', description: '结果中心可预览图片、重试失败项和下载平台文件。妙手支持抖音抖店 XLSX 和小红书千帆 ZIP。修改表单后先保存，再重新导出才能下载最新文件；重新导出不会重新生成图片。', result: '下载所需的平台导入文件并检查内容。' },
]

export const singleGuide: GuideStep[] = [
  { target: '.upload-surface .studio-section-heading', title: '上传一张商品主图', description: '在单图生图中点击“新建任务”，选择一张清晰完整的 JPG、PNG 或 WebP 商品图。一次处理一个商品，创建前可以预览或更换图片。', result: '上传区域显示正确的商品原图。' },
  { target: '.generation-controls', title: '核对文案与设置', description: '选择图片文案语言。商品标题、名称和信息可留空，由系统尝试识别；不要填写未经确认的材质、尺寸或功效。上传 OSS 打开后使用公网地址，关闭时保存在本地。', result: '文案与设置符合本次商品需求。' },
  { target: '#single-start', title: '开始生成并查看进度', description: '核对后点击“开始生成”，系统依次识别商品、获取参考图和生成六张图片。外部参考图不可用时，根据任务提示使用原图继续或等待自动重试。可以在生成记录中重新打开任务。', result: '两张商品主图、四张详情图逐张显示。' },
  { target: '#single-results-heading', title: '预览、重试与下载', description: '检查图片主体和文字，再下载原图或复制地址。失败图片可以单独重试，已成功图片会保留；服务限流时先等待自动重试，无需反复新建任务。', result: '检查六张图片后交付，并可从生成记录回看。' },
]

export const helpQuestions = [
  { title: '运行按钮为什么不可用？', description: '检查导入文件是否仍在解析、是否有失败记录，或批次是否正在执行。先按按钮附近的提示处理，再运行。' },
  { title: '切换商品会自动保存吗？', description: '切换时保留本页编辑，点击“保存草稿”才写入服务器。离开页面时可以选择保存、放弃修改或继续编辑。关闭或刷新浏览器使用浏览器自带的离开提醒。' },
  { title: '保存失败或服务器版本冲突怎么办？', description: '保存失败时本地修改仍保留，可以重试；版本冲突时先核对，“载入服务器版本”会在确认后放弃当前商品修改，其他商品的修改继续保留。' },
  { title: '下载文件为什么没有反映最新修改？', description: '先保存草稿，再到结果中心重新导出。保存草稿不会自动启动生图；重新导出不会重新生成图片。' },
  { title: '小红书 ZIP 为什么没有下载按钮？', description: '过期的 ZIP 会保留在结果中心并标记“需刷新”，避免和当前商品数据混淆。查看小红书状态和商品阻塞项，保存修改后点击“重新导出抖音与小红书”；打包失败时先查看导出报告。旧 ZIP 不能代替当前版本下载。' },
  { title: '小红书公共信息怎么使用？', description: '结果中心设置公共品牌、类目、运费模板、物流方案与退货规则。单商品字段留空时继承公共值，也可通过批量修改清空覆盖。模板尺码默认 XL、重量默认 1000g，在各商品表单中修改。' },
  { title: '只有部分图片成功或参考图不可用？', description: '打开任务，在失败图片上点击重试，已成功图片会保留。参考图不可用时按任务提示使用原图继续；限流时等待自动重试。' },
]

function templateGuidance(templateKey: string) {
  if (templateKey === 'amazon-us-v1') return {
    product: '核对 Amazon 基础信息',
    fields: '核对商品原始名称、SPU、平台类目 ID、品牌 ID、重量和尺寸。原始名称用于原图核对；下方 Listing 的发布英文标题是实际导出的 30-150 字符英文标题，留空时沿用原始名称。',
    processing: 'Amazon 英文 Listing、尺寸和 SKU 规格',
    translation: '补全英文文案',
    translationHelp: '点击“补全英文文案”处理当前商品的英文文案。请先核对原始商品事实，完成后检查英文标题、五点描述、产品描述和搜索词，再保存草稿。系统会保留人工确认的字段；失败时查看提示并重试。',
    pricing: 'Amazon 默认使用自定义价格，在各 SKU 中核对售价和库存。下拉选择“公式定价”后使用国外公式，需要核对尺寸、目标毛利率、折扣、USD/CNY 导出货币与汇率。直接修改售价会自动切回自定义价格，也可批量修改售价。',
    sku: '点击“新增变体”添加 SKU，核对唯一编码、售价与库存。规格使用 key:value 格式，例如 color:Black、size:L。“上传 SKU 图片”控制是否导出规格图；删除按钮不能删除最后一个 SKU。',
    images: 'Amazon 使用四张详情图方案。',
    download: '下载 Amazon 批量导入 XLSX，或“仅通过校验的数据”。修改并保存草稿后，点击“重新生成最新 XLSX”更新表格；重新导出不会重新生成图片。仍有任务运行时，请等待结束。',
  }
  if (templateKey === 'douyin-miaoshou-v1') return {
    product: '核对抖店与小红书商品信息',
    fields: '使用妙手 17 列中文模板，核对商品 ID、1-150 字符中文标题、材质、毫米尺寸和商品属性。小红书品牌、类目、运费等单商品字段留空时继承结果中心的公共值；模板尺码与重量也要逐商品核对。',
    processing: '妙手中文商品字段',
    translation: '',
    translationHelp: '',
    pricing: '通过下拉框选择“公式定价”或“自定义价格”。导入文件已有售价时会保留；直接修改 SKU 售价或批量设置售价会自动切换为自定义价格。公式模式使用国内 CNY 定价，请核对尺寸、目标毛利率和折扣，再检查计算结果。',
    sku: '点击“新增变体”添加 SKU，每个 SKU 对应妙手模板一行。核对编码、规格名称、规格值、价格和库存；无规格时可作为单规格商品。“填写 SKU 规格图”控制是否导出规格图，删除按钮不能删除最后一个 SKU。',
    images: '国内妙手使用中文六图：两张商品主图和四张详情图。',
    download: '这里下载妙手抖店 XLSX、仅通过校验的数据及小红书妙手 ZIP。修改并保存后点击“重新导出抖音与小红书”，不会重新生成图片。旧 ZIP 保持显示并标记“需刷新”，刷新成功后恢复下载；任务运行时请先等待。',
  }
  if (templateKey === 'miaoshou-crossborder-v1') return {
    product: '核对妙手跨境英文商品信息',
    fields: '使用妙手 22 列英文模板。核对商品 ID、1-150 字符英文标题、英文货源类目和商品属性；重量单位为 kg，商品长宽高单位为 mm，避免单位填错。',
    processing: '妙手跨境英文商品字段',
    translation: '重新翻译跨境文案',
    translationHelp: '中文文案或翻译失败时，点击“重新翻译”处理当前商品的标题、类目和属性。系统会保留人工确认的字段；翻译结束后核对英文内容，再保存草稿。教学不会代替你提交翻译。',
    pricing: '跨境模板使用国外公式定价，核对尺寸、目标毛利率、折扣、USD/CNY 导出货币与汇率。导入文件已有售价时会保留；价格模式通过下拉框选择，直接修改 SKU 售价或批量设置售价会自动切换为自定义价格，并保留当前货币设置。',
    sku: '点击“新增变体”添加 SKU，每个 SKU 对应妙手跨境模板一行。核对编码、英文规格名称与两列规格值、价格和库存；历史第三规格需合并清空，非空规格组合不能重复。勾选“填写 SKU 规格图”并关联图片后，其已验证 HTTPS 地址写入 S 列；不勾选则留空，缺图阻止导出可导入行。删除按钮不能删除最后一个 SKU。',
    images: '妙手跨境使用英文六图：两张商品主图和四张详情图，1024×1024，每张不超过 2 MB。',
    download: '下载妙手跨境 22 列英文 XLSX，或“仅通过校验的数据”。修改并保存后点击“重新生成最新 XLSX”更新表格，不会重新生成图片。仍有任务运行时，请等待结束。',
  }
  return {
    product: '核对当前模板商品信息', fields: '按当前模板逐商品核对标题、必填字段、尺寸和单位，修正缺失或不确定的信息。',
    processing: '当前模板字段', translation: '', translationHelp: '',
    pricing: '核对当前价格模式。自定义价格在各 SKU 中填写；使用公式定价时核对尺寸和计算参数，导入文件已有价格时注意保留。',
    sku: '点击“新增变体”添加 SKU，核对编码、规格、价格与库存；按当前模板的要求填写规格并核对是否导出规格图。',
    images: '按当前模板的图片方案检查生成结果。',
    download: '下载当前模板的表格或仅通过校验的数据。修改并保存后重新导出，重新导出不会重新生成图片；仍有任务运行时，请等待结束。',
  }
}

export function tutorialSteps(context: HelpContext, templateKey = ''): GuideStep[] {
  const guide = templateGuidance(templateKey)
  const domestic = templateKey === 'douyin-miaoshou-v1'
  if (context === 'batch-home') return [
    { ...batchGuide[0], target: '#batch-create' },
    { target: '#batch-summary', title: '查看任务概况', description: '这里统计批次、商品和 SKU 行数。批次创建后，从工作台导入资料、核对商品，再确认运行。', result: '了解当前任务数量。' },
    { target: '#batch-history-heading', title: '重新打开已有批次', description: '下方列表保留已有批次，点击批次名称或右侧箭头进入工作台。还没有批次时，完成教学后点击“新建批次”。', result: '完成教学后可以新建或打开批次。' },
  ]
  if (context === 'batch-create') return [
    { target: '#batch-name', title: '填写批次名称', description: '使用便于识别的名称，例如“秋冬家居 · 第一期”。创建后名称显示在批次列表。', result: '名称不是空白。' },
    { ...batchGuide[0], target: '#batch-template', title: '选择目标平台模板' },
    { target: '#batch-submit', title: '创建草稿', description: '核对名称、目标模板和图片文案语言后，点击“创建”进入工作台，再导入商品。教学不会自动创建或提交任务。', result: '完成教学后可自行创建。' },
  ]
  if (context === 'single-home') return [
    { target: '#single-create', title: '新建单图任务', description: '点击“新建任务”，上传一张清晰的商品主图，可生成两张商品主图和四张详情图。', result: '了解新建入口。' },
    { target: '#single-summary', title: '查看任务概况', description: '这里统计历史任务、已完成和进行中的数量。刷新可查看最新状态。', result: '了解任务是否还在进行。' },
    { target: '#single-history-heading', title: '回看生成记录', description: '点击下方任务名称或右侧箭头打开进度和图片，失败图片可以在任务内重试。没有历史任务时，完成教学后新建任务即可。', result: '完成教学后可新建或打开任务。' },
  ]
  if (context === 'single-create') return [
    singleGuide[0],
    { ...singleGuide[1], target: '#single-product-title' },
    singleGuide[2],
  ]
  if (context === 'single-job') return [
    { ...singleGuide[2], target: '.job-strip' },
    { ...singleGuide[0], target: '.source-strip article', title: '核对商品原图与参考图', description: '这里展示本次任务的商品原图与参考素材。请核对主体是否正确；如果需要更换商品原图，返回单图首页新建任务。' },
    singleGuide[3],
  ]
  if (context === 'workspace-progress') return [
    { target: '#workspace-progress-summary', title: '查看批次执行状态', description: '这里显示已完成商品数、SKU 行数和批次状态。下方各商品会持续更新当前阶段及执行信息。', result: '确认批次仍在执行、已完成或有失败项。' },
    { target: '#workspace-progress-products .el-table__header-wrapper', title: '查看当前阶段和失败原因', description: '逐行查看商品的当前阶段和执行信息。遇到限流或自动重试时先等待；失败时记录对应提示，修复资料或配置后再重试。', result: '定位需要处理的商品。' },
    { target: '#workspace-progress-products button[title="重试商品"]', title: '重试失败商品', description: '右侧重试按钮只对失败或带阻塞的商品开放；已取消批次不能重试。图片槽位的单独重试位于“结果中心”，无需重复新建批次。', result: '按失败范围选择商品重试或图片重试。' },
    { target: '#workspace-cancel', title: '取消正在执行的批次', description: '“取消批次”会请求停止该批次的后续处理，执行中的外部调用可能需要等待结束。批次结束或已取消后按钮不可用。', result: '仅在确实需要停止整批任务时取消。' },
  ]
  if (context === 'workspace-results') return [
    { ...batchGuide[5], target: '.result-actions', title: '下载或刷新平台文件', description: guide.download, result: '下载前确认文件和当前批次一致。' },
    ...(domestic ? [{ target: '.xiaohongshu-heading', title: '检查小红书导出状态', description: '这里维护小红书公共品牌、类目、运费模板、物流方案和退货规则。旧 ZIP 会保留并标记“需刷新”；数据更新后点击“重新导出抖音与小红书”。没有 ZIP 或只有部分商品时，先查看阻塞项再刷新。', result: '确认状态为“可下载”或“部分可下载”，再下载对应 ZIP。' }] : []),
    { target: '.generated-product-heading', title: '检查生成图片', description: `${guide.images}展开商品可预览图片、复制图片地址、下载原图，或只重试失败的图片槽位。成功图片会保留；主体复核不确定时，先检查图片再决定是否人工确认。`, result: '检查图片内容与主体，再处理失败项。' },
    { target: '#workspace-results-summary', title: '检查导出阻塞项', description: '这里统计有问题的商品和批次；有阻塞时，下方表格列出商品、原因与详细位置。返回“批次审核”修正并保存后，再来重新导出。', result: '区分商品处理完成和平台文件校验通过。' },
    { target: '#workspace-result-files .el-table__header-wrapper', title: '预览和下载产物', description: `文件列表提供表格、报告等产物的在线预览和下载。${domestic ? 'ZIP 不支持在线预览；小红书 ZIP 标记“需刷新”时，要先重新导出才能下载。' : '先预览表格和校验报告，确认内容符合当前平台模板后再下载。'}`, result: '核对文件内容和导出状态后交付。' },
  ]
  return [
    { ...batchGuide[1], title: '已有资料：导入文件' },
    { ...batchGuide[1], target: '#workspace-process', title: '只有图片：商品处理', description: `每张图片创建一个商品。同一商品只上传一张主图；处理后可在商品表单的图片区自行导入更多参考图。识别结果回填${guide.processing}，需要人工核对。` },
    { target: '.import-monitor-heading', title: '等待解析并核对提示', description: '“文件解析”的“查看详情”可查看缺失字段、主体警告和失败原因。尚无导入记录时可先了解流程，完成教学后导入资料。', result: '所有导入记录完成，再继续运行。' },
    { target: '.product-form-heading', title: guide.product, description: guide.fields, result: '左侧切换商品，按当前模板逐项确认。' },
    ...(guide.translation ? [{ target: '#workspace-translate', title: guide.translation, description: guide.translationHelp, result: '英文文案正确，失败提示已处理。' }] : []),
    { target: '#workspace-pricing-heading', title: '确认价格模式与售价', description: `${guide.pricing} 定价方式在每个 SKU 售价旁切换，对当前商品的全部 SKU 生效；公式参数也位于 SKU 区域。`, result: '价格模式、货币与 SKU 售价符合预期。' },
    ...(templateKey === 'amazon-us-v1' ? [{ target: '#workspace-listing-heading', title: '检查 Amazon 英文 Listing', description: '检查英文标题、五点描述、产品描述和搜索词。补全文案后仍需人工复核，内容只能包含已确认的商品事实；修改后与基础信息一并保存。', result: '英文 Listing 可用于本次导出。' }] : []),
    { target: '#workspace-sku-heading', title: '维护 SKU 与变体', description: guide.sku, result: '变体、规格、价格和库存正确。' },
    { target: '#workspace-assets-heading', title: '补充和调整图片资产', description: '点击各图片分组的“新增图片”补充同一商品的参考图。核对图片角色、SKU 绑定和主图选择；错误图片可移除，操作后记得保存草稿。运行后生成图在“结果中心”查看。', result: '图片与当前商品及变体对应。' },
    { ...batchGuide[2], target: '#workspace-bulk-edit', title: '批量修改商品', description: '选择部分或全部商品，可搜索字段并统一设置标题、尺寸、颜色、SKU 规格、库存、售价和定价参数，以及当前模板的文案或平台字段。售价和 SKU 字段应用到所选商品的全部 SKU；修改售价自动切换为自定义价格。应用后点击“保存草稿”统一保存。', result: '核对所选商品与字段后应用修改。' },
    { ...batchGuide[3], description: '切换商品会保留本页修改。点击“保存草稿”统一保存；若服务器已有更新版本，先核对再载入，避免覆盖其他人的修改。离开页面时可选择保存、放弃或继续编辑。' },
    batchGuide[4],
  ]
}
