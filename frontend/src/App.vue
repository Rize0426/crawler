<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ElAside, ElContainer, ElMain, ElTooltip } from 'element-plus'
import { BookOpen, Boxes, ChevronRight, ImagePlus, Layers3, PanelLeftClose, PanelLeftOpen } from 'lucide-vue-next'

const route = useRoute()
const collapsed = ref(false)
const imageSection = computed(() => route.path.startsWith('/single-image'))
const helpSection = computed(() => route.name === 'help')
const sectionTitle = computed(() => helpSection.value ? '使用指南' : imageSection.value ? '单图生图' : '批次管理')
const detailTitle = computed(() => route.name === 'batch-workspace' ? '批次工作区' : route.name === 'single-image-new' ? '新建任务' : route.name === 'single-image-job' ? '任务详情' : '')
</script>

<template>
  <el-container class="app-shell" :class="{ 'sidebar-collapsed': collapsed }">
    <el-aside :width="collapsed ? '64px' : '216px'" class="sidebar">
      <router-link to="/" class="brand" aria-label="商品物料工作台首页">
        <span class="brand-mark"><Layers3 :size="21" :stroke-width="1.8" /></span>
        <span class="brand-copy"><strong>商品物料工作台</strong></span>
      </router-link>
      <div class="nav-section-label">工作台</div>
      <nav id="workspace-navigation" class="main-nav" aria-label="主导航">
        <el-tooltip content="批次管理" placement="right" :disabled="!collapsed"><router-link to="/" class="nav-link" aria-label="批次管理" title="批次管理" :class="{ 'is-active': !imageSection && !helpSection }" :aria-current="!imageSection && !helpSection ? 'page' : undefined"><Boxes :size="18" /><span>批次管理</span></router-link></el-tooltip>
        <el-tooltip content="单图生图" placement="right" :disabled="!collapsed"><router-link to="/single-image" class="nav-link" aria-label="单图生图" title="单图生图" :class="{ 'is-active': imageSection }" :aria-current="imageSection ? 'page' : undefined"><ImagePlus :size="18" /><span>单图生图</span></router-link></el-tooltip>
        <el-tooltip content="使用指南" placement="right" :disabled="!collapsed"><router-link to="/help" class="nav-link" aria-label="使用指南" title="使用指南" :class="{ 'is-active': helpSection }" :aria-current="helpSection ? 'page' : undefined"><BookOpen :size="18" /><span>使用指南</span></router-link></el-tooltip>
      </nav>
      <div class="sidebar-foot">
        <button class="sidebar-toggle" type="button" :title="collapsed ? '展开导航' : '收起导航'" :aria-label="collapsed ? '展开导航' : '收起导航'" :aria-expanded="!collapsed" aria-controls="workspace-navigation" @click="collapsed = !collapsed"><component :is="collapsed ? PanelLeftOpen : PanelLeftClose" :size="17" /><span v-if="!collapsed">收起导航</span></button>
      </div>
    </el-aside>
    <el-main class="main-content">
      <div class="workspace-bar"><nav class="breadcrumbs" aria-label="当前位置"><router-link :to="helpSection ? '/help' : imageSection ? '/single-image' : '/'">{{ sectionTitle }}</router-link><template v-if="detailTitle"><ChevronRight :size="13" /><span class="breadcrumb-current">{{ detailTitle }}</span></template></nav></div>
      <router-view v-slot="{ Component, route: currentRoute }"><component :is="Component" :key="currentRoute.fullPath" /></router-view>
    </el-main>
  </el-container>
</template>
