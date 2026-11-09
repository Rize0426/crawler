<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  ElAlert,
  ElButton,
  ElInput,
  ElMessage,
  ElProgress,
  ElSegmented,
  ElSwitch,
  ElTag,
  ElUpload,
  type UploadInstance,
  type UploadRawFile,
  type UploadFile,
} from 'element-plus'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import { ArrowLeft, Clipboard, Download, Images, LoaderCircle, Play, RotateCcw, SlidersHorizontal, Square, Upload } from 'lucide-vue-next'
import { api, type ManagedFile, type SingleImageJob } from '../api/client'
import { copyText } from '../utils/clipboard'
import PageHeader from '../components/PageHeader.vue'
import StatusBadge from '../components/StatusBadge.vue'
import WorkspaceHelp from '../components/WorkspaceHelp.vue'
import UnsavedChangesDialog from '../components/UnsavedChangesDialog.vue'

const selectedFile = ref<File | null>(null)
const imageUpload = ref<UploadInstance | null>(null)
const unsavedDialog = ref<InstanceType<typeof UnsavedChangesDialog> | null>(null)
const localPreview = ref('')
const productSource = ref<'amazon'>('amazon')
const imageTextLanguage = ref<'zh-CN' | 'en'>('en')
const productTitle = ref('')
const productName = ref('')
const productInfo = ref('')
const uploadToOss = ref(false)
const job = ref<SingleImageJob | null>(null)
const submitting = ref(false)
const retryingSlot = ref('')
let events: EventSource | null = null
let pollTimer = 0
const route = useRoute()
const router = useRouter()

const terminalStatuses = ['completed', 'partial', 'failed', 'cancelled']
const terminal = computed(() => terminalStatuses.includes(job.value?.status ?? ''))
const hasFailedImage = computed(() => job.value?.result.images?.some((item) => !item.ok) ?? false)
const canRetryWholeJob = computed(() => (
  job.value?.status === 'failed'
  && !hasFailedImage.value
  && job.value.error_code !== 'EXTERNAL_REFERENCE_UNAVAILABLE'
))
const progress = computed(() => Number(job.value?.stage_snapshot.progress ?? (terminal.value ? 100 : 0)))
const statusLabel: Record<string, string> = {
  queued: '排队中', recognizing: '识别商品', waiting_rate_limit: '等待视觉服务', collecting: '采集参考素材',
  selecting_references: '筛选参考图', generating: '生成图片', uploading: '上传 OSS',
  completed: '已完成', partial: '部分完成', failed: '失败', cancelled: '已取消',
}
const slotLabels: Record<string, string> = {
  '00_product_main_plain': '纯白商品主图',
  '00_product_main_text': '图文商品主图',
  '01_lifestyle_atmosphere': '生活方式', '02_detail_closeup': '细节特写',
  '03_features_function': '卖点功能', '04_dimensions_specs': '尺寸规格',
}
const slots = Object.keys(slotLabels)
const productMainSlots = new Set(['00_product_main_plain', '00_product_main_text'])
const inputFile = computed(() => job.value?.files.find((item) => item.kind === 'input'))
const referenceFiles = computed(() => job.value?.files.filter((item) => item.kind === 'reference') ?? [])
const hasUnsavedInput = computed(() => !job.value && Boolean(
  selectedFile.value || productTitle.value || productName.value || productInfo.value
  || uploadToOss.value || imageTextLanguage.value !== 'en',
))
function onFileChange(file: UploadFile) {
  if (!file.raw) return
  if (!/\.(jpe?g|png|webp)$/i.test(file.raw.name) || !file.raw.size) {
    ElMessage.error('请选择非空的 JPG、PNG 或 WebP 图片')
    imageUpload.value?.clearFiles()
    return
  }
  if (localPreview.value) URL.revokeObjectURL(localPreview.value)
  selectedFile.value = file.raw
  localPreview.value = URL.createObjectURL(file.raw)
}
function replaceImage(files: File[]) {
  const replacement = files[0]
  if (!replacement) return
  imageUpload.value?.clearFiles()
  imageUpload.value?.handleStart(replacement as UploadRawFile)
}
async function confirmLeave() {
  if (job.value) return true
  if (submitting.value) return false
  if (!hasUnsavedInput.value) return true
  return await unsavedDialog.value?.ask() === 'discard'
}
function beforeUnload(event: BeforeUnloadEvent) {
  if (!hasUnsavedInput.value) return
  event.preventDefault()
  event.returnValue = ''
}
onBeforeRouteLeave(confirmLeave)
onBeforeRouteUpdate(confirmLeave)
window.addEventListener('beforeunload', beforeUnload)

