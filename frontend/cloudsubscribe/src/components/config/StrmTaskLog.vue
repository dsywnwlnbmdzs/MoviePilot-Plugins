<template>
  <section class="scan-box mt-2" :aria-label="title">
    <header class="d-flex align-center flex-wrap ga-2 px-3 py-1">
      <strong>{{ title }}</strong>
      <span role="status" :class="tone">{{ status }}</span>
      <span v-if="data?.started_at" class="text-caption text-medium-emphasis">
        {{ stamp(data.started_at, true) }} 开始 · {{ seconds }} 秒
      </span>
      <v-btn variant="text" size="small" class="ml-auto" @click="emit('collapse')">收起</v-btn>
    </header>
    <v-progress-linear v-if="active" color="primary" :indeterminate="!data?.total"
      :model-value="data?.total ? Math.min(100, 100 * (data.done || 0) / data.total) : 0" height="2" />
    <div ref="box" class="scan-body" tabindex="0" aria-label="文件处理明细" @scroll="trackScroll">
      <div v-if="!visibleEvents.length && !notice">{{ pending || data?.message || status }}</div>
      <div v-if="data?.log_error" class="text-warning">完整日志保存失败或不完整，实时记录不受影响。</div>
      <div v-if="data?.dropped" class="text-medium-emphasis">实时窗口显示最近 {{ data.events.length }} 条记录{{ data.log_id && !data.log_error ? "，其余请查看完整日志" : "" }}</div>
      <div v-for="(entry, i) in visibleEvents" :key="(data.dropped || 0) + i" class="scan-line">
        <time class="text-medium-emphasis">{{ stamp(entry.at) }}</time>
        <div class="scan-path">
          <strong v-if="entry.kind" :class="eventTone(entry.kind)">{{ actions[entry.kind] || entry.kind }}</strong>
          {{ entry.text }}
          <span v-if="entry.reason" class="text-warning"> · {{ entry.reason === 'unrecognized' ? '待识别' : label(entry.reason) }}</span>
          <div v-if="entry.target" class="text-medium-emphasis">→ {{ entry.target }}</div>
        </div>
      </div>
      <div v-if="active && data?.current_file" class="scan-path">
        <strong class="text-primary">正在核对</strong> {{ data.current_file }}
      </div>
      <div v-if="data && !active && data.finished_at" :class="tone">
        {{ stamp(data.finished_at) }} · {{ label(data.status) }} {{ data.error_type || '' }}
      </div>
    </div>
    <div class="scan-summary px-3 py-2" v-if="notice || data?.total || Object.keys(visibleDrives).length || data?.error_type">
      <div v-if="notice" class="text-warning">{{ notice }}</div>
      <div v-if="active && data?.total">正在核对 {{ data.done || 0 }} / {{ data.total }}</div>
      <div v-if="data?.error_type" class="text-error">{{ data.error_type }}</div>
      <div v-for="(item, drive) in visibleDrives" :key="drive" class="scan-drive">
        <strong>{{ drive === 'quark' ? '夸克' : drive }} · {{ driveState(item) }}</strong>
        <span v-if="item.error_type" class="text-error"> {{ item.error_type }}</span>
        <div v-if="inbox && item.discovered != null">
          发现 {{ item.discovered }} · 待处理 {{ item.waiting_stable || 0 }} · 可处理 {{ item.stable }} · 已移库 {{ item.moved }} · 清理空目录 {{ item.empty_dirs_removed || 0 }} · AI 命名 {{ item.ai_named || 0 }}
          · STRM 新增 {{ item.strm_created || 0 }} · 更新 {{ item.strm_updated || 0 }} · 待检查 {{ (item.review || 0) + (item.unrecognized || 0) }}
        </div>
        <div v-if="item.directories != null">
          目录 {{ item.directories }} · 媒体 {{ item.files }}
          <template v-if="!naming || item.naming || !active">
            · {{ preview ? '拟新增' : '新增' }} {{ item.created || 0 }}
            · {{ preview ? '拟迁移' : naming ? '已迁移' : '更新' }} {{ mode === 'apply' ? item.naming?.renamed || 0 : item.updated || 0 }}
            · 保留 {{ item.unchanged || 0 }}
          </template>
        </div>
        <template v-if="item.directories != null">
          <div :class="{ 'text-warning': item.read_failed || item.conflicts || item.invalid }">
            读取失败 {{ item.read_failed }} · 冲突 {{ item.conflicts }} · 无效 {{ item.invalid }}
            {{ item.limited ? ' · 达到扫描上限' : '' }}{{ item.cancelled ? ' · 已取消' : '' }}
          </div>
        </template>
        <template v-if="naming && item.naming">
          <div>待识别 {{ item.naming.unrecognized || 0 }} · 配套文件 {{ item.naming.sidecars || 0 }} · 共享元数据待确认 {{ item.naming.shared_pending || 0 }}</div>
          <details v-if="item.naming.examples?.length">
            <summary>路径变更示例（最多 60 条）</summary>
            <div v-for="(change, i) in item.naming.examples" :key="i" class="mt-1">
              <div class="text-medium-emphasis">{{ change.from || '新增' }}</div>
              <div>→ {{ change.to }}</div>
            </div>
          </details>
          <details v-if="item.naming.pending_examples?.length">
            <summary>待识别示例（最多 60 条）</summary>
            <div v-for="(name, i) in item.naming.pending_examples" :key="i">{{ name }}</div>
          </details>
        </template>
        <div v-if="item.iso_legacy_removed">已删除 {{ item.iso_legacy_removed }} 个旧版 ISO 链接，保留 .iso.strm</div>
        <div v-if="item.cleanup">
          <span v-if="item.cleanup.quarantined">已隔离 {{ item.cleanup.quarantined }} 个失效 STRM</span>
          <span v-else-if="!naming">已删除 {{ item.cleanup.deleted || 0 }} 个失效 STRM</span>
          <span v-if="item.cleanup.directories_removed != null">{{ naming ? '' : ' · ' }}已清理 {{ item.cleanup.directories_removed }} 个空目录</span>
          <span v-if="!['deleted', 'quarantined'].includes(item.cleanup.status)"> · {{ label(item.cleanup.status) }}</span>
        </div>
        <div v-if="item.subscription_index">{{ label(item.subscription_index) }} · 已索引 {{ item.inventory_count || 0 }} 个媒体</div>
        <details v-if="item.conflict_details?.length">
          <summary>冲突详情（显示 {{ item.conflict_details.length }} / {{ item.conflicts }}）</summary>
          <div v-for="(conflict, i) in item.conflict_details" :key="i" class="mt-1">
            {{ label(conflict.reason) }} · {{ conflict.indexed ? '已计入索引' : '待处理' }} · {{ conflict.source }}
            <div v-for="path in conflict.paths" :key="path" class="text-medium-emphasis">{{ path }}</div>
          </div>
        </details>
      </div>
      <div v-if="!preview && data?.emby_refresh">Emby · {{ data.emby_refresh === 'unchanged' ? '无变化' : label(data.emby_refresh) }}</div>
    </div>
  </section>
