<script setup lang="ts">
import { ElAside, ElContainer, ElMain } from 'element-plus'
import { Boxes, ImagePlus, PackageSearch } from 'lucide-vue-next'
</script>

<template>
  <el-container class="app-shell">
    <el-aside width="220px" class="sidebar">
      <router-link to="/" class="brand">
        <span class="brand-mark"><PackageSearch :size="22" /></span>
        <span><strong>商品工作台</strong><small>Listing Pipeline</small></span>
      </router-link>
      <nav class="main-nav">
        <router-link to="/" class="nav-link"><Boxes :size="18" />批次管理</router-link>
        <router-link to="/single-image" class="nav-link"><ImagePlus :size="18" />单图生图</router-link>
      </nav>
      <div class="sidebar-foot">API v1 · PostgreSQL</div>
    </el-aside>
    <el-main class="main-content"><router-view v-slot="{ Component, route }"><component :is="Component" :key="route.fullPath" /></router-view></el-main>
  </el-container>
</template>
