<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  ElAlert,
  ElButton,
  ElMessage,
  ElMessageBox,
  ElTable,
  ElTableColumn,
  ElTag,
} from 'element-plus'
import { ArrowRight, ImagePlus, RefreshCw, Trash2 } from 'lucide-vue-next'
import { useRouter } from 'vue-router'
import { api, type ManagedFile, type SingleImageJob } from '../api/client'

const router = useRouter()
const jobs = ref<SingleImageJob[]>([])
const loading = ref(false)
const loadError = ref(false)
const deletingId = ref('')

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

function statusType(status: string): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'completed') return 'success'
  if (status === 'failed') return 'danger'
  if (status === 'partial') return 'warning'
  return 'info'
}

function formatDate(value?: string | null) {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

function resultCount(job: SingleImageJob) {
  return `${job.result.images_ok ?? 0} / 6`
}

async function loadJobs() {
  loading.value = true
  loadError.value = false
  try {
    jobs.value = await api.listSingleImageJobs()
  } catch (error) {
    loadError.value = true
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

onMounted(loadJobs)
</script>

<template>
  <section class="page single-image-home-page">
    <header class="page-header">
      <div><h1>单图生图</h1><p>查看历史任务，或创建新的商品图生成任务</p></div>
      <div class="header-actions">
        <el-button :icon="RefreshCw" circle title="刷新历史任务" :loading="loading" @click="loadJobs" />
        <el-button type="primary" :icon="ImagePlus" @click="createJob">新建任务</el-button>
      </div>
    </header>

    <div class="metric-strip single-image-metrics">
      <div><span>历史任务</span><strong>{{ jobs.length }}</strong></div>
      <div><span>已完成</span><strong>{{ completedCount }}</strong></div>
      <div><span>进行中</span><strong>{{ runningCount }}</strong></div>
    </div>

    <el-alert v-if="loadError" title="历史任务加载失败，请检查 API 服务后重试" type="error" show-icon :closable="false" />
    <el-table v-loading="loading" :data="jobs" class="data-table single-image-history-table" empty-text="尚无历史生图任务" @row-click="openJob">
      <el-table-column label="商品图" width="92">
        <template #default="scope">
          <img v-if="inputFile(asSingleImageJob(scope.row))" class="history-thumb" :src="inputFile(asSingleImageJob(scope.row))!.url" alt="商品主图" />
          <span v-else class="history-thumb-empty">暂无</span>
        </template>
      </el-table-column>
      <el-table-column label="任务" min-width="250">
        <template #default="scope">
          <strong class="history-title">{{ scope.row.product_name || scope.row.product_title || '未命名商品' }}</strong>
          <small class="history-id">{{ scope.row.id }}</small>
        </template>
      </el-table-column>
      <el-table-column label="来源" width="120">
        <template #default="scope">{{ scope.row.product_source === 'taobao' ? '淘宝源' : '亚马逊源' }}</template>
      </el-table-column>
      <el-table-column label="状态" width="132">
        <template #default="scope"><el-tag effect="plain" :type="statusType(scope.row.status)">{{ statusLabel[scope.row.status] ?? scope.row.status }}</el-tag></template>
      </el-table-column>
      <el-table-column label="结果" width="100">
        <template #default="scope">{{ resultCount(asSingleImageJob(scope.row)) }}</template>
      </el-table-column>
      <el-table-column label="创建时间" width="180">
        <template #default="scope">{{ formatDate(scope.row.created_at) }}</template>
      </el-table-column>
      <el-table-column width="112" align="right">
        <template #default="scope">
          <div class="table-actions">
            <el-button :icon="ArrowRight" circle title="打开任务" @click.stop="openJob(asSingleImageJob(scope.row))" />
            <el-button
              :icon="Trash2"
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
  </section>
</template>