function fileFor(slot: string): ManagedFile | undefined {
  return job.value?.files.find((item) => item.kind === 'generated' && item.slot === slot)
}

function resultFor(slot: string) {
  return job.value?.result.images?.find((item) => item.slot === slot)
}

function canRetrySlot(slot: string) {
  if (!job.value || !terminal.value || job.value.status === 'cancelled' || fileFor(slot)) return false
  if (resultFor(slot)?.ok === false) return true
  const interruptedSlot = job.value.stage_snapshot.failed_image_slot ?? job.value.stage_snapshot.current_image_slot
  return job.value.status === 'failed' && interruptedSlot === slot
}

function connectEvents(id: string) {
  events?.close()
  window.clearInterval(pollTimer)
  events = new EventSource(`/api/v1/single-image-jobs/${id}/events`)
  events.addEventListener('job', (event) => {
    const nextJob = JSON.parse((event as MessageEvent).data) as SingleImageJob
    job.value = nextJob
    if (terminalStatuses.includes(nextJob.status)) events?.close()
  })
  events.onerror = () => {
    events?.close()
    pollTimer = window.setInterval(async () => {
      try {
        job.value = await api.getSingleImageJob(id)
        if (terminal.value) window.clearInterval(pollTimer)
      } catch {
        window.clearInterval(pollTimer)
      }
    }, 3000)
  }
}

async function start() {
  if (!selectedFile.value || submitting.value) return
  submitting.value = true
  try {
    job.value = await api.createSingleImageJob(selectedFile.value, {
      productSource: productSource.value,
      imageTextLanguage: imageTextLanguage.value,
      productTitle: productTitle.value.trim(),
      productName: productName.value.trim(),
      productInfo: productInfo.value.trim(),
      uploadToOss: uploadToOss.value,
    })
    localStorage.setItem('single-image-job-id', job.value.id)
    await router.replace({ name: 'single-image-job', params: { jobId: job.value.id } })
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '任务提交失败')
  } finally {
    submitting.value = false
  }
}

async function retry(slot?: string) {
  // 页面内同一时间只允许一个重试请求，覆盖双击与跨槽位连续点击。
  if (!job.value || retryingSlot.value) return
  retryingSlot.value = slot ?? '*'
  try {
    await api.retrySingleImageJob(job.value.id, slot)
    job.value = await api.getSingleImageJob(job.value.id)
    connectEvents(job.value.id)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '重试失败')
  } finally {
    retryingSlot.value = ''
  }
}

async function cancel() {
  if (!job.value) return
  try {
    await api.cancelSingleImageJob(job.value.id)
    job.value = await api.getSingleImageJob(job.value.id)
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '取消失败')
  }
}

async function copyUrl(file: ManagedFile) {
  try {
    const isPublic = file.public_verified && file.public_url
    const value = isPublic ? file.public_url! : new URL(file.url, window.location.origin).href
    await copyText(value)
    ElMessage.success(isPublic ? '公网 URL 已复制' : '本地鉴权地址已复制')
  } catch {
    ElMessage.error('复制失败')
  }
}

