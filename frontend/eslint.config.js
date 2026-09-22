import js from '@eslint/js'
import eslintPluginVue from 'eslint-plugin-vue'
import typescriptEslint from '@vue/eslint-config-typescript'

export default [
  js.configs.recommended,
  ...eslintPluginVue.configs['flat/recommended'],
  ...typescriptEslint(),
  {
    ignores: ['dist/**', 'src/api/schema.d.ts'],
    rules: {
      // 项目模板保持紧凑；关闭纯换行规则，保留可访问性、类型与逻辑检查。
      'vue/max-attributes-per-line': 'off',
      'vue/singleline-html-element-content-newline': 'off',
      'vue/html-self-closing': 'off',
    },
  },
]
