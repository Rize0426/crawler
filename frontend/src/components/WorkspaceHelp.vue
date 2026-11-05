<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { ElButton, ElDialog, ElSegmented, ElTour, ElTourStep } from 'element-plus'
import { BookOpen, Route } from 'lucide-vue-next'

type HelpContext = 'workspace' | 'batch-home' | 'batch-create' | 'single-home' | 'single-create' | 'single-job'
const props = withDefaults(defineProps<{ amazon?: boolean; context?: HelpContext }>(), { amazon: false, context: 'workspace' })
const emit = defineEmits<{ start: [] }>()
const documentationOpen = ref(false)
const tourOpen = ref(false)
const current = ref(0)
const largeText = ref(false)
const readingMode = ref('步骤教学')
const single = computed(() => props.context.startsWith('single'))
const title = computed(() => props.context === 'workspace' ? '工作台操作文档' : single.value ? '单图生图使用指南' : '批次任务使用指南')
const introduction = computed(() => single.value
  ? '一张商品主图，生成两张商品主图和四张详情图。适合先制作单个商品的视觉素材。'
  : '集中核对多个商品的表单、价格与图片，生成适用于目标平台的导入文件。')
const workspaceSteps = computed(() => [
  { target: '#workspace-import', title: '已有资料：导入文件', description: '有 TXT、JSON、DOCX 或压缩包时使用。散装文件合并为一个商品，每个压缩包独立形成一个商品。这里只解析资料，不生成图片。', result: '在左侧商品列表看到解析后的商品。' },
  { target: '#workspace-process', title: '只有图片：商品处理', description: `每张图片创建一个商品。同一商品只上传一张主图；处理完成后，可在下方商品表单的图片区自行导入更多参考图。系统识别商品并回填${props.amazon ? ' Amazon 英文 Listing、尺寸和 SKU 规格' : '当前妙手模板字段'}。`, result: '白底主图和识别字段回填到商品表单。' },
  { target: '.import-monitor', title: '等待解析并核对提示', description: '点击“文件解析”的“查看详情”，查看缺失字段、主体警告和失败原因。失败记录需重试或删除后才能运行。', result: '所有导入记录完成，再继续运行。' },
  { target: '.review-layout', title: '选择商品，核对表单', description: '左侧切换商品，核对标题、尺寸、库存与图片角色。点击“批量修改”选择商品和字段，再应用修改。Amazon 默认自定义价格；妙手默认公式定价，导入文件自带价格会保留。', result: '需要改价时勾选“自定义价格”，在 SKU 中填写售价。' },
  { target: '#workspace-save', title: '统一保存商品草稿', description: '切换商品会保留修改。点击“保存草稿”统一保存所有修改过的商品；未保存的商品有标记。离开页面或切换结果页时会提醒保存。', result: '看到“全部修改已保存”，即可继续下一步。' },
  { target: '#workspace-run', title: '核对完成后，确认并运行', description: '完成核对后点击“确认并运行”。系统先保存并校验整批商品；按提示补齐必填项后再运行。执行期间表单锁定。教学引导不会替你提交或运行。', result: '进入执行进度，查看每个商品当前阶段。' },
  { target: '#tab-results', title: '查看执行进度与结果', description: '到结果中心预览图片、重试失败项，再下载导入文件。妙手支持抖音抖店 XLSX 和小红书千帆 ZIP。小红书商品字段留空时继承公共信息，模板尺码默认 XL、重量默认 1000g。', result: '保存表单修改后重新导出，下载最新文件。' },
])
const batchSteps = [
  { target: '#batch-create', title: '新建批次', description: '点击“新建批次”，填写便于识别的批次名称，选择目标平台模板。此时只创建草稿，不启动生图。', result: '创建后进入批次工作台。' },
  { target: '.batch-create-dialog .el-form', title: '选择平台与文案语言', description: 'Amazon 使用美国站表单；妙手模板支持抖音抖店和小红书千帆；妙手跨境使用英文模板。按模板选择需要的图片文案语言。', result: '目标模板决定后续表单字段和导出文件。' },
  { target: '.batch-table', title: '导入商品并核对', description: '有资料时选择“导入文件”；只有图片时选择“商品处理”，每张图片创建一个商品。补充参考图可在商品表单下方的图片区添加。', result: '逐个核对商品，也可选中多个商品批量修改。' },
  { target: '.batch-table', title: '保存、运行与下载', description: '点击“保存草稿”统一保存修改，再点击“确认并运行”。到执行进度查看状态，在结果中心检查图片并下载平台文件。历史批次可从下方列表重新打开。', result: '工作台内也可随时打开操作文档和实操教学。' },
]
const singleSteps = [
  { target: '#single-create', title: '准备一张商品主图', description: '在首页点击“新建任务”，上传一张清晰完整的 JPG、PNG 或 WebP 商品图。尽量使用干净背景，避免主体被遮挡。', result: '创建前就能预览所选图片。' },
  { target: '.upload-surface', title: '上传图片，核对主体', description: '在“商品原图”区域选择一张图片。单图任务一次处理一个商品；需要批量处理多个商品时使用批次任务。', result: '上传区域显示正确的商品原图。' },
  { target: '.generation-controls', title: '填写文案与生成设置', description: '选择图片文案语言；可填写商品标题、名称和已确认的商品信息，留空时系统会尝试识别。不要填写未经确认的材质、尺寸或功效。上传 OSS 打开后使用公网地址，关闭时保存在本地。', result: '核对输入后再点击“开始生成”。' },
  { target: '.generation-controls', title: '开始生成并查看进度', description: '点击“开始生成”后依次识别商品、获取参考图和生成六张图片。外部参考图不可用时，可使用用户原图继续。可在历史任务中重新打开进度。', result: '两张商品主图、四张详情图逐张显示。' },
  { target: '.single-results', title: '预览、重试与下载', description: '在任务页检查每张图片的主体和文字，下载图片或复制地址。失败的图片可单独重试；服务限流时先等待自动重试。', result: '检查六张图片后交付，保留历史任务便于回看。' },
]
const steps = computed(() => props.context === 'workspace' ? workspaceSteps.value : single.value ? singleSteps : batchSteps)
const tourSteps = computed(() => {
  if (props.context === 'batch-home') return [
    batchSteps[0],
    { ...batchSteps[1], target: '#batch-create' },
    { ...batchSteps[3], target: '.batch-table' },
  ]
  if (props.context === 'batch-create') return [
    { ...batchSteps[0], target: '.batch-create-dialog .el-input' },
    { ...batchSteps[1], target: '.batch-create-dialog .el-select' },
    { ...batchSteps[3], target: '.batch-create-dialog .el-dialog__footer' },
  ]
  if (props.context === 'single-home') return [
    singleSteps[0],
    { ...singleSteps[2], target: '#single-create' },
    { ...singleSteps[4], target: '.single-image-history-table' },
  ]
  if (props.context === 'single-create') return [
    singleSteps[1], singleSteps[2],
    { ...singleSteps[3], target: '.generation-controls > .el-button' },
  ]
  if (props.context === 'single-job') return [
    { ...singleSteps[3], target: '.job-strip' },
    { ...singleSteps[1], target: '.source-strip' },
    singleSteps[4],
  ]
  return steps.value
})
const questions = computed(() => single.value ? [
  { title: '参考图抓取失败怎么办？', description: '先看任务提示。可降级时系统使用用户主图继续生成；限流时自动等待重试。无需反复新建同一任务。' },
  { title: '只有部分图片成功？', description: '打开任务，在失败图片上点击重试。已成功图片会保留，不需要重新生成整套。' },
  { title: '图文主图使用什么模板？', description: '使用与批次任务共用的中英文图文主图模板。没有确认的材质、颜色和尺寸保持留空。' },
] : [
  { title: '运行按钮为什么不可用？', description: '检查导入文件是否仍在解析、是否有失败记录，或批次是否正在执行。先处理提示，再运行。' },
  { title: '切换商品前需要逐个保存吗？', description: '不需要。修改会在当前页面保留，点击“保存草稿”可统一保存。关闭页面前请完成保存。' },
  { title: '修改了表单，下载文件为什么没变化？', description: '先保存草稿，再到结果中心重新导出。保存草稿不会自动启动生图；重新导出不会重新生成图片。' },
  { title: '小红书公共信息怎么使用？', description: '在结果中心设置公共品牌、类目、运费模板、物流方案与退货规则。单商品字段留空时继承公共值，也可通过批量修改清空覆盖。尺码和重量在各商品表单中设置。' },
])
function target(selector: string) {
  return () => {
    const element = document.querySelector<HTMLElement>(selector)
    return element?.getClientRects().length ? element
      : document.querySelector<HTMLElement>('.batch-create-dialog, .generation-controls, .workspace-actions, .page-header')
  }
}
async function startTour() {
  documentationOpen.value = false
  emit('start')
  current.value = 0
  await nextTick()
  tourOpen.value = true
}
</script>

