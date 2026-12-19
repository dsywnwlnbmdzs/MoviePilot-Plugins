// node --test tests/resource-search.test.mjs
// Run the actual plugin composables with a small host adapter and no live requests.
import test from "node:test"
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { runInNewContext } from "node:vm"

const turn = () => new Promise((resolve) => setImmediate(resolve))
const pending = () => {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}
const tv = { title: "凡人修仙传", media_type: "tv", tmdb_id: 123 }
const response = (items) => ({ success: true, data: { items } })

function fixture(withRouter = true) {
  const window = new EventTarget()
  const document = { querySelector: () => null }
  const host = {
    window, document, AbortController, console, setTimeout, clearTimeout,
    ref: (value) => ({ value }), computed: (fn) => ({ get value() { return fn() } }),
    nextTick: queueMicrotask, watch() {}, onUnmounted() {},
    createPluginApi: (api) => api, prepareMediaItems: (items) => items, responseItems: (r) => r.data.items,
    getSourceName: (key) => key, getChannelDefaultIcon: () => "",
    KeyboardEvent: class extends Event { constructor(type, opts) { super(type, opts); this.key = opts.key } },
  }
  function load(name) {
    const source = readFileSync(new URL("../src/composables/" + name + ".js", import.meta.url), "utf8")
    return runInNewContext(source.replace(/import [^]*? from "[^"]+"\n/g, "").replaceAll("export function", "function")
      + "\n" + name, host)
  }
  const calls = []
  const api = {
    search: { tmdb: async (params) => { calls.push(params.title); return response([tv]) } },
    resource: {
      detail: async (item) => ({ data: { item: { ...item, seasons: [{season_number: 1},{season_number: 2}] } } }),
      searchResources: async ({ source }) => { calls.push(source); return response([]) },
      recommend: async () => response([]),
    },
  }
  const options = { api, showMessage: assert.fail, pluginConfig: { value: {} } }
  const data = load("useMediaData")(options)
  const detail = load("useMediaDetail")(options)
  const route = { fullPath: "/plugin/cloud/resource" }
  const router = { currentRoute: { value: route }, beforeEach(fn) { this.guard = fn; return () => delete this.guard } }
  const active = { value: true }
  const search = load("useSearchIntercept")({
    router: withRouter ? router : undefined, isActive: () => active.value, onMedia: detail.openMediaDetail,
    onSearch: data.performSearch, onExit: () => calls.push("exit"),
  })
  search.setup()
  const input = { value: "凡人", matches: (s) => s.includes("#global-media-search") }
  const label = { childNodes: [{ nodeType: 3, textContent: tv.title }, { nodeType: 1, textContent: "第 2 季" }],
    querySelector: () => ({ textContent: "第 2 季" }) }
  const row = { matches: () => false, querySelector: (s) => ({
    ".v-list-item-title": label, ".v-list-item-subtitle": { textContent: "电视剧" }, ".result-icon-wrapper": {},
  })[s] }
  const film = { matches: () => true }
  const dialog = { querySelector: (s) => s.includes("#global-media-search") ? input : s === ".search-source-result-item" ? film : null }
  function fire(kind, overrides = {}) {
    const e = new Event(kind === "enter" ? "keydown" : "click", { cancelable: true })
    Object.assign(e, { key: kind === "enter" ? "Enter" : undefined }, overrides)
    const target = {
      matches: (s) => kind === "enter" && input.matches(s),
      value: input.value,
      closest(s) {
        if (s.startsWith(".search-dialog,")) return dialog
        if (s.includes(".search-result-item")) return { subscription: row, film, toggle: film, music: { matches: () => true } }[kind]
        if (s.includes(".search-item-source-row")) return kind === "toggle"
        if (s.includes(".search-submit-btn")) return kind === "submit"
        return null
      },
    }
    Object.defineProperty(e, "target", {value: target})
    window.dispatchEvent(e)
    return e.defaultPrevented
  }
  return { search, active, detail, data, api, calls, fire, router, route }
}

test("subscription suggestion uses full title and season and opens cloud channels", async () => {
  const f = fixture()
  f.detail.syncAvailableChannels(["hdhive"])
  assert.ok(f.fire("subscription"))
  await turn()
  assert.deepEqual(f.calls, [tv.title, "hdhive"])
  assert.equal(f.detail.detailVisible.value, true)
  assert.equal(f.detail.activeDetailSeason.value, 2)
})

test("duplicate titles stay in picker", async () => {
  const f = fixture()
  f.api.search.tmdb = async () => response([tv, { ...tv, tmdb_id: 321 }])
  f.fire("subscription")
  await turn()
  assert.equal(f.data.mediaItems.value.length, 2)
  assert.equal(f.detail.detailVisible.value, false)
})

