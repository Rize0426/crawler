<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  ElAlert,
  ElButton,
  ElMessage,
  ElMessageBox,
  ElTable,
  ElTableColumn,
} from 'element-plus'
import { ArrowRight, CheckCircle2, Clock3, Images, ImagePlus, RefreshCw, Trash2 } from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { api, type ManagedFile, type SingleImageJob } from '../api/client'
import PageHeader from '../components/PageHeader.vue'
import StatCard from '../components/StatCard.vue'
import StatusBadge from '../components/StatusBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import WorkspaceHelp from '../components/WorkspaceHelp.vue'

const router = useRouter()
const jobs = ref<SingleImageJob[]>([])
const loading = ref(false)
const loadError = ref(false)
const loadErrorMessage = ref('')
const deletingId = ref('')
const pageSize = 50
const hasMore = ref(false)

const statusLabel: Record<string, string> = {
  queued: '排队中', recognizing: '识别商品', waiting_rate_limit: '等待视觉服务', collecting: '采集参考素材',
  selecting_references: '筛选参考图', generating: '生成图片', uploading: '上传 OSS',
  completed: '已完成', partial: '部分完成', failed: '失败', cancelled: '已取消',
}

const terminalStatuses = new Set(['completed', 'partial', 'failed', 'cancelled'])
const completedCount = computed(() => jobs.value.filter((job) => job.status === 'completed').length)
const runningCount = computed(() => jobs.value.filter((job) => !terminalStatuses.has(job.status)).length)

function asSingleImageJob(row: unknown): SingleImageJob {
  return row as SingleImageJob
}

function inputFile(job: SingleImageJob): ManagedFile | undefined {
  return job.files.find((file) => file.kind === 'input')
}

function formatDate(value?: string | null) {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function resultCount(job: SingleImageJob) {
  return `${job.result.images_ok ?? 0} / 6`
}

async function loadJobs(append = false) {
  if (loading.value) return
  loading.value = true
  loadError.value = false
  try {
    const page = await api.listSingleImageJobs(pageSize + 1, append ? jobs.value.length : 0)
    hasMore.value = page.length > pageSize
    jobs.value = append ? [...jobs.value, ...page.slice(0, pageSize)] : page.slice(0, pageSize)
  } catch (error) {
    loadError.value = true
    loadErrorMessage.value = error instanceof Error ? error.message : '历史任务加载失败'
    ElMessage.error(error instanceof Error ? error.message : '历史任务加载失败')
  } finally {
    loading.value = false
  }
}

function createJob() {
  localStorage.removeItem('single-image-job-id')
  router.push({ name: 'single-image-new' })
}

function openJob(job: SingleImageJob) {
  localStorage.setItem('single-image-job-id', job.id)
  router.push({ name: 'single-image-job', params: { jobId: job.id } })
}

async function removeJob(job: SingleImageJob) {
  try {
    await ElMessageBox.confirm('删除后将清理本任务的输入图、参考图和生成结果，此操作不可撤销。', '删除生图任务', {
      confirmButtonText: '删除', confirmButtonClass: 'el-button--danger', cancelButtonText: '取消', type: 'warning',
    })
  } catch {
    return
  }
  deletingId.value = job.id
  try {
    await api.deleteSingleImageJob(job.id)
    jobs.value = jobs.value.filter((item) => item.id !== job.id)
    if (localStorage.getItem('single-image-job-id') === job.id) localStorage.removeItem('single-image-job-id')
    ElMessage.success('生图任务已删除')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '任务删除失败')
  } finally {
    deletingId.value = ''
  }
}

onMounted(() => loadJobs())
</script>

