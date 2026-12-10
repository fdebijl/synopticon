<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch, type ObjectDirective } from 'vue'
import { useRoute } from 'vue-router'
import PersonPickerDialog from '../components/review/PersonPickerDialog.vue'
import type { ReviewPersonSuggestion } from '../api/types'
import { getJSON, postJSON } from '../api/client'
import { useAuth } from '../stores/auth'



interface Face { id: number; photo_id: number; time: number | null; version: string }
interface Photo { id: number; filename: string | null; time: number | null; cache_key: string | null; unit_id: number | null }
interface Gallery { name: string | null; missing: number; missing_photos: Photo[]; faces: Face[] }

const route = useRoute()
const gallery = ref<Gallery | null>(null)
const error = ref('')
const marked = ref(new Set<number>())
const failed = ref(new Set<number>())
const showPhotos = ref(false)
const failedPhotos = ref(new Set<number>())
const onlyMarked = ref(false)
const { state } = useAuth()
const base = computed(() => `/api/face-gallery/${route.params.space}/${route.params.personId}`)
const storageKey = computed(() => `face-gallery-v2:${state.me?.username}:${base.value}`)
const date = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
const busy = ref(false)
const picking = ref(false)
const message = ref('')
async function queueActions(target: ReviewPersonSuggestion) {
  const url = base.value
  const selected = gallery.value?.faces.filter(f => marked.value.has(f.id)) ?? []
  if (busy.value || !selected.length) return
  busy.value = true
  let done = 0
  try {
    for (const face of selected) {
      if (base.value !== url) return
      await postJSON(`${url}/${face.id}/reassign`, { target_id: target.person_id })
      done++
    }
    message.value = `${done} reassignment review items queued. Open Apply to preview them.`
    picking.value = false
  } catch (e) { message.value = `${done} queued. ${(e as Error).message}` }
  finally { busy.value = false }
}
const newestFirst = ref(false)
try { newestFirst.value = localStorage.getItem('face-gallery-newest-first') === '1' } catch { /* optional preference */ }
watch(newestFirst, value => {
  try { localStorage.setItem('face-gallery-newest-first', value ? '1' : '0') } catch { /* optional preference */ }
})
function ordered<T extends {time: number | null}>(rows: T[]) {
  if (!newestFirst.value) return rows
  // The API puts unknown dates last in chronological order. Keep them there.
  const unknown = rows.findIndex(row => !row.time)
  return unknown < 0 ? rows.slice().reverse() : [...rows.slice(0, unknown).reverse(), ...rows.slice(unknown)]
}
const visible = computed(() => {
  const faces = gallery.value?.faces ?? []
  return ordered(onlyMarked.value ? faces.filter(f => marked.value.has(f.id)) : faces)
})
const photos = computed(() => ordered(gallery.value?.missing_photos ?? []))

// Native lazy loading may fetch several screens ahead. Assign src only after
// a tile has stayed on screen briefly, and cancel queued loads when it leaves.
const timers = new Map<HTMLImageElement, number>()
function stopLoading(img: HTMLImageElement) {
  window.clearTimeout(timers.get(img))
  timers.delete(img)
  if (!img.complete) img.removeAttribute('src')
}
const observer = new IntersectionObserver(entries => {
  for (const entry of entries) {
    const img = entry.target as HTMLImageElement
    stopLoading(img)
    if (entry.isIntersecting && entry.intersectionRatio > 0 && img.getAttribute('src') !== img.dataset.preview) {
      timers.set(img, window.setTimeout(() => {
        timers.delete(img)
        const box = img.getBoundingClientRect()
        if (box.bottom > 0 && box.top < window.innerHeight && img.dataset.preview) img.src = img.dataset.preview
      }, 120))
    }
  }
}, { threshold: [0, 0.001] })
const vViewportSrc: ObjectDirective<HTMLImageElement, string> = {
  mounted(img, { value }) { img.dataset.preview = value; observer.observe(img) },
  updated(img, { value, oldValue }) {
    if (value === oldValue) return
    stopLoading(img)
    img.removeAttribute('src')
    img.dataset.preview = value
    observer.unobserve(img)
    observer.observe(img)
  },
  beforeUnmount(img) { observer.unobserve(img); stopLoading(img) },
}
onBeforeUnmount(() => { observer.disconnect(); timers.forEach(id => window.clearTimeout(id)); timers.clear() })

watch(base, async (url, _, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  picking.value = false
  message.value = ''
  gallery.value = null
  error.value = ''
  marked.value = new Set()
  failed.value = new Set()
  showPhotos.value = false
  failedPhotos.value = new Set()
  onlyMarked.value = false
  try {
    const data = await getJSON<Gallery>(url)
    if (!active) return
    gallery.value = data
    try {
      const saved = new Set(JSON.parse(sessionStorage.getItem(storageKey.value) || '[]'))
      marked.value = new Set(data.faces.filter(f => saved.has(f.id)).map(f => f.id))
    } catch { /* selection still works when storage is disabled */ }
  } catch (e) { if (active) error.value = (e as Error).message }
}, { immediate: true })