<template>
  <div class="workspace-help">
    <el-button :icon="BookOpen" title="操作文档" aria-label="操作文档" @click="documentationOpen = true"><span class="workspace-help-label">操作文档</span></el-button>
    <el-button :icon="Route" title="实操教学" aria-label="实操教学" @click="startTour"><span class="workspace-help-label">实操教学</span></el-button>
  </div>
  <el-dialog v-model="documentationOpen" :title="title" width="min(880px, 94vw)" class="workspace-help-dialog">
    <div class="help-reading-toolbar">
      <el-segmented v-model="readingMode" aria-label="教程内容" :options="['步骤教学', '常见问题']" />
      <el-button text :aria-pressed="largeText" @click="largeText = !largeText">{{ largeText ? '标准字号' : '大字阅读' }}</el-button>
    </div>
    <div class="workspace-help-content" :class="{ 'help-large-text': largeText }" tabindex="0" aria-label="使用指南正文">
      <header class="help-introduction"><h2>{{ single ? '从一张原图开始' : '从商品资料到平台导入' }}</h2><p>{{ introduction }}</p></header>
      <ol v-if="readingMode === '步骤教学'" class="help-step-list">
        <li v-for="(step, index) in steps" :key="step.title">
          <span class="help-step-number" aria-hidden="true">{{ String(index + 1).padStart(2, '0') }}</span>
          <div><h3>{{ step.title }}</h3><p>{{ step.description }}</p><p class="help-step-result"><strong>完成标志</strong>{{ step.result }}</p></div>
        </li>
      </ol>
      <div v-else class="help-faq"><section v-for="question in questions" :key="question.title"><h3>{{ question.title }}</h3><p>{{ question.description }}</p></section></div>
    </div>
    <template #footer><el-button @click="documentationOpen = false">关闭</el-button><el-button type="primary" :icon="Route" @click="startTour">开始实操教学</el-button></template>
  </el-dialog>
  <el-tour v-model="tourOpen" v-model:current="current" :target-area-clickable="false" :content-style="{ width: '380px', maxWidth: 'calc(100vw - 32px)', fontSize: '15px', lineHeight: '1.8' }" placement="bottom" close-on-press-escape>
    <el-tour-step v-for="(step, index) in tourSteps" :key="step.title" :target="target(step.target)" :title="`${index + 1}. ${step.title}`" :description="step.description" :prev-button-props="{ children: '上一步' }" :next-button-props="{ children: index === tourSteps.length - 1 ? '完成教学' : '下一步' }" />
  </el-tour>
</template>
