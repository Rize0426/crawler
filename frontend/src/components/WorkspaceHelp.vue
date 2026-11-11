<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { ElButton, ElTour, ElTourStep, useZIndex } from 'element-plus'
import { Route } from 'lucide-vue-next'
import { tutorialSteps, type HelpContext } from '../utils/helpContent'

const props = withDefaults(defineProps<{ templateKey?: string; context?: HelpContext }>(), { templateKey: '', context: 'workspace-review' })
const emit = defineEmits<{ start: []; active: [value: boolean] }>()
const tourOpen = ref(false)
const current = ref(0)
const tourHost = shallowRef<HTMLElement | string>('body')
const tourZIndex = ref(0)
const { nextZIndex } = useZIndex()
const compact = ref(window.innerWidth <= 600 || window.innerHeight <= 600)
function updateViewport() {
  compact.value = window.innerWidth <= 600 || window.innerHeight <= 600
}
function keepTourTargetStable(event: WheelEvent) {
  if (!tourOpen.value) return
  const target = event.target
  if (target instanceof Element && target.closest('.el-tour__content')) return
  event.preventDefault()
}
onMounted(() => {
  window.addEventListener('resize', updateViewport)
  document.addEventListener('wheel', keepTourTargetStable, { capture: true, passive: false })
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', updateViewport)
  document.removeEventListener('wheel', keepTourTargetStable, true)
})
const contentStyle = computed(() => ({
  width: '380px', maxWidth: 'calc(100vw - 32px)', fontSize: '15px', lineHeight: '1.8',
  ...(compact.value ? { position: 'fixed' as const, top: '50%', left: '50%', transform: 'translate(-50%, -50%)' } : {}),
}))
let startButton: HTMLElement | null = null
// Stable targets avoid restarting scroll/position calculation on each render.
const steps = computed(() => tutorialSteps(props.context, props.templateKey).map(step => ({
  ...step,
  target: () => {
    const scope = tourHost.value instanceof HTMLElement ? tourHost.value : document
    const element = scope.querySelector<HTMLElement>(step.target)
    if (!element?.getClientRects().length) return null
    const rect = element.getBoundingClientRect()
    return rect.width < window.innerWidth && rect.height < window.innerHeight / 2 ? element : null
  },
})))
async function startTour(event: MouseEvent) {
  startButton = event.currentTarget as HTMLElement
  tourHost.value = startButton.closest<HTMLElement>('.el-dialog') ?? 'body'
  emit('start')
  current.value = 0
  await nextTick()
  tourZIndex.value = nextZIndex()
  tourOpen.value = true
  emit('active', true)
}
function onOpenChange(open: boolean) {
  if (open) return
  tourOpen.value = false
  emit('active', false)
  startButton?.focus({ preventScroll: true })
}
watch(() => [props.context, props.templateKey], () => {
  if (tourOpen.value) onOpenChange(false)
  current.value = 0
})
</script>

<template>
  <div class="workspace-help">
    <el-button :icon="Route" title="实操教学" aria-label="实操教学" @click="startTour"><span class="workspace-help-label">实操教学</span></el-button>
  </div>
  <el-tour
    v-if="tourOpen" v-model:current="current" :model-value="tourOpen"
    :append-to="tourHost" :z-index="tourZIndex" :target-area-clickable="false"
    :scroll-into-view-options="{ behavior: 'instant', block: 'center', inline: 'nearest' }"
    :content-style="contentStyle" :show-arrow="!compact"
    placement="bottom" close-on-press-escape @update:model-value="onOpenChange"
  >
    <el-tour-step
      v-for="(step, index) in steps" :key="`${context}-${index}`" :target="step.target"
      :title="`${index + 1}. ${step.title}`" :description="step.description"
      :prev-button-props="{ children: '上一步' }"
      :next-button-props="{ children: index === steps.length - 1 ? '完成教学' : '下一步' }"
    />
  </el-tour>
</template>
