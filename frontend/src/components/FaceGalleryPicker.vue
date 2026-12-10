<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { getJSON } from '../api/client'

interface Person { id: number; space: string; name: string | null }
const people = ref<Person[]>([])
const query = ref('')
const selected = ref<Person | null>(null)
const error = ref('')
const options = computed(() => {
  const term = query.value.trim().toLowerCase()
  return people.value.filter(p => p.name?.toLowerCase().includes(term) || String(p.id).includes(term))
})
onMounted(async () => {
  try { people.value = await getJSON<Person[]>('/api/face-gallery/people') }
  catch (e) { error.value = (e as Error).message }
})
</script>

<template>
  <section class="card">
    <h3>Face gallery</h3>
    <p>Browse a person’s synced face assignments in date order and open photos in Inspect.</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <div class="picker">
      <input v-model="query" class="input" placeholder="Filter by name or ID" aria-label="Filter gallery people" />
      <select v-model="selected" class="select" aria-label="Person to browse">
        <option :value="null">Select a person</option>
        <option v-for="p in options.slice(0, 100)" :key="p.space + p.id" :value="p">
          {{ p.name || 'Unnamed' }} · #{{ p.id }} · {{ p.space }}
        </option>
      </select>
      <RouterLink v-if="selected" class="btn" :to="`/utilities/faces/${selected.space}/${selected.id}`">Open gallery</RouterLink>
    </div>
    <p v-if="options.length > 100" class="muted">Showing the first 100 matches. Filter by name or ID to narrow the list.</p>
  </section>
</template>

<style scoped>
.picker { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2); }
</style>
