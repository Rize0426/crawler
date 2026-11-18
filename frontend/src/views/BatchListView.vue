<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { useRouter } from 'vue-router'
import {
  ElAlert,
  ElButton,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElSegmented,
  ElSelect,
  ElTable,
  ElTableColumn,
} from 'element-plus'
import { ArrowRight, Boxes, FileSpreadsheet, Package, Plus, RefreshCw, Trash2 } from 'lucide-vue-next'
import { api, type BatchSummary } from '../api/client'
import PageHeader from '../components/PageHeader.vue'
import StatCard from '../components/StatCard.vue'
import StatusBadge from '../components/StatusBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import WorkspaceHelp from '../components/WorkspaceHelp.vue'

const router = useRouter()
const queryClient = useQueryClient()
const dialogVisible = ref(false)
const createTourOpen = ref(false)
const batchName = ref('')
const productSource = 'amazon' as const
const imageTextLanguage = ref<'zh-CN' | 'en'>('en')
const templateKey = ref('amazon-us-v1')
watch(templateKey, (key) => {
  if (key === 'amazon-us-v1') imageTextLanguage.value = 'en'
  if (key === 'douyin-miaoshou-v1') imageTextLanguage.value = 'zh-CN'
  if (key === 'miaoshou-crossborder-v1') imageTextLanguage.value = 'en'
})
const pageSize = 50
const batches = useInfiniteQuery({
  queryKey: ['batches', 'paged'],
  queryFn: ({ pageParam }) => api.listBatches(pageSize + 1, pageParam),
  initialPageParam: 0,
  getNextPageParam: (page, pages) => page.length > pageSize ? pages.length * pageSize : undefined,
})
const batchRows = computed(() => batches.data.value?.pages.flatMap((page) => page.slice(0, pageSize)) ?? [])
const templates = useQuery({ queryKey: ['platform-templates'], queryFn: api.listPlatformTemplates })
const createBatch = useMutation({
  mutationFn: () => api.createBatch({
    name: batchName.value.trim(), product_source: productSource,
    image_text_language: imageTextLanguage.value, template_key: templateKey.value,
  }),
  onSuccess: async (batch) => {
    dialogVisible.value = false
    batchName.value = ''
    await queryClient.invalidateQueries({ queryKey: ['batches'] })
    await router.push(`/batches/${batch.id}`)
  },
})
function submitBatch() {
  if (!batchName.value.trim() || createBatch.isPending.value || !templates.data.value?.some(item => item.key === templateKey.value)) return
  createBatch.mutate()
}