</template>

<script setup>
import { computed, ref, watch } from "vue"
import { label } from "../../composables/useStrmScan"

const props = defineProps({
  data: Object,
  mode: { type: String, default: "scan" },
  active: Boolean,
  seconds: Number,
  pending: String,
  notice: String,
})
const emit = defineEmits(["collapse"])
const data = computed(() => props.data)
const inbox = computed(() => props.mode === "inbox")
const naming = computed(() => props.mode !== "scan" && !inbox.value)
const preview = computed(() => props.mode === "preview")
const title = computed(() => data.value?.mode === "rename" ? "文件管理改名日志" : data.value?.mode === "delete" ? "文件管理删除日志" : inbox.value ? "转存目录整理日志" : preview.value ? "整理预览日志" : naming.value ? "整理日志" : "扫描日志")
const actions = {
  found: "读取", created: "新增", unchanged: "保留", updated: "更新",
  deferred: "待人工检查", waiting_stable: "待处理（等待复核）", recognizing: "分析命名", ai_named: "AI 命名", normalized: "规范命名",
  moved: "已迁移", deleted: "已删除", conflict: "冲突", invalid: "无效",
  directory_removed: "清理空目录", iso: "已移除旧链接", plan_move: "拟迁移", plan_create: "拟新增",
}
function eventTone(kind) {
  if (["deleted", "conflict", "invalid"].includes(kind)) return "text-warning"
  if (["created", "updated", "moved"].includes(kind)) return "text-success"
  return kind === "unchanged" ? "text-medium-emphasis" : "text-primary"
}
// Older persisted reports included unconnected drive placeholders.
const visibleDrives = computed(() => Object.fromEntries(
  Object.entries(data.value?.drives || {}).filter(([, item]) => item.status !== "not_connected")
))
const visibleEvents = computed(() => (data.value?.events || []).filter(entry => {
  const drive = entry.text.split("：", 1)[0]
  return data.value?.drives?.[drive]?.status !== "not_connected"
}))
const box = ref(null)
const status = computed(() => props.active
  ? (preview.value ? "预览中" : naming.value || inbox.value ? "整理中" : data.value ? "扫描中" : "请求中")
  : props.notice ? "状态待确认" : label(data.value?.status))
