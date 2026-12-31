import { federation } from '@module-federation/vite'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  base: './',
  plugins: [
    vue(),
    federation({
      name: 'DelayedUpload115',
      filename: 'assets/remoteEntry.js',
      exposes: {
        './Page': './src/Page.vue',
        './AppPage': './src/AppPage.vue',
        './Config': './src/Config.vue',
        './Dashboard': './src/components/Dashboard.vue',
      },
      dts: false,
      shared: {
        vue: { requiredVersion: false, generate: false, import: false, singleton: true },
        vuetify: { requiredVersion: false, generate: false, import: false, singleton: true },
        'vuetify/styles': { requiredVersion: false, generate: false, import: false, singleton: true },
      },
    }),
  ],
  build: {
    target: 'esnext',
    minify: true,
    cssCodeSplit: true,
    modulePreload: false,
    emptyOutDir: true,
  },
  css: {
    postcss: {
      plugins: [
        {
          postcssPlugin: 'internal:charset-removal',
          AtRule: {
            charset: atRule => atRule.name === 'charset' && atRule.remove(),
          },
        },
        {
          postcssPlugin: 'du-vuetify-filter',
          Root(root) {
            const sourcePath = root.source?.input?.file?.replaceAll('\\', '/') || ''
            if (sourcePath.includes('/node_modules/vuetify/') || sourcePath.includes('/node_modules/@mdi/')) {
              root.nodes = []
              return
            }
            root.walkRules(rule => {
              if (rule.selector && (rule.selector.includes('.v-') || rule.selector.includes('.mdi-'))) {
                rule.remove()
              }
            })
          },
        },
        /**
         * 宿主样式顺序护盾：MoviePilot V3 Web 会把插件样式表排到宿主主样式表之前，
         * 宿主里的全局 reset（如 [type=button] { color: inherit }）会覆盖单类名规则。
         * 这里给每条 .du-* 规则的首个类名注入 :not(#du-host-shield) 提升特异度，不使用 !important。
         */
        {
          postcssPlugin: 'du-host-cascade-shield',
          Root(root) {
            const sourcePath = root.source?.input?.file?.replaceAll('\\', '/') || ''
            if (!sourcePath.endsWith('/src/styles/plugin.css')) return

            const splitSelectors = selectorList => {
              const parts = []
              let current = ''
              let parenDepth = 0
              let bracketDepth = 0
              for (const ch of selectorList) {
                if (ch === '(') parenDepth += 1
                else if (ch === ')') parenDepth = Math.max(0, parenDepth - 1)
                else if (ch === '[') bracketDepth += 1
                else if (ch === ']') bracketDepth = Math.max(0, bracketDepth - 1)
                if (ch === ',' && parenDepth === 0 && bracketDepth === 0) {
                  parts.push(current.trim())
                  current = ''
                } else {
                  current += ch
                }
              }
              if (current.trim()) parts.push(current.trim())
              return parts
            }

            root.walkRules(rule => {
              if (!rule.selector) return
              if (rule.parent?.type === 'atrule' && /keyframes$/i.test(rule.parent.name)) return
              rule.selector = splitSelectors(rule.selector)
                .map(sel => {
                  if (/^\.du-shell\s+\*/.test(sel)) return sel
                  if (sel.includes(':not(#du-host-shield)')) return sel
                  return sel.replace(/(\.du-[a-zA-Z0-9_-]+)/, '$1:not(#du-host-shield)')
                })
                .join(', ')
            })
          },
        },
      ],
    },
  },
})
