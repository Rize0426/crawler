<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { ElAlert, ElButton, ElDialog } from 'element-plus'
import { Save } from 'lucide-vue-next'

const props = withDefaults(defineProps<{ save?: () => Promise<unknown>; description?: string }>(), {
  save: undefined,
  description: '当前修改尚未保存。放弃修改后，将恢复到上次保存的内容。',
})
const visible = ref(false)
const saving = ref(false)
const error = ref('')
let resolveChoice: ((choice: 'saved' | 'discard' | 'stay') => void) | undefined
let pending: Promise<'saved' | 'discard' | 'stay'> | undefined

function ask() {
  if (pending) return pending
  error.value = ''
  visible.value = true
  pending = new Promise((resolve) => { resolveChoice = resolve })
  return pending
}
function finish(choice: 'saved' | 'discard' | 'stay') {
  if (saving.value) return
  visible.value = false
  resolveChoice?.(choice)
  resolveChoice = undefined
  pending = undefined
}
async function saveAndContinue() {
  if (!props.save || saving.value) return
  saving.value = true
  error.value = ''
  try {
    await props.save()
    saving.value = false
    finish('saved')
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : '保存失败，请重试。修改仍然保留。'
  } finally {
    saving.value = false
  }
}
onBeforeUnmount(() => { resolveChoice?.('stay') })
defineExpose({ ask })
</script>

<template>
  <el-dialog
    :model-value="visible" title="存在未保存的修改" width="480px"
    class="unsaved-changes-dialog" :close-on-click-modal="false"
    :close-on-press-escape="!saving" :show-close="!saving"
    @update:model-value="value => { if (!value) finish('stay') }"
  >
    <p>{{ description }}</p>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <template #footer>
      <el-button :disabled="saving" @click="finish('stay')">留在当前页面</el-button>
      <el-button :disabled="saving" type="danger" plain @click="finish('discard')">放弃修改并继续</el-button>
      <el-button v-if="save" type="primary" :icon="Save" :loading="saving" @click="saveAndContinue">保存并继续</el-button>
    </template>
  </el-dialog>
</template>
