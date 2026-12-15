<template>
  <div class="strm-scan">
    <div class="d-flex align-center flex-wrap ga-2">
      <v-btn v-if="canScan" color="primary" variant="tonal" prepend-icon="mdi-refresh"
        :disabled="Boolean(busy)" @click="request(task)">
        {{ active ? (inbox ? '正在整理…' : '正在扫描…') : (inbox ? '立即整理中转目录' : '立即扫描 STRM') }}
      </v-btn>
      <v-btn v-if="!active || collapsed" color="primary" variant="text" size="small"
        :disabled="Boolean(busy) && !active" @click="active ? collapsed = false : request(task + '_status')">
        {{ active ? '展开日志' : (inbox ? '查看整理日志' : '查看扫描日志') }}
      </v-btn>
      <StrmLogArchive :api="api" :scope="task" :current-id="state.data?.log_id" />
    </div>
    <div v-if="canScan && !state.open" class="text-caption text-medium-emphasis mt-2">
      {{ inbox ? '按已保存的中转目录整理，须确认文件稳定后才移动。' : '扫描所有已连接网盘，按已保存的设置处理失效 STRM。' }}
    </div>
    <StrmTaskLog v-if="state.open && !collapsed" :data="state.data" :active="active" :mode="task"
      :notice="state.notice" :seconds="state.seconds"
      :pending="busy === task ? (inbox ? '正在请求整理…' : '正在请求扫描…') : '正在读取日志…'" @collapse="collapsed = true" />
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from "vue"
import StrmTaskLog from "./StrmTaskLog.vue"
import StrmLogArchive from "./StrmLogArchive.vue"

const props = defineProps({
  state: { type: Object, required: true },
  api: { type: Object, default: null },
  busy: { type: String, default: "" },
  canScan: Boolean,
  task: { type: String, default: "scan" },
})
const emit = defineEmits(["action"])
const collapsed = ref(false)
const inbox = computed(() => props.task === "inbox")
const active = computed(() => [props.task, props.task + "_status"].includes(props.busy))
onMounted(() => { if (inbox.value && !props.busy && !props.state.open) request("inbox_status") })
function request(action) {
  collapsed.value = false
  emit("action", action)
}
</script>

<style scoped>
.strm-scan { min-width: 0; }
</style>
