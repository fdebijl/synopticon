<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { getJSON, postJSON } from '../api/client'
import { confirm } from '../composables/useConfirm'
import { toast } from '../stores/toasts'

const spaces = ref<string[]>([])
const space = ref('')
const id = ref('')
const busy = ref(false)
const statusMessage = ref('Loading spaces…')
const valid = computed(() => /^[1-9]\d*$/.test(id.value) && Number.isSafeInteger(Number(id.value)))

onMounted(async () => {
  try {
    const status = await getJSON<{ spaces: string[]; nas_configured: boolean }>(
      '/api/utilities/persons/status',
    )
    spaces.value = status.spaces
    space.value = status.spaces[0] ?? ''
    statusMessage.value = !status.nas_configured ? 'Configure NAS credentials in Settings.' :
      space.value ? '' : 'Configure a NAS space in Settings.'
  } catch (e) {
    statusMessage.value = (e as Error).message
  }
})

async function unhide(): Promise<void> {
  if (busy.value || statusMessage.value || !valid.value) return
  const personId = Number(id.value)
  const selectedSpace = space.value
  busy.value = true
  try {
    if (!(await confirm({
      title: 'Unhide person',
      message: `Show person #${personId} in the ${selectedSpace} space in Synology Photos?`,
      okLabel: 'Unhide',
    }))) return
    await postJSON('/api/utilities/persons/unhide', {
      space: selectedSpace, person_id: personId, confirm: true,
    })
    toast(`Person #${personId} is visible in ${selectedSpace}.`, 'ok')
    id.value = ''
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="card">
    <h3>Unhide person by ID</h3>
    <p class="muted">Show a hidden person in Synology Photos using their numeric person ID.</p>
    <p v-if="statusMessage" class="muted">{{ statusMessage }}</p>
    <form v-else @submit.prevent="unhide">
      <label>Space
        <select v-model="space" class="select" :disabled="busy">
          <option v-for="s in spaces" :key="s" :value="s">{{ s }}</option>
        </select>
      </label>
      <label>Person ID
        <input v-model.trim="id" class="input" inputmode="numeric" required :disabled="busy" />
      </label>
      <button class="btn" :disabled="busy || !valid">Unhide person</button>
    </form>
  </section>
</template>

<style scoped>
form, label {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-2);
}
</style>
