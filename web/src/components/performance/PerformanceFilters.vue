<script setup lang="ts">
import { computed } from 'vue'

import DateFilter from '@/components/performance/DateFilter.vue'
import type { PerformanceQuery } from '@/composables/usePerformanceFilter'
import {
  RUN_ORDER,
  TASK_ORDERS,
  describeParameters,
  type TaskOrder,
  type WorkflowHistory,
} from '@/protocol/performance'

const props = defineProps<{
  workflows: WorkflowHistory[]
  workflow: string | null
  query: PerformanceQuery
  order: TaskOrder
}>()
const emit = defineEmits<{ update: [changes: Partial<PerformanceQuery>] }>()
const search = defineModel<string>('search', { required: true })

const workflowOptions = computed(() => props.workflows.map((row) => row.workflow))
const identifierOptions = computed(() => {
  const history = props.workflows.find((row) => row.workflow === props.workflow)
  const options = (history?.parameters ?? []).map((parameters) => ({
    value: JSON.stringify(parameters),
    text: describeParameters(parameters) || 'no parameters',
  }))
  return [{ value: '', text: 'All' }, ...options]
})
const hasDates = computed(() => props.query.since !== null || props.query.until !== null)

// The identifiers belong to one workflow, so another workflow clears them.
const pickedWorkflow = computed({
  get: () => props.workflow,
  set: (workflow) => emit('update', { workflow, parameters: null }),
})
const pickedIdentifiers = computed({
  get: () => props.query.parameters ?? '',
  set: (value) => emit('update', { parameters: value || null }),
})
const pickedOrder = computed({
  get: () => props.order.value,
  set: (value) => emit('update', { order: value === RUN_ORDER.value ? null : value }),
})

const since = computed({
  get: () => props.query.since,
  set: (value) => emit('update', { since: value }),
})
const until = computed({
  get: () => props.query.until,
  set: (value) => emit('update', { until: value }),
})
</script>

<template>
  <div class="pane-header performance-filters">
    <label class="filter-workflow" for="performance-workflow">
      Workflow
      <BFormSelect id="performance-workflow" v-model="pickedWorkflow" :options="workflowOptions" size="sm" />
    </label>
    <label class="filter-search" for="performance-search">
      Search
      <BFormInput id="performance-search" v-model="search" type="search" size="sm" placeholder="Task name" />
    </label>
    <label class="filter-identifiers" for="performance-identifiers">
      Identifiers
      <BFormSelect id="performance-identifiers" v-model="pickedIdentifiers" :options="identifierOptions" size="sm" />
    </label>
    <DateFilter id="performance-since" v-model="since" label="From" />
    <DateFilter id="performance-until" v-model="until" label="To" />
    <label class="filter-order" for="performance-order">
      Order by
      <BFormSelect id="performance-order" v-model="pickedOrder" :options="TASK_ORDERS" size="sm" />
    </label>
    <BButton
      v-if="hasDates"
      size="sm"
      variant="link"
      class="align-self-end"
      @click="emit('update', { since: null, until: null })"
    >
      Clear dates
    </BButton>
  </div>
</template>
