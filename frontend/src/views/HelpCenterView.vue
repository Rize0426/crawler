<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElButton, ElSegmented } from 'element-plus'
import { ArrowRight } from 'lucide-vue-next'
import PageHeader from '../components/PageHeader.vue'
import { batchGuide, singleGuide, helpQuestions } from '../utils/helpContent'

const topic = ref('批次任务')
const largeText = ref(false)
const steps = computed(() => topic.value === '批次任务' ? batchGuide : singleGuide)
</script>

<template>
  <section class="page help-center-page">
    <PageHeader title="使用指南" description="集中查看批次任务、单图生图的操作步骤与常见问题。">
      <el-button :aria-pressed="largeText" @click="largeText = !largeText">{{ largeText ? '标准字号' : '大字阅读' }}</el-button>
    </PageHeader>
    <div class="help-reading-toolbar">
      <el-segmented v-model="topic" aria-label="指南主题" :options="['批次任务', '单图生图', '常见问题']" />
      <router-link v-if="topic !== '常见问题'" class="help-workflow-link" :to="topic === '批次任务' ? '/' : '/single-image/new'">{{ topic === '批次任务' ? '进入批次管理' : '新建单图任务' }}<ArrowRight :size="16" /></router-link>
    </div>
    <div class="workspace-help-content" :class="{ 'help-large-text': largeText }">
      <ol v-if="topic !== '常见问题'" class="help-step-list">
        <li v-for="(step, index) in steps" :key="step.title">
          <span class="help-step-number" aria-hidden="true">{{ String(index + 1).padStart(2, '0') }}</span>
          <div><h2>{{ step.title }}</h2><p>{{ step.description }}</p><p class="help-step-result"><strong>完成标志</strong>{{ step.result }}</p></div>
        </li>
      </ol>
      <div v-else class="help-faq"><section v-for="question in helpQuestions" :key="question.title"><h2>{{ question.title }}</h2><p>{{ question.description }}</p></section></div>
    </div>
  </section>
</template>
