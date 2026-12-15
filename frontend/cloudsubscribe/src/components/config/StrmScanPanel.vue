<template>
  <div class="strm-scan">
    <div class="d-flex align-center flex-wrap ga-2">
      <v-btn v-if="canScan" color="primary" variant="tonal" prepend-icon="mdi-refresh"
        :disabled="Boolean(busy)" @click="request('scan')">
        {{ active ? '正在扫描…' : '立即扫描 STRM' }}
      </v-btn>
      <v-btn v-if="!active || collapsed" color="primary" variant="text" size="small"
        :disabled="Boolean(busy) && !active" @click="active ? collapsed = false : request('scan_status')">
        {{ active ? '展开日志' : '查看扫描日志' }}
      </v-btn>
    </div>
    <div v-if="canScan && !state.open" class="text-caption text-medium-emphasis mt-2">
      扫描所有已连接网盘，按已保存的设置处理失效 STRM。
    </div>
    <section v-if="state.open && !collapsed" class="scan-box mt-2" aria-label="STRM 扫描日志">
      <header class="d-flex align-center flex-wrap ga-2 px-3 py-1">
        <strong>扫描日志</strong>
        <span role="status" :class="tone">{{ status }}</span>
        <span v-if="data?.started_at" class="text-caption text-medium-emphasis">
          {{ stamp(data.started_at, true) }} 开始 · {{ state.seconds }} 秒
        </span>
        <v-btn variant="text" size="small" class="ml-auto" @click="collapsed = true">收起</v-btn>
      </header>
      <v-progress-linear v-if="active" color="primary" indeterminate height="2" />
      <div ref="box" class="scan-body" tabindex="0" @scroll="trackScroll">
        <div v-if="!data && !state.notice">{{ busy === 'scan' ? '正在请求扫描…' : '正在读取日志…' }}</div>
        <div v-if="data?.dropped" class="text-medium-emphasis">仅显示最近 {{ data.events.length }} 条记录</div>
        <div v-for="(entry, i) in visibleEvents" :key="(data.dropped || 0) + i" class="scan-line">
          <time class="text-medium-emphasis">{{ stamp(entry.at) }}</time>
          <span>{{ entry.text }}</span>
        </div>
        <div v-if="data?.status === 'running' && !data.events?.length">{{ data.message }}</div>
        <div v-if="data && !active" :class="tone">
          {{ data.finished_at ? stamp(data.finished_at) + ' · ' : '' }}{{ label(data.status) }}
          {{ data.error_type || '' }}
        </div>
        <div v-for="(item, drive) in visibleDrives" :key="drive" class="scan-drive">
          <strong>{{ drive === 'quark' ? '夸克' : drive }} · {{ driveState(item) }}</strong>
          <span v-if="item.error_type" class="text-error"> {{ item.error_type }}</span>
          <template v-if="item.directories != null">
            <div>目录 {{ item.directories }} · 媒体 {{ item.files }} · 新增 {{ item.created }} · 更新 {{ item.updated }} · 保留 {{ item.unchanged }}</div>
            <div :class="{ 'text-warning': item.read_failed || item.conflicts || item.invalid }">
              读取失败 {{ item.read_failed }} · 冲突 {{ item.conflicts }} · 无效 {{ item.invalid }}
              {{ item.limited ? ' · 达到扫描上限' : '' }}{{ item.cancelled ? ' · 已取消' : '' }}
            </div>
          </template>
          <div v-if="item.iso_legacy_removed">已删除 {{ item.iso_legacy_removed }} 个旧版 ISO 链接，保留 .iso.strm</div>
          <div v-if="item.cleanup">
            <span v-if="item.cleanup.quarantined">已隔离 {{ item.cleanup.quarantined }} 个失效 STRM</span>
            <span v-else>已删除 {{ item.cleanup.deleted || 0 }} 个失效 STRM</span>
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
        <div v-if="data?.emby_refresh">Emby · {{ data.emby_refresh === 'unchanged' ? '无变化' : label(data.emby_refresh) }}</div>
        <div v-if="state.notice" class="text-warning">{{ state.notice }}</div>
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, ref, watch } from "vue"
import { label } from "../../composables/useStrmScan"

const props = defineProps({
  state: { type: Object, required: true },
  busy: { type: String, default: "" },
  canScan: Boolean,
})
const emit = defineEmits(["action"])
const data = computed(() => props.state.data)
// Older persisted reports included unconnected drive placeholders.
const visibleDrives = computed(() => Object.fromEntries(
  Object.entries(data.value?.drives || {}).filter(([, item]) => item.status !== "not_connected")
))
const visibleEvents = computed(() => (data.value?.events || []).filter(entry => {
  const drive = entry.text.split("：", 1)[0]
  return data.value?.drives?.[drive]?.status !== "not_connected"
}))
const collapsed = ref(false)
const box = ref(null)
const active = computed(() => ["scan", "scan_status"].includes(props.busy))
const status = computed(() => active.value
  ? (props.busy === "scan_status" && !data.value ? "读取中" : "扫描中")
  : props.state.notice ? "状态待确认" : label(data.value?.status))
const tone = computed(() => active.value ? "text-primary"
  : props.state.notice ? "text-warning" : ({ complete: "text-success", failed: "text-error", partial: "text-warning" })[data.value?.status])
const stamp = (seconds, full = false) => {
  const date = new Date(seconds * 1000)
  return full ? date.toLocaleString("zh-CN", { hour12: false }) : date.toLocaleTimeString("zh-CN", { hour12: false })
}
function driveState(item) {
  if (item.complete) return "扫描完成"
  if (item.inventory_complete) return "索引完整，存在本地冲突"
  if (item.cloud_complete && item.conflicts) return "网盘读取完整，存在本地冲突"
  return label(item.status || "scan_incomplete")
}
function request(action) {
  collapsed.value = false
  follow = true
  emit("action", action)
}
let follow = true
function trackScroll(event) {
  const el = event.target
  follow = el.scrollHeight - el.scrollTop - el.clientHeight < 24
}
watch([data, box], () => {
  if (box.value && follow) box.value.scrollTop = box.value.scrollHeight
}, { flush: "post" })
</script>

<style scoped>
.strm-scan { min-width: 0; }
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
.scan-line time { flex-shrink: 0; }
.scan-drive { margin-top: 6px; border-top: 1px solid rgba(var(--v-theme-on-surface), .12); padding-top: 6px; }
summary { cursor: pointer; color: rgb(var(--v-theme-primary)); }
</style>
