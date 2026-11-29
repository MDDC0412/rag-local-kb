<script setup lang="ts">
/**
 * 进站人机验证页。
 *
 * - 显式渲染（`?render=explicit`）：这样能拿到 widgetId，验证失败后可以 reset 重来。
 * - token 一次性：每次验证成功就换成后端签发的 12 小时 cookie，不需要反复验证。
 * - 组件只负责「拿 token → 交给后端」；真正的放行判断在服务端。
 */

import { onBeforeUnmount, onMounted, ref } from 'vue'
import { gateApi } from '@/api/gate'

const props = defineProps<{
  sitekey: string
  /** 配置错误（例如没配 TURNSTILE_HOSTNAMES）时直接展示，不渲染 widget */
  error?: string
}>()

const emit = defineEmits<{ verified: []; retry: [] }>()

const host = ref<HTMLDivElement | null>(null)
const loading = ref(true)
const submitting = ref(false)
const hint = ref('')
const failed = ref(false)

let widgetId: string | undefined
let disposed = false

const SCRIPT_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'
let scriptPromise: Promise<void> | null = null

/** 只加载一次 Turnstile 脚本；失败后清掉缓存，允许点「重试」。 */
function loadScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve()
  if (scriptPromise) return scriptPromise

  scriptPromise = new Promise<void>((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>('script[data-turnstile]')
    if (existing) {
      existing.addEventListener('load', () => resolve(), { once: true })
      existing.addEventListener('error', () => reject(new Error('script error')), { once: true })
      return
    }
    const script = document.createElement('script')
    script.src = SCRIPT_SRC
    script.async = true
    script.defer = true
    script.dataset.turnstile = '1'
    script.addEventListener('load', () => resolve(), { once: true })
    script.addEventListener(
      'error',
      () => {
        scriptPromise = null
        script.remove()
        reject(new Error('script error'))
      },
      { once: true },
    )
    document.head.appendChild(script)
  })
  return scriptPromise
}

async function submit(token: string): Promise<void> {
  if (submitting.value || disposed) return
  submitting.value = true
  hint.value = '正在验证…'
  try {
    await gateApi.verify(token)
    if (!disposed) emit('verified')
  } catch (e) {
    if (disposed) return
    failed.value = true
    hint.value = (e as Error).message || '验证没有通过，请重试'
    // token 已经用掉，必须 reset 才能再拿到新 token
    if (widgetId) window.turnstile?.reset(widgetId)
  } finally {
    submitting.value = false
  }
}

async function mountWidget(): Promise<void> {
  if (props.error) {
    loading.value = false
    return
  }
  loading.value = true
  failed.value = false
  hint.value = ''
  try {
    await loadScript()
    if (disposed || !host.value) return
    if (!window.turnstile) throw new Error('turnstile missing')

    // 重试路径可能会二次挂载：先清掉旧 widget 和容器内容
    if (widgetId) {
      try {
        window.turnstile.remove(widgetId)
      } catch {
        /* 旧 widget 已经不在了，忽略 */
      }
      widgetId = undefined
    }
    host.value.innerHTML = ''

    const theme = document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
    widgetId = window.turnstile.render(host.value, {
      sitekey: props.sitekey,
      action: 'gate',
      theme,
      language: 'zh-cn',
      callback: (token: string) => void submit(token),
      'expired-callback': () => {
        failed.value = true
        hint.value = '验证已过期，请重新完成'
      },
      'error-callback': () => {
        failed.value = true
        hint.value = '验证组件出错了，请点「重试」'
      },
    })
    loading.value = false
  } catch {
    if (disposed) return
    loading.value = false
    failed.value = true
    hint.value =
      '验证组件加载失败：请确认能访问 challenges.cloudflare.com，并检查当前域名已加入 widget 的允许列表'
  }
}

function retry(): void {
  emit('retry')
}

onMounted(() => {
  void mountWidget()
})

onBeforeUnmount(() => {
  disposed = true
  if (widgetId) {
    try {
      window.turnstile?.remove(widgetId)
    } catch {
      /* 组件已不在，忽略 */
    }
    widgetId = undefined
  }
})
</script>

<template>
  <div class="gate">
    <section class="gate-card">
      <div class="gate-brand">
        <span class="brand-mark">
          <svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true">
            <rect x="2" y="3" width="16" height="3" rx="1.5" fill="currentColor" opacity="0.9" />
            <rect x="2" y="8.5" width="10" height="3" rx="1.5" fill="currentColor" opacity="0.55" />
            <rect x="2" y="14" width="13" height="3" rx="1.5" fill="currentColor" opacity="0.3" />
          </svg>
        </span>
        <span class="brand-name">本地 RAG 知识库</span>
      </div>

      <h1 class="gate-title">先确认一下你是真人</h1>
      <p class="gate-desc">
        本站部署在公网，进入前需要完成一次人机验证。验证通过后 12 小时内不再询问，
        期间可以直接使用文档库与对话。
      </p>

      <div v-if="error" class="gate-alert" role="alert">{{ error }}</div>
      <template v-else>
        <div ref="host" class="gate-widget" />
        <p v-if="loading" class="gate-hint">正在加载验证组件…</p>
        <p v-else-if="hint" class="gate-hint" :class="{ bad: failed }">{{ hint }}</p>
      </template>

      <button v-if="error || failed" class="gate-retry" type="button" @click="retry">
        重试{{ submitting ? '中…' : '' }}
      </button>

      <p class="gate-foot">受 Cloudflare Turnstile 保护 · 不会读取你的文档内容</p>
    </section>
  </div>
</template>

<style scoped>
.gate {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--sp-5);
  background:
    radial-gradient(1200px 600px at 50% -10%, var(--accent-soft), transparent 70%),
    var(--bg-0);
}

.gate-card {
  width: 100%;
  max-width: 420px;
  padding: var(--sp-6);
  border: 1px solid var(--line);
  border-radius: var(--r-lg);
  background: var(--bg-1);
  box-shadow: 0 24px 64px rgb(0 0 0 / 28%);
}

.gate-brand {
  display: flex;
  align-items: center;
  gap: 9px;
  margin-bottom: var(--sp-5);
  color: var(--text-0);
}
.brand-mark {
  display: flex;
  color: var(--accent);
}
.brand-name {
  font-size: 13px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.gate-title {
  margin: 0 0 var(--sp-2);
  font-size: 20px;
  font-weight: 600;
  letter-spacing: -0.02em;
  color: var(--text-0);
}

.gate-desc {
  margin: 0 0 var(--sp-5);
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-1);
}

.gate-widget {
  min-height: 65px;
  display: flex;
  align-items: center;
}

.gate-hint {
  margin: var(--sp-3) 0 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-2);
}
.gate-hint.bad {
  color: var(--danger);
}

.gate-alert {
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--danger);
  border-radius: var(--r-md);
  background: var(--danger-soft);
  font-size: 13px;
  line-height: 1.7;
  color: var(--danger);
}

.gate-retry {
  margin-top: var(--sp-4);
  height: 34px;
  padding: 0 var(--sp-4);
  border: 1px solid var(--line-strong);
  border-radius: var(--r-md);
  background: transparent;
  color: var(--text-0);
  font-family: inherit;
  font-size: 13px;
  cursor: pointer;
  transition: background var(--dur) var(--ease);
}
.gate-retry:hover {
  background: var(--bg-2);
}

.gate-foot {
  margin: var(--sp-5) 0 0;
  padding-top: var(--sp-4);
  border-top: 1px solid var(--line);
  font-size: 11.5px;
  color: var(--text-2);
}
</style>
