<script setup lang="ts">
import { computed, ref } from 'vue'

import LoadError from '@/components/performance/LoadError.vue'
import PerformanceFilters from '@/components/performance/PerformanceFilters.vue'
import TaskRow from '@/components/performance/TaskRow.vue'
import { useLoader } from '@/composables/useLoader'
import { usePerformanceFilter } from '@/composables/usePerformanceFilter'
import { sortTasks, type BatchFilter } from '@/protocol/performance'
import { useConnectionStore } from '@/stores/connection'

const connection = useConnectionStore()
const { query, order, update } = usePerformanceFilter()

const search = ref('')

const workflows = useLoader(
  () => true,
  async (_, signal) => {
    // The hello settles the credential that the requests send.
    await connection.whenConnected()
    return connection.performance.workflows(signal)
  },
)

const workflow = computed(() => query.workflow ?? workflows.data.value?.[0]?.workflow ?? null)
const filter = computed<BatchFilter | null>(() => {
  if (workflow.value === null || workflows.data.value === null) return null
  const { parameters, since, until } = query
  return { workflow: workflow.value, parameters, since, until }
})
const tasks = useLoader(
  () => filter.value,
  async (value, signal) => ({ filter: value, rows: await connection.performance.tasks(value, signal) }),
)

// The place in the run order stays with the task under every sort.
const places = computed(() => new Map(tasks.data.value?.rows.map((row, i) => [row.task, i + 1])))
const shown = computed(() => {
  const text = search.value.trim().toLowerCase()
  const rows = tasks.data.value?.rows ?? []
  return sortTasks(rows, order.value).filter((row) => row.task.toLowerCase().includes(text))
})

const error = computed(() => workflows.error.value ?? tasks.error.value)
function retry() {
  if (workflows.error.value !== null) workflows.reload()
  else tasks.reload()
}
const emptyText = computed(() => {
  const { since, until } = query
  if (workflows.data.value?.length === 0) return 'No batch is stored yet.'
  if (tasks.data.value === null) return 'Loading...'
  if (tasks.data.value.rows.length) return 'No task has this name.'
  if (since !== null && until !== null && since > until) return 'From is after To.'
  return 'No batch matches these filters.'
})
</script>

<template>
  <div class="performance-layout">
    <div class="pane">
      <PerformanceFilters
        v-model:search="search"
        :workflows="workflows.data.value ?? []"
        :workflow="workflow"
        :query="query"
        :order="order"
        @update="update"
      />
      <LoadError v-if="error" :message="error" class="m-3" @retry="retry" />
      <div v-else class="pane-body" :aria-busy="tasks.loading.value">
        <table class="table table-sm performance-table mb-0" :class="{ 'is-loading': tasks.loading.value }">
          <thead>
            <tr>
              <th scope="col" class="col-index text-end">#</th>
              <th scope="col">Task</th>
              <th scope="col" class="col-value">Batches</th>
              <th scope="col" class="col-value">Median check time</th>
              <th scope="col" class="col-value">Median run time</th>
              <th scope="col" class="col-value">Median full time</th>
              <th scope="col" class="col-value">Error rate</th>
            </tr>
          </thead>
          <tbody v-if="tasks.data.value">
            <TaskRow
              v-for="row in shown"
              :key="`${tasks.data.value.filter.workflow}/${row.task}`"
              :row="row"
              :place="places.get(row.task) ?? 0"
              :filter="tasks.data.value.filter"
              :order="order"
            />
          </tbody>
        </table>
        <div v-if="!shown.length" class="text-secondary text-center py-4">{{ emptyText }}</div>
      </div>
    </div>
  </div>
</template>
