<script setup lang="ts">
defineProps<{ title: string; description?: string; eyebrow?: string; compact?: boolean }>()
</script>

<template>
  <header class="page-header" :class="{ compact }">
    <div class="title-row">
      <slot name="leading" />
      <div>
        <div v-if="eyebrow" class="page-eyebrow">{{ eyebrow }}</div>
        <h1 :title="title">{{ title }}</h1>
        <p v-if="description">{{ description }}</p>
        <slot name="description" />
      </div>
    </div>
    <div v-if="$slots.default" class="header-actions"><slot /></div>
  </header>
</template>