test("original media ID opens immediately, delayed options start one channel", async () => {
  const f = fixture()
  const to = { path: "/resource", query: { media_id: "123", media_source: "themoviedb", title: tv.title, type: "电视剧" } }
  assert.equal(f.router.guard(to, f.route), false)
  assert.equal(f.detail.detailVisible.value, true)
  await turn()
  assert.equal(f.detail.activeMedia.value.tmdb_id, "123")
  f.detail.syncAvailableChannels(["pansou"])
  f.detail.syncAvailableChannels(["pansou"])
  await turn()
  assert.deepEqual(f.calls, ["pansou"])
  assert.equal(f.router.guard(to, {fullPath: "/media"}), undefined)
  for (const query of [{result_type:"subtitle"}, {type:"音乐"}, {media_id:""}])
    assert.equal(f.router.guard({...to,query:{...to.query,...query}}, f.route), undefined)
  f.active.value = false
  assert.equal(f.router.guard(to, f.route), undefined)
  assert.equal(f.fire("subscription"), false)
  f.search.cleanup()
  assert.equal(f.router.guard, undefined)
})

test("only intended submit actions are captured and synthetic Escape does not exit", async () => {
  const f = fixture()
  for (const kind of ["enter", "submit", "film"]) assert.ok(f.fire(kind))
  for (const kind of ["close", "music", "toggle"]) assert.equal(f.fire(kind), false)
  assert.equal(f.fire("enter", {isComposing:true}), false)
  await turn()
  assert.deepEqual(f.calls, ["凡人", "凡人", "凡人"])
  assert.ok(f.search.isSearchMode.value)
  f.search.cleanup()
  assert.equal(f.fire("enter"), false)
})

test("late recommendations and old subscription responses cannot replace a new search", async () => {
  const f = fixture()
  const rec = pending(), old = pending()
  f.api.resource.recommend = () => rec.promise
  const task = f.data.loadRecommend("tv")
  f.api.search.tmdb = () => old.promise
  f.fire("subscription")
  f.api.search.tmdb = async () => response([{title:"诛仙"}])
  await f.search.handleSearch("诛仙")
  old.resolve(response([tv]))
  rec.resolve(response([{title:"榜单"}]))
  await task
  await turn()
  assert.equal(f.data.mediaItems.value[0].title, "诛仙")
  assert.equal(f.detail.detailVisible.value, false)
})

test("a regular poster still opens the first cloud channel with or without library episodes", async () => {
  for (const in_library of [true, false]) {
    const f = fixture()
    f.detail.syncAvailableChannels(["hdhive"])
    await f.detail.openMediaDetail({ ...tv, in_library })
    assert.equal(f.detail.detailVisible.value, true)
    assert.deepEqual(f.calls, ["hdhive"])
  }
})

test("episode selection while options and detail settle starts only one channel", async () => {
  const f = fixture()
  const request = pending()
  f.api.resource.detail = () => request.promise
  const opening = f.detail.openMediaDetail(tv)
  f.detail.syncAvailableChannels(["hdhive"])
  request.resolve({data:{item:tv}})
  await opening
  assert.deepEqual(f.calls, ["hdhive"])
})

test("unmount before title resolution cannot open another page's dialog", async () => {
  const f = fixture()
  f.fire("subscription")
  f.search.cleanup()
  f.data.cleanupTimers()
  await turn()
  assert.equal(f.detail.detailVisible.value, false)
})

test("manual native film search stays on the cloud grid before a media ID exists", async () => {
  const f = fixture()
  const to = {path: "/browse/media/search", query: {type: "media", title: "  此刻的生活 "}}
  assert.equal(f.router.guard(to, f.route), false)
  await turn()
  assert.deepEqual(f.calls, ["此刻的生活"])
  assert.ok(f.search.isSearchMode.value)
  for (const type of ["person","collection","music"]) {
    assert.equal(f.router.guard({...to, query: {...to.query,type}}, f.route), undefined)
  }
  assert.equal(f.router.guard(to, {fullPath:"/home"}), undefined)
  assert.equal(f.router.guard({...to, query:{type:"media",title:" "}}, f.route), undefined)
})

test("inline search needs no host input or router and uses the ordinary poster dialog", async () => {
  const source = readFileSync(new URL("../src/components/AppPageResource.vue", import.meta.url), "utf8")
  assert.match(source, /@submit.prevent="submitCloudTitle"/)
  const submit = source.match(/function submitCloudTitle\(\) \{[^]+?\n\}/)[0]
  for (const item of [tv, {title:"此刻的生活",media_type:"tv"}, {title:"电影样例",media_type:"movie"}]) {
    const f = fixture(false)
    f.api.search.tmdb = async ({ title }) => {
      f.calls.push(title)
      return response([item])
    }
    const scope = {...f.search, composing:true, searchInputRef:{value:null}}
    const send = runInNewContext(submit+"\nsubmitCloudTitle",scope)
    f.search.searchKeyword.value = "  " + item.title + " "
    send()
    assert.deepEqual(f.calls, [])
    scope.composing = false
    send()
    send()
    await turn()
    assert.deepEqual(f.calls, [item.title])
    assert.equal(f.data.mediaItems.value[0], item)
    f.detail.syncAvailableChannels(["hdhive","pansou"])
    await f.detail.openMediaDetail(f.data.mediaItems.value[0])
    assert.deepEqual(f.calls, [item.title,"hdhive"])
    assert.equal(f.detail.detailVisible.value, true)
    f.search.exitSearchMode()
    assert.equal(f.search.searchKeyword.value, "")
    f.search.cleanup()
  }
})
