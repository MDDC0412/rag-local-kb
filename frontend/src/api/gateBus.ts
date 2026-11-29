/**
 * 极小的「验证过期」事件总线。
 *
 * 为什么不直接在 http 封装里 import Pinia store：`api/*` 被 `stores/*` 引用，
 * 反向 import 会形成循环。这里只留一个订阅表，App.vue 订阅、请求层广播。
 */

type Listener = () => void

const listeners = new Set<Listener>()

/** 后端返回 GATE_REQUIRED 时广播：会话过期了，需要重新验证。 */
export function emitGateRequired(): void {
  for (const listener of [...listeners]) listener()
}

/** 订阅；返回取消订阅函数。 */
export function onGateRequired(listener: Listener): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}
