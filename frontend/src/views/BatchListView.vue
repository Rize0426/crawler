<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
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
  ElTag,
} from 'element-plus'
import { ArrowRight, Plus, RefreshCw, Trash2 } from 'lucide-vue-next'
import { api, type BatchSummary } from '../api/client'

const router = useRouter()
const queryClient = useQueryClient()
const dialogVisible = ref(false)
const batchName = ref('')
const productSource = ref<'amazon' | 'taobao'>('amazon')
const imageTextLanguage = ref<'zh-CN' | 'en'>('en')
const templateKey = ref('amazon-us-v1')
watch(templateKey, (key) => {
  if (key === 'douyin-miaoshou-v1') imageTextLanguage.value = 'zh-CN'
  if (key === 'miaoshou-crossborder-v1') imageTextLanguage.value = 'en'
})
const batches = useQuery({ queryKey: ['batches'], queryFn: api.listBatches })
const templates = useQuery({ queryKey: ['platform-templates'], queryFn: api.listPlatformTemplates })
const createBatch = useMutation({
  mutationFn: () => api.createBatch({
    name: batchName.value.trim(), product_source: productSource.value,
    image_text_language: imageTextLanguage.value, template_key: templateKey.value,
  }),
  onSuccess: async (batch) => {
    dialogVisible.value = false
    batchName.value = ''
    await queryClient.invalidateQueries({ queryKey: ['batches'] })
    await router.push(`/batches/${batch.id}`)
  },
})

async function removeBatch(batch: BatchSummary) {
  await ElMessageBox.confirm(
    `将删除批次“${batch.name}”及其导入文件、商品草稿和产物。此操作不可撤销。`,
    '删除批次',
    { confirmButtonText: '删除', confirmButtonClass: 'el-button--danger', type: 'warning' },
  )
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
  'douyin-miaoshou-v1': '抖音 · 妙手模板 v1',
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
  ['批次', ...(batches.data.value ?? []).map((batch) => batch.name)],
  112,
  280,
))
const templateWidth = computed(() => textColumnWidth(
  ['目标模板', ...(batches.data.value ?? []).map((batch) => templateLabel[batch.template_key] ?? batch.template_key)],
  156,
  236,
))
</script>

<template>
  <section class="page">
    <header class="page-header">
      <div><h1>批次管理</h1><p>创建、审核并执行商品批次</p></div>
      <div class="header-actions">
        <el-button :icon="RefreshCw" circle title="刷新" @click="batches.refetch()" />
        <el-button type="primary" :icon="Plus" @click="dialogVisible = true">新建批次</el-button>
      </div>
    </header>

    <div class="metric-strip">
      <div><span>批次数</span><strong>{{ batches.data.value?.length ?? 0 }}</strong></div>
      <div><span>商品数</span><strong>{{ batches.data.value?.reduce((sum, item) => sum + item.product_count, 0) ?? 0 }}</strong></div>
      <div><span>SKU 行数</span><strong>{{ batches.data.value?.reduce((sum, item) => sum + item.sku_count, 0) ?? 0 }}</strong></div>
    </div>

    <el-alert v-if="batches.isError.value" title="批次加载失败，请检查 API 服务后重试" type="error" show-icon :closable="false" />
    <el-table v-loading="batches.isLoading.value" :data="batches.data.value ?? []" class="data-table batch-table" :fit="true" empty-text="尚无批次" @row-click="(row: BatchSummary) => router.push(`/batches/${row.id}`)">
      <el-table-column prop="name" label="批次" :min-width="batchNameWidth" show-overflow-tooltip />
      <el-table-column label="状态" min-width="104">
        <template #default="scope"><el-tag effect="plain">{{ statusLabel[scope.row.status] ?? scope.row.status }}</el-tag></template>
      </el-table-column>
      <el-table-column prop="product_count" label="商品/SPU" min-width="88" />
      <el-table-column prop="sku_count" label="SKU 行" min-width="82" />
      <el-table-column label="数据源" min-width="92"><template #default="scope">{{ productSourceLabel[scope.row.product_source] ?? scope.row.product_source }}</template></el-table-column>
      <el-table-column label="图片文案" min-width="96"><template #default="scope">{{ imageLanguageLabel[scope.row.image_text_language] ?? scope.row.image_text_language }}</template></el-table-column>
      <el-table-column label="目标模板" :min-width="templateWidth" show-overflow-tooltip><template #default="scope">{{ templateLabel[scope.row.template_key] ?? scope.row.template_key }}</template></el-table-column>
      <el-table-column width="92" align="right" fixed="right">
        <template #default="scope"><div class="table-actions"><el-button :icon="Trash2" circle title="删除批次" @click.stop="removeBatch(asBatchSummary(scope.row))" /><el-button :icon="ArrowRight" circle title="打开批次" @click.stop="router.push(`/batches/${scope.row.id}`)" /></div></template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="dialogVisible" title="新建批次" width="420px" class="batch-create-dialog">
      <el-form label-position="top" @submit.prevent="createBatch.mutate()">
        <el-form-item label="批次名称" required><el-input v-model="batchName" autofocus maxlength="120" /></el-form-item>
        <el-form-item label="商品数据源" required>
          <el-segmented v-model="productSource" :options="[{ label: '淘宝源', value: 'taobao' }, { label: '亚马逊源', value: 'amazon' }]" />
        </el-form-item>
        <el-form-item label="生成图片文案" required>
          <el-segmented v-model="imageTextLanguage" :disabled="templateKey !== 'amazon-us-v1'" :options="[{ label: '中文', value: 'zh-CN' }, { label: 'English', value: 'en' }]" />
        </el-form-item>
        <el-form-item label="目标平台模板" required>
          <el-select v-model="templateKey" style="width: 100%">
            <el-option v-for="item in templates.data.value ?? []" :key="item.key" :label="item.label" :value="item.key" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="createBatch.isPending.value" :disabled="!batchName.trim()" @click="createBatch.mutate()">创建</el-button>
      </template>
    </el-dialog>
  </section>
</template>