onMounted(async () => {
  const routeJobId = route.params.jobId
  const id = typeof routeJobId === 'string' ? routeJobId : ''
  if (!id) return
  try {
    job.value = await api.getSingleImageJob(id)
    localStorage.setItem('single-image-job-id', id)
    if (!terminal.value) connectEvents(id)
  } catch {
    localStorage.removeItem('single-image-job-id')
    ElMessage.error('单图生图任务不存在或已删除')
    await router.replace({ name: 'single-image' })
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', beforeUnload)
  events?.close()
  window.clearInterval(pollTimer)
  if (localPreview.value) URL.revokeObjectURL(localPreview.value)
})
</script>

<template>
  <section class="page single-image-page">
    <UnsavedChangesDialog ref="unsavedDialog" description="尚未提交生成任务。离开后，已选择的图片、文案和设置将被清空。" />
    <PageHeader :title="job ? '单图生图任务' : '新建单图生图任务'" :description="job ? `${statusLabel[job.status] ?? job.status} · ${job.product_source === 'taobao' ? '淘宝源' : '亚马逊源'} · ${job.image_text_language === 'zh-CN' ? '中文' : 'English'}` : undefined">
      <WorkspaceHelp :context="job ? 'single-job' : 'single-create'" />
      <el-button :icon="ArrowLeft" @click="router.push({ name: 'single-image' })">返回首页</el-button>
    </PageHeader>

    <div v-if="!job" class="single-submit-layout">
      <section class="upload-surface">
        <div class="studio-section-heading"><h2><Images :size="17" />商品原图</h2><span>{{ selectedFile ? '已选择图片' : '待上传' }}</span></div>
        <el-upload ref="imageUpload" drag :auto-upload="false" :show-file-list="false" :limit="1" :disabled="submitting" accept=".jpg,.jpeg,.png,.webp" :on-change="onFileChange" :on-exceed="replaceImage">
          <img v-if="localPreview" :src="localPreview" alt="待生成商品图" />
          <div v-else class="upload-placeholder"><span class="upload-icon"><Upload :size="28" :stroke-width="1.5" /></span><strong>拖入商品主图</strong><span>或点击选择本地图片</span><small>JPG · PNG · WebP</small></div>
        </el-upload>
        <div class="upload-caption"><Images :size="14" /><span :title="selectedFile?.name">{{ selectedFile?.name ?? '商品主图' }}</span><span>{{ selectedFile ? `${(selectedFile.size / 1024).toFixed(0)} KB` : '原始素材' }}</span></div>
      </section>
      <aside class="generation-controls">
        <div class="studio-section-heading"><h2><SlidersHorizontal :size="17" />生成设置</h2></div>
        <div class="control-group"><label>商品来源</label><div class="fixed-product-source">亚马逊源</div></div>
        <div class="control-group"><label>图片文案语言</label><el-segmented v-model="imageTextLanguage" aria-label="图片文案语言" :options="[{ label: '中文', value: 'zh-CN' }, { label: 'English', value: 'en' }]" /></div>
        <div class="control-group"><label for="single-product-title">商品标题</label><el-input id="single-product-title" v-model="productTitle" maxlength="200" /></div>
        <div class="control-group"><label for="single-product-name">商品名称</label><el-input id="single-product-name" v-model="productName" maxlength="200" /></div>
        <div class="control-group"><label for="single-product-info">商品信息</label><el-input id="single-product-info" v-model="productInfo" type="textarea" :rows="4" maxlength="2000" resize="vertical" /></div>
        <div class="control-line"><span><strong>上传 OSS</strong><small>{{ uploadToOss ? '公网 HTTPS' : '本地鉴权地址' }}</small></span><el-switch v-model="uploadToOss" aria-label="上传 OSS" /></div>
        <el-button id="single-start" type="primary" size="large" :icon="Play" :disabled="!selectedFile" :loading="submitting" @click="start">开始生成</el-button>
      </aside>
    </div>

    <template v-else>
      <section class="job-strip">
        <div><span>当前阶段</span><strong><StatusBadge :status="job.status" :label="statusLabel[job.status] ?? job.status" /></strong></div>
        <div><span>生成结果</span><strong>{{ job.result.images_ok ?? 0 }} / {{ slots.length }}</strong></div>
        <div><span>参考商品</span><strong>{{ job.stage_snapshot.top1?.title || '-' }}</strong></div>
        <el-button v-if="!terminal" :icon="Square" type="danger" plain @click="cancel">取消</el-button>
        <el-button v-else-if="canRetryWholeJob" :icon="RotateCcw" :loading="retryingSlot === '*'" :disabled="retryingSlot !== ''" @click="retry()">重试任务</el-button>
      </section>
      <el-progress :percentage="progress" :status="job.status === 'failed' ? 'exception' : job.status === 'completed' ? 'success' : undefined" />
      <el-alert v-if="job.status === 'waiting_rate_limit' && job.error_code === 'VISION_RATE_LIMITED'" title="视觉服务限流，任务将自动重试" type="warning" show-icon :closable="false"><template #default>第 {{ job.retry_count }} 次等待 · {{ job.next_retry_at ? new Date(job.next_retry_at).toLocaleString() : '' }}</template></el-alert>
      <el-alert v-else-if="job.status === 'waiting_rate_limit' && job.error_code === 'EXTERNAL_REFERENCE_UNAVAILABLE'" title="外部商品参考图暂不可用，任务将自动重试" type="warning" show-icon :closable="false"><template #default>第 {{ job.retry_count }} 次等待 · {{ job.next_retry_at ? new Date(job.next_retry_at).toLocaleString() : '' }}</template></el-alert>
      <el-alert v-else-if="job.error_message" :title="job.error_message" type="error" show-icon :closable="false" />

      <section v-if="inputFile || referenceFiles.length" class="source-strip">
        <article v-if="inputFile"><span>商品主图</span><img :src="inputFile.url" alt="商品主图" /></article>
        <article v-for="(file, index) in referenceFiles" :key="file.id"><span>参考图 {{ index + 1 }}</span><img :src="file.url" :alt="`参考图 ${index + 1}`" /></article>
      </section>

      <div class="collection-heading"><h2 id="single-results-heading">生成成果 <span class="count-label">{{ job.result.images_ok ?? 0 }} / {{ slots.length }}</span></h2><StatusBadge :status="job.status" :label="statusLabel[job.status] ?? job.status" /></div>
      <section class="single-results">
        <article v-for="slot in slots" :key="slot" class="result-item" :class="{ 'is-square': productMainSlots.has(slot) }">
          <header><strong>{{ slotLabels[slot] }}</strong><el-tag v-if="fileFor(slot)" size="small" :type="fileFor(slot)?.public_verified ? 'success' : 'info'">{{ fileFor(slot)?.public_verified ? '公网' : '本地' }}</el-tag></header>
          <div class="result-media">
            <img v-if="fileFor(slot)" :src="fileFor(slot)!.url" :alt="slotLabels[slot]" />
            <div v-else-if="!terminal" class="result-pending" role="status"><LoaderCircle :size="24" class="spinning" /><span>{{ job.stage_snapshot.current_image_slot === slot ? '正在生成' : '等待生成' }}</span></div>
            <div v-else-if="resultFor(slot)?.error" class="result-error"><span>{{ resultFor(slot)?.error }}</span></div>
            <div v-else class="result-error"><span>{{ job.status === 'cancelled' ? '任务已取消' : '生成已停止' }}</span></div>
          </div>
          <footer>
            <template v-if="fileFor(slot)">
              <el-button :icon="Clipboard" circle title="复制 URL" aria-label="复制 URL" @click="copyUrl(fileFor(slot)!)" />
              <el-button :icon="Download" circle title="下载原图" aria-label="下载原图" tag="a" :href="`${fileFor(slot)!.url}?download=true`" />
            </template>
            <el-button v-if="canRetrySlot(slot)" :icon="RotateCcw" circle title="重试此图片" aria-label="重试此图片" :loading="retryingSlot === slot" :disabled="retryingSlot !== ''" @click="retry(slot)" />
          </footer>
        </article>
      </section>
    </template>
  </section>
</template>
