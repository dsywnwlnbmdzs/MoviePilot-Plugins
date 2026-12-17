<template>
  <div class="rounded-lg border pa-3">
    <div class="text-body-2 font-weight-medium mb-1">存量 STRM 整理（全部网盘）</div>
    <div class="text-caption text-medium-emphasis mb-2">
      仅整理本地 STRM 和已确认关联的字幕、图片、NFO。请先保存智能命名开关。预览不改文件；执行后自动请求已配置的 Emby 刷新。
      无可靠 TMDB 识别、同名冲突和无法确认归属的配套文件保留原状。
    </div>
    <div class="d-flex flex-wrap ga-2">
      <v-btn variant="tonal" size="small" color="primary" prepend-icon="mdi-eye-outline"
        :disabled="!enabled || loading || busy || !api" @click="start('preview')">预览存量整理</v-btn>
      <v-btn variant="tonal" size="small" color="primary" prepend-icon="mdi-folder-sync-outline"
        :disabled="!enabled || loading || busy || !canApply" @click="confirm = true">执行全部整理</v-btn>
      <v-btn v-if="!busy || !open" variant="text" size="small" :disabled="!api || loading"
        @click="viewLog">{{ busy ? '展开日志' : '查看整理日志' }}</v-btn>
      <StrmLogArchive :api="api" scope="naming" :current-id="data?.log_id" />
    </div>
    <StrmTaskLog v-if="open" :mode="mode" :data="data" :active="busy"
      :notice="error" :seconds="seconds" @collapse="open = false"
      :pending="starting ? '正在启动任务…' : loading ? '正在读取日志…' : '尚无整理记录'" />
    <ConfirmDialog v-model="confirm" title="执行全部网盘本地 STRM 整理？"
      confirm-text="执行整理" alert-type="warning"
      alert-text="重新确认当前网盘身份和目录；不覆盖冲突、不改网盘源文件。Emby 可能将已改名条目重新识别，观看记录需要实际核对。"
      @confirm="apply">
      将根据已保存的智能命名规则，对全部已连接网盘的可靠匹配项执行整理。
    </ConfirmDialog>
  </div>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from "vue"
import StrmTaskLog from "./StrmTaskLog.vue"
import StrmLogArchive from "./StrmLogArchive.vue"
import ConfirmDialog from "../dialogs/ConfirmDialog.vue"

const props = defineProps({ api: { type: Object, default: null }, enabled: Boolean })
const job = ref({ status: "idle" })
const loading = ref(false)
const starting = ref("")
const mode = computed(() => starting.value || job.value.action || "apply")
const data = computed(() => starting.value ? null : job.value.status === "running" ? job.value : job.value.result)
const open = ref(false)
const seconds = ref(0)
let clock
const error = ref("")
const confirm = ref(false)
let timer = null
let disposed = false
const busy = computed(() => Boolean(starting.value) || job.value.status === "running")
const canApply = computed(() => job.value.status === "done" && job.value.action === "preview" &&
  ["complete", "partial"].includes(job.value.result?.status) &&
  Object.values(job.value.result?.drives || {}).some(drive => drive.naming))
function setJob(next) {
  clearInterval(clock)
  job.value = next || { status: "idle" }
  const elapsed = (next?.result || next)?.elapsed_ms || 0
  seconds.value = Math.floor(elapsed / 1000)
  if (next?.status === "running") {
    const start = Date.now()
    clock = setInterval(() => {
      seconds.value = Math.floor((elapsed + Date.now() - start) / 1000)
    }, 1000)
  }
}
function viewLog() {
  open.value = true
  if (!busy.value) poll()
}
function schedule() {
  clearTimeout(timer)
  if (!disposed && job.value.status === "running") timer = setTimeout(() => poll(), 2000)
}
async function poll(initial = false) {
  if (!props.api || loading.value || starting.value || disposed) return
  loading.value = true
  try {
    const res = await props.api.strmNamingStatus()
    if (!res?.success) throw new Error("status")
    if (disposed) return
    setJob(res.data)
    if (initial && busy.value) open.value = true
    error.value = ""
  } catch {
    if (!disposed) {
      error.value = busy.value ? "暂时无法读取整理日志，正在重试…" : "无法读取整理日志，请稍后重试。"
      if (initial) open.value = true
    }
  } finally {
    loading.value = false
    schedule()
  }
}
async function start(action) {
  if (!props.api || busy.value || loading.value || !props.enabled || disposed) return
  if (action === "apply" && !canApply.value) return
  clearTimeout(timer)
  starting.value = action
  open.value = true
  error.value = ""
  try {
    const res = await props.api.strmNamingStart(action)
    if (disposed) return
    if (!res?.success) {
      error.value = res?.message || "无法启动整理，请先保存配置。"
      return
    }
    setJob(res.data || { status: "running", action })
  } catch {
    if (!disposed) error.value = "启动请求未确认，请查看整理日志核对状态。"
  } finally {
    starting.value = ""
    schedule()
  }
}
function apply() {
  confirm.value = false
  start("apply")
}
onMounted(() => poll(true))
onBeforeUnmount(() => {
  disposed = true
  clearTimeout(timer)
  clearInterval(clock)
})
</script>
