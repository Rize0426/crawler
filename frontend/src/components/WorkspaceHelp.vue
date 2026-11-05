<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElButton, ElDialog, ElTour, ElTourStep } from 'element-plus'
import { BookOpen, Route } from 'lucide-vue-next'

const props = defineProps<{ amazon: boolean }>()
const emit = defineEmits<{ start: [] }>()
const documentationOpen = ref(false)
const tourOpen = ref(false)
const current = ref(0)
const steps = computed(() => [
  { target: '#workspace-import', title: '1. 已有资料：导入文件', description: '有 TXT、JSON、DOCX 或压缩包时使用。散装文件合并为一个商品，每个压缩包独立形成一个商品。这里只解析资料，不生成图片。' },
  { target: '#workspace-process', title: '2. 只有图片：商品处理', description: `和导入文件二选一即可。同一商品的多张图片一起上传；多个不同商品选择“每张图片一个商品”。识别商品事实并生成白底主图，回填${props.amazon ? ' Amazon 英文 Listing、尺寸和 SKU 规格' : '当前妙手模板字段'}。` },
  { target: '.import-monitor', title: '3. 等待解析并核对提示', description: '文件状态集中在“文件解析”。点击“查看详情”查看缺失字段、主体警告和重试入口。失败任务需重试或删除后才能运行；收起提示不会解除阻塞。' },
  { target: '.review-layout', title: '4. 选择商品，核对表单', description: `从左侧选择商品，核对标题、尺寸、SKU 和图片角色。${props.amazon ? 'Amazon 还需填写实际类目 ID、品牌 ID、重量、售价和库存；图片不能证明的信息不会自动编造。' : '请确认商品属性和定价所需尺寸。'}多个商品需逐个核对。` },
  { target: '#workspace-save', title: '5. 保存当前商品草稿', description: '修改表单后点此保存。只保存当前选中的商品，不启动生图，也不等于确认整批商品。切换商品前先保存当前修改。' },
  { target: '#workspace-run', title: '6. 核对完成后，确认并运行', description: '此按钮会保存当前商品、检查整批必填项，校验通过后开始执行流水线；执行期间不能编辑输入。教学引导不会替你提交或运行。' },
  { target: '#tab-results', title: '7. 查看执行进度与结果', description: '运行后到“执行进度”跟踪任务，再到“结果中心”预览、重试和下载。主体复核不确定或失败时不会自动发布，先核对提示再处理。' },
])
function target(selector: string) {
  return () => document.querySelector<HTMLElement>(selector) ?? document.querySelector<HTMLElement>('.workspace-actions')
}
function startTour() {
  documentationOpen.value = false
  emit('start')
  current.value = 0
  tourOpen.value = true
}
</script>

<template>
  <div class="workspace-help">
    <el-button :icon="BookOpen" title="操作文档" aria-label="操作文档" @click="documentationOpen = true"><span class="workspace-help-label">操作文档</span></el-button>
    <el-button :icon="Route" title="实操教学" aria-label="实操教学" @click="startTour"><span class="workspace-help-label">实操教学</span></el-button>
  </div>
  <el-dialog v-model="documentationOpen" title="工作台操作文档" width="min(760px, 94vw)" class="workspace-help-dialog">
    <div class="workspace-help-content">
      <section><h3>从资料到可下载结果</h3><p>准备商品 → 核对与保存 → 确认并运行 → 查看进度 → 下载结果</p></section>
      <section v-for="step in steps" :key="step.title"><h3>{{ step.title }}</h3><p>{{ step.description }}</p></section>
      <section><h3>常见问题</h3><p>运行按钮不可用：检查文件是否仍在解析、是否有失败任务，或批次是否正在执行。缺少必填项会在运行前给出清单。</p><p>解析完成不代表事实全部正确。低置信度、尺寸和主体归属仍需人工确认。保存草稿不启动任务；重新导出也不会重新生图。</p><p>旧批次保留原数据源，不会被界面调整自动改写；新建任务统一使用亚马逊源，图片文案语言单独设置。</p></section>
    </div>
    <template #footer><el-button @click="documentationOpen = false">关闭</el-button><el-button type="primary" :icon="Route" @click="startTour">开始实操教学</el-button></template>
  </el-dialog>
  <el-tour v-model="tourOpen" v-model:current="current" :target-area-clickable="false" :content-style="{ width: '360px', maxWidth: 'calc(100vw - 32px)' }" placement="bottom" close-on-press-escape>
    <el-tour-step v-for="(step, index) in steps" :key="step.title" :target="target(step.target)" :title="step.title" :description="step.description" :prev-button-props="{ children: '上一步' }" :next-button-props="{ children: index === steps.length - 1 ? '完成教学' : '下一步' }" />
  </el-tour>
</template>
