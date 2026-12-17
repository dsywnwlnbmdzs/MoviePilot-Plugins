<template>
  <v-btn size="small" variant="text" :disabled="!api" @click="show">查看完整日志</v-btn>
  <v-dialog v-model="open" max-width="1000">
    <v-card>
      <v-card-title>{{ scope === "inbox" ? "完整转存目录整理日志" : "完整 STRM 日志" }}</v-card-title>
      <v-card-text>
        <div class="text-caption text-medium-emphasis mb-3">按任务保存最近 30 天的完整记录，实时日志不受影响。</div>
        <div class="d-flex align-center flex-wrap ga-2">
          <v-select v-model="selected" :items="choices" item-title="title" item-value="id"
            label="任务记录" density="compact" variant="outlined" hide-details
            :disabled="busy || downloading || !choices.length" @update:model-value="select" />
          <v-btn size="small" variant="text" :loading="busy" :disabled="downloading" @click="refresh">刷新</v-btn>
          <v-btn size="small" color="primary" variant="tonal" prepend-icon="mdi-download"
            :disabled="busy || !selected" :loading="downloading" @click="download">下载日志</v-btn>
        </div>
        <div v-if="error" class="text-warning mt-2">{{ error }}</div>
        <div class="archive-body mt-3" tabindex="0">
          <div v-if="!events.length" class="text-medium-emphasis">{{ busy ? "正在读取…" : "暂无完整日志记录" }}</div>
          <div v-for="(entry, i) in events" :key="i">{{ line(entry) }}</div>
        </div>
        <div class="d-flex align-center justify-space-between mt-3 ga-2">
          <v-btn size="small" variant="text" :disabled="busy || downloading || !previous.length" @click="back">上一页</v-btn>
          <span class="text-caption">第 {{ previous.length + 1 }} 页 · {{ events.length }} 条</span>
          <v-btn size="small" variant="text" :disabled="busy || downloading || !more" @click="next">下一页</v-btn>
        </div>
      </v-card-text>
      <v-card-actions><v-spacer /><v-btn variant="text" @click="open = false">关闭</v-btn></v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup>
import { computed, ref } from "vue"

const props = defineProps({
  api: { type: Object, default: null },
  scope: { type: String, required: true },
  currentId: String,
})
const open = ref(false), busy = ref(false), downloading = ref(false), error = ref("")
const records = ref([]), selected = ref(""), events = ref([]), more = ref(false)
const cursor = ref(0), nextCursor = ref(0), previous = ref([])
const modes = { rename: "文件管理改名", delete: "文件管理删除", normal: "全盘扫描", preview: "整理预览", apply: "执行整理", inbox: "转存目录整理" }
const actions = {
  found: "读取", created: "新增", unchanged: "保留", updated: "更新", moved: "已迁移",
  deferred: "待人工检查", waiting_stable: "待处理（等待复核）", recognizing: "分析命名", ai_named: "AI 命名", normalized: "规范命名",
  deleted: "已删除", conflict: "冲突", invalid: "无效", directory_removed: "清理空目录",
  iso: "已移除旧链接", plan_move: "拟迁移", plan_create: "拟新增",
}
const stamp = seconds => new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false })
const choices = computed(() => records.value.map(item => ({
  id: item.id, title: stamp(item.started_at) + " · " + (modes[item.mode] || item.mode),
})))
function line(entry) {
  return "[" + stamp(entry.at) + "] " + (entry.kind ? "[" + (actions[entry.kind] || entry.kind) + "] " : "") +
    entry.text + (entry.target ? " → " + entry.target : "") + (entry.reason ? " · " + entry.reason : "")
}
async function read(id, offset) {
  const res = await props.api.strmLogPage(props.scope, id, offset)
  if (!res?.success || !Array.isArray(res.data?.events)) throw Error(res?.message || "无法读取完整日志")
  return res.data
}
async function load(offset, stack) {
  const result = await read(selected.value, offset)
  events.value = result.events
  cursor.value = offset
  nextCursor.value = result.next_cursor
  more.value = result.more
  previous.value = stack
}
async function guarded(fn) {
  if (busy.value || downloading.value) return
  busy.value = true
  error.value = ""
  try { await fn() } catch (e) { error.value = e.message || "日志读取失败" }
  finally { busy.value = false }
}
function show() { open.value = true; refresh(true) }
function refresh(preferCurrent = false) {
  return guarded(async () => {
    const result = await props.api.strmLogHistory(props.scope)
    if (!result?.success) throw Error(result?.message || "无法读取历史日志")
    records.value = result.data || []
    const old = selected.value
    const id = (preferCurrent === true && records.value.some(x => x.id === props.currentId))
      ? props.currentId : records.value.some(x => x.id === old) ? old : records.value[0]?.id || ""
    selected.value = id
    if (id) await load(id === old ? cursor.value : 0, id === old ? previous.value : [])
    else { events.value = []; previous.value = []; cursor.value = 0; more.value = false }
  })
}
function select() {
  events.value = []; previous.value = []; cursor.value = 0; more.value = false
  return guarded(() => load(0, []))
}
function back() { return guarded(() => load(previous.value.at(-1), previous.value.slice(0, -1))) }
function next() { return guarded(() => load(nextCursor.value, [...previous.value, cursor.value])) }
async function download() {
  if (busy.value || downloading.value || !selected.value) return
  downloading.value = true
  error.value = ""
  const id = selected.value
  try {
    const chunks = []
    let offset = 0
    for (;;) {
      const page = await read(id, offset)
      chunks.push(page.events.map(line).join("\n") + (page.events.length ? "\n" : ""))
      if (!page.more) break
      if (page.next_cursor <= offset) throw Error("日志分页位置异常")
      offset = page.next_cursor
    }
    const url = URL.createObjectURL(new Blob(["\ufeff", ...chunks], { type: "text/plain;charset=utf-8" }))
    const a = document.createElement("a")
    a.href = url
    a.download = "strm-" + id + ".txt"
    a.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (e) { error.value = e.message || "日志下载失败" }
  finally { downloading.value = false }
}
</script>

<style scoped>
.archive-body {
  background: rgba(var(--v-theme-on-surface), .04);
  border-radius: 8px;
  padding: 12px;
  height: min(55vh, 520px);
  overflow-y: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: 13px/1.75 ui-monospace, monospace;
}
</style>