async function removeBatch(batch: BatchSummary) {
  try {
    await ElMessageBox.confirm(
      `将删除批次“${batch.name}”及其导入文件、商品草稿和产物。此操作不可撤销。`,
      '删除批次',
      { confirmButtonText: '删除', cancelButtonText: '取消', confirmButtonClass: 'el-button--danger', type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await api.deleteBatch(batch.id)
    await queryClient.invalidateQueries({ queryKey: ['batches'] })
    ElMessage.success('批次已删除')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '批次删除失败')
  }
}

function asBatchSummary(row: unknown): BatchSummary {
  return row as BatchSummary
}

const statusLabel: Record<string, string> = {
  draft: '草稿', parsing: '解析中', ready: '待执行', queued: '排队中', running: '执行中',
  completed: '已完成', completed_with_blockers: '部分完成', failed: '失败', cancelled: '已取消',
}
const templateLabel: Record<string, string> = {
  'amazon-us-v1': 'Amazon 美国站 · 当前模板',
  'douyin-miaoshou-v1': '妙手模板（支持抖音抖店、小红书千帆）',
  'miaoshou-crossborder-v1': '跨境电商 · 妙手英文模板',
}
const productSourceLabel: Record<string, string> = { amazon: '亚马逊源', taobao: '淘宝源' }
const imageLanguageLabel: Record<string, string> = { en: 'English', 'zh-CN': '中文' }

function textColumnWidth(values: string[], min: number, max: number) {
  const widest = values.reduce((current, value) => Math.max(current, Array.from(value).reduce(
    (width, character) => width + ((character.codePointAt(0) ?? 0) > 0xff ? 14 : 8),
    0,
  )), 0)
  return Math.min(max, Math.max(min, Math.ceil(widest + 36)))
}

const batchNameWidth = computed(() => textColumnWidth(
  ['批次', ...batchRows.value.map((batch) => batch.name)],
  112,
  280,
))
const templateWidth = computed(() => textColumnWidth(
  ['目标模板', ...batchRows.value.map((batch) => templateLabel[batch.template_key] ?? batch.template_key)],
  156,
  236,
))
</script>

<template>
  <section class="page">
    <PageHeader title="批次管理">
      <WorkspaceHelp context="batch-home" />
      <el-button :icon="RefreshCw" :loading="batches.isFetching.value" @click="batches.refetch()">刷新</el-button>
      <el-button id="batch-create" type="primary" :icon="Plus" @click="dialogVisible = true">新建批次</el-button>
    </PageHeader>

    <div id="batch-summary" class="metric-strip">
      <StatCard label="已加载批次" :value="batchRows.length" :icon="Boxes" tone="blue" :loading="batches.isLoading.value" />
      <StatCard label="其中商品数" :value="batchRows.reduce((sum, item) => sum + item.product_count, 0)" :icon="Package" :loading="batches.isLoading.value" />
      <StatCard label="其中 SKU" :value="batchRows.reduce((sum, item) => sum + item.sku_count, 0)" :icon="FileSpreadsheet" :loading="batches.isLoading.value" />
    </div>

    <el-alert v-if="batches.isError.value" title="批次加载失败，请检查 API 服务后重试" :description="batches.error.value?.message" type="error" show-icon :closable="false" />
    <div class="collection-heading"><h2 id="batch-history-heading">批次记录 <span class="count-label">{{ batchRows.length }}</span></h2></div>
    <el-table v-loading="batches.isLoading.value" :data="batchRows" class="data-table batch-table" :fit="true" empty-text="尚无批次" @row-click="(row: BatchSummary) => router.push(`/batches/${row.id}`)">
      <template #empty><EmptyState :icon="Boxes" :title="batches.isError.value ? '暂时无法获取批次' : '创建你的第一个生产批次'" :description="batches.isError.value ? '请检查服务后重新加载。' : '集中整理商品、SKU 与图片，完成物料生产与数据包交付。'"><el-button v-if="!batches.isError.value" type="primary" :icon="Plus" @click="dialogVisible = true">新建批次</el-button><el-button v-else :icon="RefreshCw" @click="batches.refetch()">重新加载</el-button></EmptyState></template>
      <el-table-column prop="name" label="批次" :min-width="batchNameWidth" show-overflow-tooltip><template #default="scope"><div class="batch-name-cell"><span class="batch-glyph"><Boxes :size="16" /></span><router-link class="table-name" :to="`/batches/${scope.row.id}`" @click.stop>{{ scope.row.name }}</router-link></div></template></el-table-column>
      <el-table-column label="状态" min-width="104">
        <template #default="scope"><StatusBadge :status="scope.row.status" :label="statusLabel[scope.row.status] ?? scope.row.status" /></template>
      </el-table-column>
      <el-table-column prop="product_count" label="商品/SPU" min-width="88" align="right" />
      <el-table-column prop="sku_count" label="SKU 行" min-width="82" align="right" />
      <el-table-column label="数据源" min-width="92"><template #default="scope"><span class="source-label">{{ productSourceLabel[scope.row.product_source] ?? scope.row.product_source }}</span></template></el-table-column>
      <el-table-column label="图片文案" min-width="96"><template #default="scope">{{ imageLanguageLabel[scope.row.image_text_language] ?? scope.row.image_text_language }}</template></el-table-column>
      <el-table-column label="目标模板" :min-width="templateWidth" show-overflow-tooltip><template #default="scope">{{ templateLabel[scope.row.template_key] ?? scope.row.template_key }}</template></el-table-column>
      <el-table-column label="操作" width="110" align="right" fixed="right">
        <template #default="scope"><div class="table-actions"><el-button class="danger-action" :icon="Trash2" circle title="删除批次" aria-label="删除批次" @click.stop="removeBatch(asBatchSummary(scope.row))" /><el-button :icon="ArrowRight" circle title="打开批次" aria-label="打开批次" @click.stop="router.push(`/batches/${scope.row.id}`)" /></div></template>
      </el-table-column>
    </el-table>
    <el-button v-if="batches.hasNextPage.value" :icon="ArrowRight" :loading="batches.isFetchingNextPage.value" @click="batches.fetchNextPage()">加载更多</el-button>

    <el-dialog v-model="dialogVisible" title="新建批次" width="420px" class="batch-create-dialog" :close-on-click-modal="false" :close-on-press-escape="!createTourOpen && !createBatch.isPending.value" :show-close="!createBatch.isPending.value">
      <WorkspaceHelp context="batch-create" @active="createTourOpen = $event" />
      <el-form label-position="top" :disabled="createBatch.isPending.value" @submit.prevent="submitBatch">
        <el-alert v-if="createBatch.isError.value" :title="createBatch.error.value?.message ?? '批次创建失败'" type="error" show-icon :closable="false" />
        <el-form-item label="批次名称" for="batch-name" required><el-input id="batch-name" v-model="batchName" autofocus maxlength="120" placeholder="例如：秋冬家居 · 第一期" /></el-form-item>
        <el-form-item label="商品数据源" required>
          <div class="fixed-product-source"><Package :size="16" />亚马逊源</div>
        </el-form-item>
        <el-form-item label="生成图片文案" required>
          <el-segmented v-model="imageTextLanguage" :disabled="templateKey !== 'amazon-us-v1'" :options="[{ label: '中文', value: 'zh-CN' }, { label: 'English', value: 'en' }]" />
        </el-form-item>
        <el-form-item label="目标平台模板" for="batch-template" required>
          <el-select id="batch-template" v-model="templateKey" style="width: 100%" :loading="templates.isLoading.value">
            <el-option v-for="item in templates.data.value ?? []" :key="item.key" :label="item.label" :value="item.key" />
          </el-select>
        </el-form-item>
        <el-alert v-if="templates.isError.value" title="平台模板加载失败，请重试" type="error" show-icon :closable="false"><el-button text @click="templates.refetch()">重新加载</el-button></el-alert>
      </el-form>
      <template #footer>
        <el-button :disabled="createBatch.isPending.value" @click="dialogVisible = false">取消</el-button>
        <el-button id="batch-submit" type="primary" :loading="createBatch.isPending.value" :disabled="!batchName.trim() || !templates.data.value?.some(item => item.key === templateKey)" @click="submitBatch">创建</el-button>
      </template>
    </el-dialog>
  </section>
</template>
