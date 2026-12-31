<script setup lang="ts">
// The past batches of one open task, a page at a time in the picked order.

import { computed, ref, shallowRef, watch } from 'vue'

import BatchRow from '@/components/performance/BatchRow.vue'
import LoadError from '@/components/performance/LoadError.vue'
import { useLoader } from '@/composables/useLoader'
import type { BatchFilter, BatchPerformance, TaskOrder } from '@/protocol/performance'
import { useConnectionStore } from '@/stores/connection'

const PAGE_SIZE = 50

const props = defineProps<{ task: string; filter: BatchFilter; order: TaskOrder }>()

const connection = useConnectionStore()
const offset = ref(0)
const rows = shallowRef<BatchPerformance[]>([])

const request = computed(() => ({
  filter: props.filter,
  task: props.task,
  page: {
    order: props.order.field ?? 'created_at',
    direction: props.order.direction,
    limit: PAGE_SIZE,
    offset: offset.value,
  },
}))
const { data, error, loading, reload } = useLoader(
  () => request.value,
  async ({ filter, task, page }, signal) => {
    return { offset: page.offset, ...(await connection.performance.batches(filter, task, page, signal)) }
  },
)

// Another filter or order starts at the first page. The flush runs before the loader sees the input.
watch(
  () => [props.filter, props.task, props.order],
  () => {
    offset.value = 0
  },
  { flush: 'sync' },
)
watch(data, (page) => {
  if (page === null) return
  if (page.offset === 0) {
    rows.value = page.batches
    return
  }
  // A batch that closed since the last page moves the others down by one.
  const known = new Set(rows.value.map((row) => row.batch_uuid))
  rows.value = [...rows.value, ...page.batches.filter((row) => !known.has(row.batch_uuid))]
})

// The rows of the last order do not stay under a new one that failed.
watch(error, (reason) => {
  if (reason !== null && offset.value === 0) rows.value = []
})

const next = computed(() => offset.value + PAGE_SIZE)
const hasMore = computed(() => data.value !== null && next.value < data.value.total)
</script>

<template>
  <BatchRow
    v-for="row in rows"
    :key="row.batch_uuid"
    :row="row"
    :workflow="filter.workflow"
    :task="task"
    :show-identifiers="filter.parameters === null"
  />
  <tr v-if="error || loading || hasMore" class="batch-row">
    <td />
    <td colspan="6">
      <LoadError v-if="error" :message="error" @retry="reload" />
      <span v-else-if="loading" class="text-secondary">Loading...</span>
      <BButton v-else size="sm" variant="link" class="p-0" @click="offset = next">
        Show more ({{ rows.length }} of {{ data?.total }})
      </BButton>
    </td>
  </tr>
</template>
