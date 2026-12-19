import { nextTick, ref } from "vue"

const INPUT = "#global-media-search, .search-bar-dialog input, .search-dialog input.search-native-input"
const SUBMIT = ".search-dialog .search-submit-btn, .search-bar-dialog .search-submit-btn"

// MP renders the season as a separate span. Keep the title from the selected
// suggestion even when the user only typed a few characters.
function subscriptionChoice(row) {
  const label = row.querySelector(".v-list-item-title")
  const type = row.querySelector(".v-list-item-subtitle")?.textContent?.trim()
  const mediaType = type === "电视剧" ? "tv" : type === "电影" ? "movie" : ""
  if (!label || !mediaType || !row.querySelector(".result-icon-wrapper")) return
  const title = Array.from(label.childNodes)
    .filter((node) => node.nodeType === 3)
    .map((node) => node.textContent)
    .join("")
    .trim()
  if (!title) return
  const season = Number(label.querySelector(".text-caption")?.textContent?.match(/\d+/)?.[0])
  return { title, mediaType, season: mediaType === "tv" && season > 0 ? season : undefined }
}

function resourceTarget(to) {
  if (to.path !== "/resource") return
  const q = to.query || {}
  if (q.result_type && q.result_type !== "torrent") return
  const media_type = { 电视剧: "tv", 电影: "movie", tv: "tv", movie: "movie" }[q.type]
  if (media_type !== "movie" && media_type !== "tv") return
  if (typeof q.title !== "string" || !q.title.trim() || typeof q.media_source !== "string") return
  if (typeof q.media_id !== "string" || !q.media_id.trim()) return
  const media_source = q.media_source === "tmdb" ? "themoviedb" : q.media_source
  const item = { title: q.title.trim(), year: q.year, media_type, media_source, media_id: q.media_id }
  if (media_source === "themoviedb") item.tmdb_id = q.media_id
  return item
}

export function useSearchIntercept({ onSearch, onExit, onMedia, isActive, router }) {
  const isSearchMode = ref(false)
  const searchKeyword = ref("")
  const currentSearchText = ref("")
  const searching = ref(false)
  let originalSearchPlaceholder = ""
  let topInput
  let removeGuard
  let revision = 0
  let closing = false

  function closeTopSearchDialog(dialog) {
    const close = dialog?.querySelector(".search-footer-mobile .v-btn, .search-close-btn, .close-btn")
    if (close) return close.click()
    // Let MP dismiss its desktop dropdown without cancelling our own search.
    closing = true
    try {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true }))
    } finally {
      closing = false
    }
  }

  async function handleSearch(keyword, choice) {
    const kw = (typeof keyword === "string" ? keyword : searchKeyword.value)?.trim()
    if (!kw) return
    const request = ++revision
    searchKeyword.value = currentSearchText.value = kw
    searching.value = isSearchMode.value = true
    try {
      const items = await onSearch(kw, choice?.mediaType)
      if (!choice || request !== revision || !isActive()) return
      const exact = items?.filter((item) => item.media_type === choice.mediaType && item.title?.trim() === kw)
      // A subscription title may match several adaptations. Keep the picker in that case.
      if (exact?.length === 1) await onMedia(exact[0], choice.season)
    } finally {
      if (request === revision) searching.value = false
    }
  }

  function handleEvent(e) {
    if (e.target?.closest?.(".cloud-title-search")) return
    if (closing || e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey || !isActive()) return
    const target = e.target
    if (e.key === "Escape") {
      if (isSearchMode.value && !document.querySelector(".v-overlay--active")) exitSearchMode()
      return
    }
    if (!target?.closest || (e.type === "keydown" && e.key !== "Enter")) return
    const dialog = target.closest(".search-dialog, .search-bar-dialog")
    const row = target.closest(".search-dialog .search-result-item")
    let choice
    if (row) {
      if (target.closest(".search-item-source-row, button, .v-btn, [role=group]")) return
      if (row.matches(".search-source-result-item")) {
        // MP 3.3.3 and 3.3.6 put film/TV first. Preserve music, people and collections.
        if (!dialog || row !== dialog.querySelector(".search-source-result-item")) return
      } else {
        choice = subscriptionChoice(row)
        if (!choice) return
      }
    } else if (!target.closest(SUBMIT) && !(e.type === "keydown" && target.matches(INPUT))) {
      return
    }
    const input = target.matches(INPUT) ? target : dialog?.querySelector(INPUT) || document.querySelector(INPUT)
    const kw = choice?.title || input?.value?.trim()
    if (!kw) return
    e.preventDefault()
    e.stopImmediatePropagation()
    closeTopSearchDialog(dialog || document.querySelector(".search-dialog, .search-bar-dialog"))
    handleSearch(kw, choice)
  }

  function setup() {
    window.addEventListener("keydown", handleEvent, { capture: true })
    window.addEventListener("click", handleEvent, { capture: true })
    // Only catch direct media-ID searches originating on this plugin page.
    const origin = router?.currentRoute?.value?.fullPath
    if (origin && router.beforeEach) {
      removeGuard = router.beforeEach((to, from) => {
        if (from.fullPath !== origin || !isActive()) return
        // The native film/TV search can navigate before any media ID is known.
        const q = to.query || {}
        if (to.path === "/browse/media/search" && q.type === "media" &&
            typeof q.title === "string" && q.title.trim()) {
          handleSearch(q.title)
          return false
        }
        const item = resourceTarget(to)
        if (!item) return
        revision++
        searching.value = false
        onMedia(item, Number(to.query.season) || undefined)
        return false
      })
    }
    nextTick(() => {
      if (!isActive()) return
      topInput = document.querySelector(INPUT)
      if (topInput) {
        originalSearchPlaceholder = topInput.getAttribute("placeholder") || ""
        topInput.setAttribute("placeholder", "在网盘资源中搜索电影、剧集...")
      }
    })
  }

  function cleanup() {
    revision++
    removeGuard?.()
    window.removeEventListener("keydown", handleEvent, { capture: true })
    window.removeEventListener("click", handleEvent, { capture: true })
    topInput?.setAttribute("placeholder", originalSearchPlaceholder)
  }

  function exitSearchMode() {
    revision++
    searching.value = isSearchMode.value = false
    searchKeyword.value = currentSearchText.value = ""
    onExit?.()
  }

  function clearSearch() {
    searchKeyword.value = ""
    if (isSearchMode.value) exitSearchMode()
  }

  return { isSearchMode, searchKeyword, currentSearchText, searching, handleSearch, exitSearchMode, clearSearch, setup, cleanup }
}
