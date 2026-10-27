import type { ProductDraft } from '../api/client'

export function missingMainImageFields(product: ProductDraft): string[] {
  const missing: string[] = []
  for (const [key, label] of [
    ['main_image_title', '主标题'], ['main_image_subtitle', '副标题'], ['material', '材质'],
  ] as const) {
    if (!String(product[key]?.value ?? '').trim()) missing.push(label)
  }
  if (!product.component_colors.some((color) => color.trim())) missing.push('组成颜色')
  if ([product.product_length, product.product_width, product.product_height]
    .some((field) => field.value == null)) missing.push('完整长×宽×高')
  return missing
}

export async function confirmMissingMainImageFields(
  products: ProductDraft[],
  confirm: (message: string) => Promise<unknown>,
): Promise<boolean> {
  const rows = products.flatMap((product) => {
    const missing = missingMainImageFields(product)
    const name = String(product.title.value || product.spu.value || '未命名商品')
    return missing.length ? [`${name}：${missing.join('、')}`] : []
  })
  if (!rows.length) return true
  try {
    await confirm(`以下主图字段为空，继续后对应位置将留空（尺寸缺任一项时整组留空）：\n${rows.join('\n')}`)
    return true
  } catch (error) {
    if (error === 'cancel' || error === 'close') return false
    throw error
  }
}
