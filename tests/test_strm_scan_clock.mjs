import test from "node:test"
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import vm from "node:vm"

const source = readFileSync(new URL("../frontend/cloudsubscribe/src/composables/useStrmScan.js", import.meta.url), "utf8")
  .replace(/^import .* from "vue"$/m, "")
  .replace(/^export /gm, "")

// Run the real composable with a deterministic browser clock and no Vue dependency.
function panel(task = "inbox") {
  let now = 0, sequence = 0, unmount
  const timers = new Map(), actions = []
  const schedule = (fn, ms, repeat) => {
    timers.set(++sequence, { fn, next: now + ms, repeat })
    return sequence
  }
  const useScan = vm.runInNewContext(source + "\nuseStrmScan", {
    reactive: value => value, onBeforeUnmount: fn => { unmount = fn },
    Date: { now: () => now }, performance: { now: () => now },
    setInterval: (fn, ms) => schedule(fn, ms, ms), setTimeout: (fn, ms) => schedule(fn, ms, 0),
    clearInterval: id => timers.delete(id), clearTimeout: id => timers.delete(id),
  })
  let snapshot = { status: "running", started_at: 10, elapsed_ms: 2000 }
  const busy = { value: "" }
  const scan = useScan({ runScopedMaintenance: async action => {
    actions.push(action)
    return { data: snapshot }
  } }, busy, task)
  const flush = () => new Promise(resolve => setImmediate(resolve))
  async function advance(ms) {
    await flush()
    const end = now + ms
    while (true) {
      const next = [...timers].sort((a, b) => a[1].next - b[1].next)[0]
      if (!next || next[1].next > end) break
      const [id, timer] = next
      now = timer.next
      if (timer.repeat) timer.next += timer.repeat
      else timers.delete(id)
      timer.fn()
      await flush()
    }
    now = end
  }
  return { ...scan, advance, timers, actions, busy, unmount, set: data => { snapshot = data } }
}

for (const status of ["partial", "complete", "failed"]) {
  test(status + " freezes final duration and keeps read-only polling", async () => {
    const p = panel()
    p.start("inbox_status")
    await p.advance(1000)
    p.set({ status, started_at: 10, elapsed_ms: 3021 })
    for (let i = 0; i < 6; i++) {
      await p.advance(1000)
      assert.equal(p.state.seconds, 3)
    }
    assert.deepEqual(p.actions, Array(4).fill("inbox_status"))
    assert.equal(p.timers.size, 1)
    p.set({ status: "running", started_at: 20, elapsed_ms: 0 })
    await p.advance(2000)
    assert.equal(p.state.seconds, 1)
    p.unmount()
    assert.equal(p.timers.size, 0)
  })
}

test("unchanged running snapshots do not rewind elapsed time", async () => {
  const p = panel()
  p.start("inbox_status")
  await p.advance(5000)
  assert.equal(p.state.seconds, 7)
  p.set({ status: "running", started_at: 10, elapsed_ms: 12000 })
  await p.advance(1000)
  assert.equal(p.state.seconds, 12)
  p.set({ status: "running", started_at: 30, elapsed_ms: 0 })
  await p.advance(2000)
  assert.equal(p.state.seconds, 0)
  p.unmount()
})

test("manual completion returns to a single inbox monitor", async () => {
  const p = panel()
  p.start("inbox_status")
  await p.advance(1000)
  p.set({ status: "complete", started_at: 20, elapsed_ms: 1234 })
  p.start("inbox")
  await p.advance(5000)
  assert.equal(p.state.seconds, 1)
  assert.equal(p.actions.filter(action => action === "inbox").length, 1)
  assert.equal(p.timers.size, 1)
  p.unmount()
})

test("regular STRM scan stops polling on completion", async () => {
  const p = panel("scan")
  p.start("scan")
  await p.advance(1000)
  p.set({ status: "complete", started_at: 10, elapsed_ms: 3200 })
  await p.advance(5000)
  assert.equal(p.state.seconds, 3)
  assert.equal(p.busy.value, "")
  assert.equal(p.timers.size, 0)
})