function toggle(id: number) {
  if (marked.value.has(id)) marked.value.delete(id)
  else marked.value.add(id)
  saveMarks()
}

function saveMarks() {
  try { sessionStorage.setItem(storageKey.value, JSON.stringify([...marked.value])) } catch { /* tab memory only */ }
}
</script>

<template>
  <section class="page">
    <RouterLink to="/utilities">← Utilities</RouterLink>
    <h2>{{ gallery?.name || 'Face gallery' }} · #{{ route.params.personId }}</h2>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="!gallery">Loading faces…</p>
    <template v-else>
      <div class="tools">
        <span>{{ gallery.faces.length }} faces</span>
        <label><input type="checkbox" v-model="newestFirst" /> Newest first</label>
        <label><input type="checkbox" v-model="onlyMarked" /> Marked only ({{ marked.size }})</label>
      </div>
      <div v-if="marked.size" class="tools">
        <button class="btn" :disabled="busy" @click="picking = true">Queue reassignment…</button>
        <RouterLink to="/apply">Open Apply</RouterLink>
      </div>
      <p v-if="message" role="status">{{ message }}</p>
      <p class="muted">Click a face to mark it for inspection. Marks are saved in this tab.</p>
      <details v-if="gallery.missing && !onlyMarked" @toggle="showPhotos = ($event.currentTarget as HTMLDetailsElement).open">
        <summary>Show tagged photos without face boxes ({{ gallery.missing }})</summary>
        <div v-if="showPhotos" class="photos">
          <RouterLink v-for="photo in photos" :key="photo.id"
            :to="`/inspect/${route.params.space}/${photo.id}`">
            <img v-if="!failedPhotos.has(photo.id)" alt="" decoding="async"
              v-viewport-src="`/api/inspect/image/${route.params.space}/${photo.id}?size=sm&unit=${photo.unit_id ?? ''}&key=${encodeURIComponent(photo.cache_key || '')}`"
              @error="failedPhotos.add(photo.id)" />
            <span v-else>No preview</span>
            <span>{{ photo.filename || 'Photo #' + photo.id }}</span>
            <small>{{ photo.time ? date.format(photo.time * 1000) : 'Unknown date' }}</small>
          </RouterLink>
        </div>
      </details>
      <p v-if="!visible?.length">{{ onlyMarked ? 'No marked faces.' : 'No synced faces available.' }}</p>
      <div class="faces">
        <article v-for="face in visible" :key="face.id">
          <label class="tile" :class="{ selected: marked.has(face.id) }">
            <input type="checkbox" class="tick" :checked="marked.has(face.id)"
              :aria-label="`Select face #${face.id} in photo #${face.photo_id}`" @change="toggle(face.id)" />
            <img v-if="!failed.has(face.id)" alt="" width="96" height="96" decoding="async"
              v-viewport-src="`${base}/${face.id}?v=${face.version}`"
              @error="failed.add(face.id)" />
            <span v-else class="unavailable">No preview</span>
            <small>{{ face.time ? date.format(face.time * 1000) : 'Unknown date' }}</small>
          </label>
          <RouterLink v-if="marked.has(face.id)" :to="`/inspect/${route.params.space}/${face.photo_id}`">Inspect photo</RouterLink>
        </article>
      </div>
    </template>
    <PersonPickerDialog v-if="picking" mode="reassign"
      :source-label="`${marked.size} selected faces`" :space="String(route.params.space)"
      :source-key="base" :busy="busy"
      note="Queues reassignments. Apply writes them only when reassignments are enabled."
      @confirm="target => queueActions(target)" @cancel="picking = false" />
  </section>
</template>

<style scoped>
.tools { display: flex; flex-wrap: wrap; align-items: center; gap: 1.5rem; }
summary { cursor: pointer; }
.photos { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: .75rem; margin-block: .6rem; }
.photos a { display: grid; overflow-wrap: anywhere; }
.photos img { width: 100%; height: 110px; object-fit: contain; }
.faces { display: grid; grid-template-columns: repeat(auto-fill, minmax(100px, 1fr)); gap: .6rem; }
article { text-align: center; }
.tile { position: relative; display: grid; width: 100%; padding: 2px; background: var(--bg-sunken);
  color: inherit; border: 2px solid transparent; border-radius: var(--radius); cursor: pointer; }
.tile.selected { border-color: currentColor; }
.tile img, .unavailable { width: 100%; height: auto; aspect-ratio: 1; object-fit: contain; }
.unavailable { display: grid; place-items: center; }
.tick { position: absolute; right: 3px; top: 3px; width: 1.15rem; height: 1.15rem; }
small { padding: .2em; }
</style>
