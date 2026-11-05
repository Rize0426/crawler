<script setup lang="ts">
import type { Component } from 'vue'
defineProps<{ label: string; value: number | string; icon: Component; tone?: 'blue' | 'green' | 'neutral'; loading?: boolean }>()
</script>

<template>
  <div class="stat-card" :class="`stat-${tone ?? 'neutral'}`" :aria-busy="loading">
    <div class="stat-label"><span>{{ label }}</span><component :is="icon" :size="17" aria-hidden="true" /></div>
    <strong :class="{ 'stat-loading': loading }">{{ loading ? '—' : value.toLocaleString() }}</strong>
  </div>
</template>
