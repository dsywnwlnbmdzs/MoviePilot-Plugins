import { onBeforeUnmount, reactive } from "vue"

const labels = {
  configuration_changed: "配置已更改", requested: "已请求刷新", retry_pending: "待重试", not_configured: "未配置",
  complete: "完成", partial: "部分完成", busy: "任务正在运行", disabled: "未启用",
  running: "正在扫描", never: "尚未扫描", startup_skipped: "启动扫描已消费或取消",
  missing_local_root: "未配置 STRM 本地目录",
  no_drives: "没有已连接且支持扫描的网盘", deleted: "已删除", unverified_account: "账号未确认",
  missing_explicit_media_root: "请指定媒体库根目录", listener_unavailable: "播放代理不可用",
  failed: "失败", review: "待检查", native_tasks_pending: "有未完成转存任务",
  unchanged: "无须清理", quarantined: "已隔离", scan_incomplete: "扫描不完整，保留文件",
  cloud_unconfirmed: "网盘状态未确认", account_unverified: "账号未确认",
  cleanup_limit: "超过单次清理上限", local_limit: "超过本地扫描上限",
  local_error: "本地操作异常", recheck_failed: "复核失败", cancelled: "已取消",
  invalid_scope: "范围无效", offline_tasks_pending: "离线任务未完成",
  baseline_unavailable: "清理快照未确认",
  duplicate_reference: "同一网盘文件有多个 STRM",
  target_occupied: "目标 STRM 已被占用", sidecar_occupied: "字幕或元数据同名",
  move_refused: "安全移动被拒绝", write_conflict: "STRM 写入冲突",
  ready: "集数索引可用", scan_required: "集数索引待确认",
  waiting_stable_or_cooldown: "等待文件稳定、冷却或下批处理", ai_unavailable: "AI 不可用",
  already_standard: "已符合规范", ai_named: "AI 命名", normalized: "规范命名",
  unverified_title: "片名未确认", unsupported_ai_evidence: "AI 返回无依据参数", invalid_ai_result: "AI 返回格式无效",
  ambiguous_resolution: "分辨率冲突", empty_ai_selection: "AI 未保留有效信息",
  target_name_too_long_or_unsafe: "文件名过长或不合法", index_update_failed: "索引更新失败",
  rename_not_confirmed: "网盘改名未确认", targeted_notification_queued: "已排队通知",
}
export const label = (status) => labels[status] || status || "待检查"

// The scan POST stays open until completion. GET is read-only and may finish
// after the POST, so discard responses belonging to a previous generation.
export function useStrmScan(api, busy, task = "scan") {
  const statusAction = task + "_status"
  const state = reactive({ open: false, data: null, notice: "", seconds: 0 })
  let generation = 0
  let timer, clock
  let clockOrigin = 0
  let monitorTimer
  let monitorGeneration = 0
  let monitorInFlight = false
  function stopClock() {
    clearInterval(clock)
    clock = undefined
  }
  function stop() {
    generation++
    clearTimeout(timer)
    stopClock()
    clearInterval(monitorTimer)
    monitorTimer = null
    monitorGeneration++
    if (busy.value === task || busy.value === statusAction) busy.value = ""
  }
  onBeforeUnmount(stop)

  function show(data) {
    const continuing = clock !== undefined && state.data?.started_at === data.started_at
    state.data = data
    state.notice = ""
    const elapsed = Math.max(0, Number(data.elapsed_ms) || 0)
    if (data.status !== "running") {
      // Freeze the server result without stopping the inbox status monitor.
      stopClock()
      state.seconds = Math.floor(elapsed / 1000)
      return
    }
    const now = performance.now()
    if (continuing) {
      // Snapshots may stay unchanged between progress events.
      clockOrigin = Math.min(clockOrigin, now - elapsed)
    } else {
      stopClock()
      clockOrigin = now - elapsed
      clock = setInterval(() => {
        state.seconds = Math.floor((performance.now() - clockOrigin) / 1000)
      }, 1000)
    }
    state.seconds = Math.floor((now - clockOrigin) / 1000)
  }

  async function read(action) {
    const response = await api.runScopedMaintenance(action)
    const data = response?.data?.data ?? response?.data
    if (!data?.status) throw new Error("Missing scan status")
    return data
  }

  // Inbox status polling only reads the current runtime snapshot. It never starts
  // an inbox run; the scheduler and the explicit POST remain the only executors.
  function monitorInbox() {
    if (task !== "inbox" || !state.open || monitorTimer) return
    const id = ++monitorGeneration
    const poll = async () => {
      if (id !== monitorGeneration || monitorInFlight || busy.value === task) return
      monitorInFlight = true
      try {
        const data = await read(statusAction)
        if (id !== monitorGeneration) return
        show(data)
      } catch {
        // A transient status read failure must not stop scheduled processing.
      } finally {
        monitorInFlight = false
      }
    }
    poll()
    monitorTimer = setInterval(poll, 2000)
  }

  function start(action) {
    if (busy.value) return
    if (task === "inbox" && action === statusAction) {
      state.open = true
      monitorInbox()
      return
    }
    if (task === "inbox") {
      clearInterval(monitorTimer)
      monitorTimer = null
      monitorGeneration++
    }
    const id = ++generation
    stopClock()
    busy.value = action
    Object.assign(state, { open: true, data: null, seconds: 0, notice: "" })
    let pending = action === task
    let observed = null
    let failures = 0
    let polling = false
    let uncertain = false
    let busyResponse = false

    async function poll() {
      if (id !== generation || polling) return
      polling = true
      clearTimeout(timer)
      try {
        const data = await read(statusAction)
        if (id !== generation) return
        failures = 0
        if (data.status === "running") {
          observed = data.started_at
          show(data)
        } else if (!pending || (observed && observed === data.started_at)) {
          // Never attribute an old result to a request that timed out.
          if ((uncertain || busyResponse) && (!observed || observed !== data.started_at)) {
            state.notice = busyResponse ? "有其他任务正在运行，请稍后再试。" : "启动请求未确认，请查看最近一次扫描。"
          } else {
            show(data)
          }
          stop()
          if (task === "inbox" && state.open) monitorInbox()
          return
        }
      } catch {
        if (id !== generation) return
        if (++failures >= 3 && !pending) {
          state.notice = "暂时无法读取进度，请稍后重新查看。后台任务不受影响。"
          stop()
          if (task === "inbox" && state.open) monitorInbox()
          return
        }
        state.notice = "暂时无法读取进度，正在重试…"
      } finally {
        polling = false
      }
      if (id === generation) timer = setTimeout(poll, failures ? 5000 : 2000)
    }

    if (!pending) return poll()
    timer = setTimeout(poll, 600)
    read(task).then((data) => {
      if (id !== generation) return
      pending = false
      if (data.status === "busy" || data.status === "running") {
        busyResponse = data.status === "busy"
        if (!busyResponse) show(data)
        poll()
      } else {
        show(data)
        stop()
        if (task === "inbox" && state.open) monitorInbox()
      }
    }).catch(() => {
      if (id !== generation) return
      pending = false
      uncertain = true
      state.notice = "启动请求中断，正在核对后台状态…"
      poll()
    })
  }
  return { state, start, monitorInbox }
}
