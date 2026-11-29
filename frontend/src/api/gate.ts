/** 进站人机验证接口。 */

import { http } from './http'

export interface GateStatus {
  enabled: boolean
  verified: boolean
  sitekey: string
  ttl: number
  /** 配置错误时后端给的人话说明；非空时前端直接展示，不再渲染 widget */
  error: string
}

export interface GateVerifyResult {
  ok: boolean
  expires_in: number
}

export const gateApi = {
  status: () => http.get<GateStatus>('/gate/status'),
  verify: (token: string) => http.post<GateVerifyResult>('/gate/verify', { token }),
}
