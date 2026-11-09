import { createRouter, createWebHistory } from 'vue-router'

const BatchListView = () => import('./views/BatchListView.vue')
const BatchWorkspaceView = () => import('./views/BatchWorkspaceView.vue')
const SingleImageHomeView = () => import('./views/SingleImageHomeView.vue')
const SingleImageGenerationView = () => import('./views/SingleImageGenerationView.vue')
const HelpCenterView = () => import('./views/HelpCenterView.vue')

export default createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'batches', component: BatchListView },
    { path: '/batches/:batchId', name: 'batch-workspace', component: BatchWorkspaceView },
    { path: '/single-image', name: 'single-image', component: SingleImageHomeView },
    { path: '/single-image/new', name: 'single-image-new', component: SingleImageGenerationView },
    { path: '/single-image/jobs/:jobId', name: 'single-image-job', component: SingleImageGenerationView },
    { path: '/help', name: 'help', component: HelpCenterView },
  ],
})
