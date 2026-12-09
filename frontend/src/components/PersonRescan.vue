<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { getJSON } from '../api/client'
import { toast } from '../stores/toasts'

interface Person { id: number; space: string; name: string | null }
interface Finding { photo_id: number; face_id?: number; score?: number | null; reason: string }
interface Report {
  finished_at: string; photos: number; matched: number; flagged: number; findings: Finding[]
}
const emit = defineEmits<{scan: [params: {space: string; person_id: number}]}>()
const people = ref<Person[]>([])
const query = ref('')
const selected = ref<Person | null>(null)
const report = ref<Report | null>(null)
const page = ref(0)
const options = computed(() => {
  const term = query.value.trim().toLowerCase()
  return people.value.filter(p => p.name?.toLowerCase().includes(term) || String(p.id).includes(term))
})
const pageSize = 30
let request = 0
async function refresh() {
  const sequence = ++request
  const p = selected.value
  if (!p) return
  try {
    const data = await getJSON<Report | null>(`/api/person-rescan/report/${p.space}/${p.id}`)
    if (sequence === request && p === selected.value) report.value = data
  } catch (e) { toast((e as Error).message, 'error') }
}

watch(selected, () => { report.value = null; page.value = 0; void refresh() })
watch(query, () => {
  if (selected.value && !options.value.slice(0, 100).includes(selected.value)) selected.value = null
})
onMounted(async () => {
  try { people.value = await getJSON<Person[]>('/api/person-rescan/people') }
  catch (e) { toast((e as Error).message, 'error') }
})
defineExpose({ refresh })
</script>

<template>
  <section class="card">
    <h3>Rescan a person</h3>
    <p>Scan this person’s synced photos locally and check their tagged faces against other photos of the same person.</p>
    <form @submit.prevent="selected && emit('scan', { space: selected.space, person_id: selected.id })">
      <input v-model="query" class="input" placeholder="Filter by name or ID" aria-label="Filter people" />
      <select v-model="selected" class="select" aria-label="Person to rescan">
        <option :value="null">Select a person</option>
        <option v-for="p in options.slice(0, 100)" :key="p.space + p.id" :value="p">
          {{ p.name || 'Unnamed' }} · #{{ p.id }} · {{ p.space }}
        </option>
      </select>
      <button class="btn" :disabled="!selected">Start rescan</button>
      <RouterLink v-if="selected" class="btn" :to="`/utilities/faces/${selected.space}/${selected.id}`">
        Face gallery
      </RouterLink>
    </form>
    <p v-if="options.length > 100" class="muted">Showing the first 100 matches. Filter by name or ID to narrow the list.</p>
    <template v-if="report">
      <h4>Last completed scan · {{ new Date(report.finished_at).toLocaleString() }}</h4>
      <p>{{ report.photos }} photos in scope · {{ report.matched }} matched faces · {{ report.flagged }} possible misassignments</p>
      <p v-if="report.findings.length">Open a photo to review its face assignments.</p>
      <ul>
        <li v-for="f in report.findings.slice(page * pageSize, (page + 1) * pageSize)" :key="f.photo_id + '/' + f.face_id">
          <RouterLink :to="`/inspect/${selected?.space}/${f.photo_id}`">Photo #{{ f.photo_id }}</RouterLink>
          <template v-if="f.face_id"> · face #{{ f.face_id }}</template>
          · {{ f.reason }} <template v-if="f.score != null">({{ f.score.toFixed(2) }})</template>
        </li>
      </ul>
      <template v-if="report.findings.length > pageSize">
        <button class="btn" :disabled="!page" @click="page--">Previous</button>
        <button class="btn" :disabled="(page + 1) * pageSize >= report.findings.length" @click="page++">Next</button>
      </template>
    </template>
  </section>
</template>

<style scoped>
form { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2); }
</style>
