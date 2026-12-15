<template>
  <div class="rounded-lg border pa-3">
    <div class="text-body-2 font-weight-medium mb-1">存量 STRM 整理（全部网盘）</div>
    <div class="text-caption text-medium-emphasis mb-2">
      仅整理本地 STRM 和已确认关联的字幕、图片、NFO。请先保存智能命名开关。预览不改文件；执行后自动请求已配置的 Emby 刷新。
      无可靠 TMDB 识别、同名冲突和无法确认归属的配套文件保留原状。
    </div>
    <div class="d-flex flex-wrap ga-2">
      <v-btn variant="tonal" size="small" color="primary" prepend-icon="mdi-eye-outline"
        :disabled="!enabled || busy || !api" @click="start('preview')">预览存量整理</v-btn>
      <v-btn variant="tonal" size="small" color="primary" prepend-icon="mdi-folder-sync-outline"
        :disabled="!enabled || busy || !canApply" @click="confirm = true">执行全部整理</v-btn>
      <v-btn variant="text" size="small" :disabled="!api || loading" @click="poll">刷新状态</v-btn>
    </div>
    <div v-if="job.status === 'running'" class="mt-3">
      <v-progress-linear color="primary" :indeterminate="!job.total"
        :model-value="job.total ? Math.min(100, (job.done || 0) / job.total * 100) : 0" />
      <div class="text-caption mt-1">
        {{ job.action === 'preview' ? '预览中' : '整理中' }} · {{ driveLabel(job.drive) }}
        {{ job.phase === 'inventory' ? '读取完整目录' : job.total ? `${job.done}/${job.total}` : '核对媒体' }}
      </div>
    </div>
    <v-alert v-if="error" type="warning" variant="tonal" density="compact" class="mt-2">{{ error }}</v-alert>
    <template v-if="job.status === 'done' && job.result">
      <div class="text-caption mt-3">本轮{{ job.action === 'preview' ? '预览' : '整理' }}：{{ statusLabel(job.result.status) }}</div>
      <div v-for="(drive, key) in job.result.drives || {}" :key="key" class="mt-2">
        <div class="text-body-2 font-weight-medium">{{ driveLabel(key) }}</div>
        <div v-if="drive.naming" class="text-caption">
          {{ job.action === 'preview' ? '拟' : '已' }}迁移 {{ job.action === 'preview' ? drive.updated || 0 : drive.naming.renamed || 0 }}，
          {{ job.action === 'preview' ? '拟新增' : '新增' }} {{ drive.created || 0 }}，
          无需改名 {{ drive.unchanged || 0 }}，待识别 {{ drive.naming.unrecognized || 0 }}，
          冲突 {{ drive.conflicts || 0 }}，配套文件 {{ drive.naming.sidecars || 0 }}，
          共享元数据待确认 {{ drive.naming.shared_pending || 0 }}
        </div>
        <div v-else class="text-caption text-medium-emphasis">
          {{ statusLabel(drive.status || 'partial') }} · 读取失败 {{ drive.read_failed || 0 }} · 无效 {{ drive.invalid || 0 }}
        </div>
        <details v-if="drive.naming?.examples?.length" class="mt-1 text-caption">
          <summary>路径变更示例（最多 60 条）</summary>
          <div v-for="(item, i) in drive.naming.examples" :key="i" class="pa-1" style="overflow-wrap:anywhere">
            <div class="text-medium-emphasis">{{ item.from || '新增' }}</div>
            <div>→ {{ item.to }}</div>
          </div>
        </details>
        <details v-if="drive.naming?.pending_examples?.length" class="mt-1 text-caption">
          <summary>待识别示例（最多 60 条）</summary>
          <div v-for="(name, i) in drive.naming.pending_examples" :key="i" style="overflow-wrap:anywhere">{{ name }}</div>
        </details>
      </div>
      <div v-if="job.action === 'apply'" class="text-caption mt-2">Emby 刷新：{{ job.result.emby_refresh || '未请求' }}</div>
    </template>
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
import ConfirmDialog from "../dialogs/ConfirmDialog.vue"

const props = defineProps({ api: { type: Object, default: null }, enabled: Boolean })
const job = ref({ status: "idle" })
const loading = ref(false)
const starting = ref(false)
const error = ref("")
const confirm = ref(false)
let timer = null
let disposed = false
const busy = computed(() => starting.value || job.value.status === "running")
const canApply = computed(() => job.value.status === "done" && job.value.action === "preview" &&
  ["complete", "partial"].includes(job.value.result?.status) &&
  Object.values(job.value.result?.drives || {}).some(drive => drive.naming))
const driveLabel = key => ({ "115": "Drive-115", quark: "Drive-Quark" })[key] || ""
const statusLabel = value => ({
  complete: "已完成", partial: "部分完成，需核对", busy: "其他任务运行中，请稍后重试",
  failed: "失败", not_connected: "未连接", unverified_account: "账号未验证",
  missing_explicit_media_root: "未配置媒体根目录", native_tasks_pending: "有转存任务待完成",
  disabled: "功能未启用", listener_unavailable: "播放监听未就绪"
})[value] || value
function schedule() {
  if (timer) clearTimeout(timer)
  if (!disposed && job.value.status === "running") timer = setTimeout(poll, 2000)
}
async function poll() {
  if (!props.api || loading.value || disposed) return
  loading.value = true
  try {
    const res = await props.api.strmNamingStatus()
    if (!res?.success) throw new Error("status")
    if (!disposed) job.value = res.data || { status: "idle" }
  } catch {
    if (!disposed) error.value = "无法读取整理状态，请点击刷新状态。"
  } finally {
    loading.value = false
    schedule()
  }
}
async function start(action) {
  if (!props.api || busy.value) return
  starting.value = true
  error.value = ""
  try {
    const res = await props.api.strmNamingStart(action)
    if (!res?.success) {
      error.value = res?.message || "无法启动整理，请先保存配置。"
      return
    }
    if (!disposed) job.value = res.data || { status: "running", action }
  } catch {
    error.value = "启动请求失败，请刷新状态确认任务是否已运行。"
  } finally {
    starting.value = false
    if (!disposed) await poll()
  }
}
function apply() {
  confirm.value = false
  start("apply")
}
onMounted(poll)
onBeforeUnmount(() => {
  disposed = true
  if (timer) clearTimeout(timer)
})
</script>
