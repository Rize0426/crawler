import { createRouter, createWebHistory } from 'vue-router'
import BatchListView from './views/BatchListView.vue'
import BatchWorkspaceView from './views/BatchWorkspaceView.vue'
import SingleImageGenerationView from './views/SingleImageGenerationView.vue'

export default createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'batches', component: BatchListView },
    { path: '/batches/:batchId', name: 'batch-workspace', component: BatchWorkspaceView },
    { path: '/single-image', name: 'single-image', component: SingleImageGenerationView },
  ],
})