const tone = computed(() => props.active ? "text-primary"
  : props.notice ? "text-warning" : ({ complete: "text-success", failed: "text-error", partial: "text-warning" })[data.value?.status])
const stamp = (seconds, full = false) => {
  const date = new Date(seconds * 1000)
  return full ? date.toLocaleString("zh-CN", { hour12: false }) : date.toLocaleTimeString("zh-CN", { hour12: false })
}
function driveState(item) {
  if (item.status === "running") return status.value
  if (item.complete) return preview.value ? "预览完成" : naming.value ? "整理完成" : "扫描完成"
  if (item.inventory_complete) return "索引完整，存在本地冲突"
  if (item.cloud_complete && item.conflicts) return "网盘读取完整，存在本地冲突"
  return label(item.status || "scan_incomplete")
}
let follow = true
function trackScroll(event) {
  const el = event.target
  follow = el.scrollHeight - el.scrollTop - el.clientHeight < 24
}
watch(() => data.value?.started_at, () => { follow = true })
watch([data, box], () => {
  if (box.value && follow) box.value.scrollTop = box.value.scrollHeight
}, { flush: "post" })
</script>

<style scoped>

.scan-box {
  border: 1px solid rgba(var(--v-theme-on-surface), .16);
  border-radius: 10px;
  overflow: hidden;
  font-size: 13px;
}
.scan-body {
  background: rgba(var(--v-theme-on-surface), .04);
  padding: 10px 12px;
  max-height: min(320px, 42vh);
  overflow-y: auto;
  overflow-wrap: anywhere;
  font: 13px/1.75 ui-monospace, monospace;
  overscroll-behavior: contain;
}
.scan-line { display: flex; gap: 10px; }
.scan-path { min-width: 0; overflow-wrap: anywhere; }
.scan-path strong { margin-right: 5px; }
.scan-summary { overflow-wrap: anywhere; line-height: 1.7; }
.scan-summary details[open] { max-height: 240px; overflow-y: auto; }
.scan-line time { flex-shrink: 0; }
.scan-drive + .scan-drive { margin-top: 6px; border-top: 1px solid rgba(var(--v-theme-on-surface), .12); padding-top: 6px; }
summary { cursor: pointer; color: rgb(var(--v-theme-primary)); }
</style>