<template>
  <section class="page single-image-home-page">
    <PageHeader title="单图生图">
      <WorkspaceHelp context="single-home" />
      <el-button :icon="RefreshCw" title="刷新历史任务" :loading="loading" @click="loadJobs()">刷新</el-button>
      <el-button id="single-create" type="primary" :icon="ImagePlus" @click="createJob">新建任务</el-button>
    </PageHeader>

    <div id="single-summary" class="metric-strip single-image-metrics">
      <StatCard label="已加载任务" :value="jobs.length" :icon="Images" tone="blue" :loading="loading" />
      <StatCard label="其中已完成" :value="completedCount" :icon="CheckCircle2" tone="green" :loading="loading" />
      <StatCard label="其中进行中" :value="runningCount" :icon="Clock3" :loading="loading" />
    </div>

    <el-alert v-if="loadError" title="历史任务加载失败，请检查 API 服务后重试" :description="loadErrorMessage" type="error" show-icon :closable="false" />
    <div class="collection-heading"><h2 id="single-history-heading">生成记录 <span class="count-label">{{ jobs.length }}</span></h2></div>
    <el-table v-loading="loading" :data="jobs" class="data-table single-image-history-table" empty-text="尚无历史生图任务" @row-click="openJob">
      <template #empty><EmptyState :icon="Images" :title="loadError ? '暂时无法获取任务' : '还没有生图任务'" :description="loadError ? '请检查服务后重新加载。' : '上传商品主图，开始生产商品视觉素材。'"><el-button v-if="!loadError" type="primary" :icon="ImagePlus" @click="createJob">新建任务</el-button><el-button v-else :icon="RefreshCw" @click="loadJobs()">重新加载</el-button></EmptyState></template>
      <el-table-column label="商品图" width="92">
        <template #default="scope">
          <img v-if="inputFile(asSingleImageJob(scope.row))" class="history-thumb" :src="inputFile(asSingleImageJob(scope.row))!.url" alt="商品主图" />
          <span v-else class="history-thumb-empty">暂无</span>
        </template>
      </el-table-column>
      <el-table-column label="任务" min-width="250">
        <template #default="scope">
          <router-link class="history-title table-name" :to="{ name: 'single-image-job', params: { jobId: scope.row.id } }" :title="scope.row.product_name || scope.row.product_title || '未命名商品'" @click.stop>{{ scope.row.product_name || scope.row.product_title || '未命名商品' }}</router-link>
          <small class="history-id">{{ scope.row.id }}</small>
        </template>
      </el-table-column>
      <el-table-column label="来源" width="120">
        <template #default="scope"><span class="source-label">{{ scope.row.product_source === 'taobao' ? '淘宝源' : '亚马逊源' }}</span></template>
      </el-table-column>
      <el-table-column label="状态" width="132">
        <template #default="scope"><StatusBadge :status="scope.row.status" :label="statusLabel[scope.row.status] ?? scope.row.status" /></template>
      </el-table-column>
      <el-table-column label="结果" width="100">
        <template #default="scope">{{ resultCount(asSingleImageJob(scope.row)) }}</template>
      </el-table-column>
      <el-table-column label="创建时间" width="180">
        <template #default="scope">{{ formatDate(scope.row.created_at) }}</template>
      </el-table-column>
      <el-table-column label="操作" width="112" align="right" fixed="right">
        <template #default="scope">
          <div class="table-actions">
            <el-button :icon="ArrowRight" circle title="打开任务" aria-label="打开任务" @click.stop="openJob(asSingleImageJob(scope.row))" />
            <el-button
              :icon="Trash2"
              class="danger-action"
              aria-label="删除任务"
              circle
              :title="terminalStatuses.has(scope.row.status) ? '删除任务' : '进行中的任务请先取消'"
              :disabled="!terminalStatuses.has(scope.row.status)"
              :loading="deletingId === scope.row.id"
              @click.stop="removeJob(asSingleImageJob(scope.row))"
            />
          </div>
        </template>
      </el-table-column>
    </el-table>
    <el-button v-if="hasMore" :icon="ArrowRight" :loading="loading" @click="loadJobs(true)">加载更多</el-button>
  </section>
</template>
