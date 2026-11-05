<script setup lang="ts">
import type { Component } from 'vue'
defineProps<{ title: string; description?: string; icon: Component }>()
</script>

<template>
  <div class="empty-state">
    <span class="empty-state-icon"><component :is="icon" :size="26" :stroke-width="1.5" aria-hidden="true" /></span>
    <strong>{{ title }}</strong>
    <p v-if="description">{{ description }}</p>
    <slot />
  </div>
</template>
