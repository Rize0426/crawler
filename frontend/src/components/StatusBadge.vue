<script setup lang="ts">
import { computed } from 'vue'
import { statusTone } from '../utils/statusTone'
const props = defineProps<{ status: string; label?: string }>()
const tone = computed(() => statusTone(props.status))
</script>

<template>
  <span class="status-badge" :class="`status-${tone}`"><span class="status-dot" aria-hidden="true" /><slot>{{ label ?? status }}</slot></span>
</template>
