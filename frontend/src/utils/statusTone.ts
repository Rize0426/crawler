export type StatusTone = 'success' | 'warning' | 'danger' | 'active' | 'neutral'

export function statusTone(status: string): StatusTone {
  if (['completed', 'succeeded', 'uploaded', 'generated'].includes(status)) return 'success'
  if (['partial', 'completed_with_blockers', 'blocked', 'review_pending', 'waiting_rate_limit', 'stale'].includes(status)) return 'warning'
  if (status === 'failed') return 'danger'
  if (['parsing', 'running', 'recognizing', 'collecting', 'ranking', 'selecting_references', 'generating', 'generating_copy', 'generating_images', 'uploading', 'uploading_assets', 'exporting', 'processing'].includes(status)) return 'active'
  return 'neutral'
}
