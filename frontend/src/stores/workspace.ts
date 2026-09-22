import { defineStore } from 'pinia'

// Pinia 仅保存页面选择，不复制服务端批次或商品真相。
export const useWorkspaceStore = defineStore('workspace', {
  state: () => ({ selectedProductId: '' as string, activeTab: 'review' as 'review' | 'progress' | 'results' }),
})
