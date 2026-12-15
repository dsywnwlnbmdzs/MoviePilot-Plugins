/** 配置页相关端点：选项下发、保存、端口探测、账号与 OAuth。 */

import { buildQuery } from "./client"

export function createConfigApi(client) {
  return {
    uiOptions(scope = "base", { refresh = false } = {}) {
      return client.get(`ui_options${buildQuery({ scope, refresh: refresh || undefined })}`)
    },
    load() {
      return client.get("config/load")
    },
    save(payload) {
      return client.post("config/save", payload)
    },
    strmLogHistory(scope) {
      return client.get(`strm/logs${buildQuery({ scope })}`, { timeout: 10000 })
    },
    strmLogPage(scope, log_id, cursor = 0) {
      return client.get(`strm/logs/page${buildQuery({ scope, log_id, cursor })}`, { timeout: 10000 })
    },
    strmNamingStatus() {
      return client.get("strm/naming/status", { timeout: 10000 })
    },
    strmNamingStart(action) {
      return client.post(`strm/naming/start${buildQuery({ action })}`, {})
    },
    runScopedMaintenance(action) {
      if (action === "scan_status") return client.get("strm/status", { timeout: 10000 })
      if (action === "inbox_status") return client.get("inbox/status", { timeout: 10000 })
      const endpoints = { scan: "strm/scan", inbox: "inbox/run" }
      if (!Object.hasOwn(endpoints, action)) throw new Error("未知维护操作")
      return client.post(endpoints[action], {}, { timeout: 0 })
    },
    portCheck(port) {
      return client.get(`strm/port_check${buildQuery({ port })}`)
    },
    refreshAccount(payload) {
      return client.post("account/refresh", payload)
    },
    clearCache(payload) {
      return client.post("cache/clear", payload)
    },
    hdhiveOAuthStart(payload) {
      return client.post("hdhive/oauth/start", payload)
    },
    hdhiveOAuthExchange(payload) {
      return client.post("hdhive/oauth/exchange", payload)
    },
  }
}
