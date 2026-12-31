<script setup lang="ts">
import { computed, ref } from 'vue'

import BatchTimeline from '@/components/performance/BatchTimeline.vue'
import ExpandButton from '@/components/performance/ExpandButton.vue'
import PerformanceCells from '@/components/performance/PerformanceCells.vue'
import { formatTimestamp, plural } from '@/protocol/format'
import { describeParameters, type BatchPerformance } from '@/protocol/performance'
import { batchPills } from '@/protocol/status'

const props = defineProps<{ row: BatchPerformance; workflow: string; task: string; showIdentifiers: boolean }>()

const open = ref(false)

const startedAt = computed(() => formatTimestamp(Date.parse(props.row.created_at) / 1000))
const about = computed(() => {
  const { action, executions, code_version, parameters } = props.row
  const identifiers = props.showIdentifiers ? describeParameters(parameters) : ''
  return [action.toLowerCase(), plural(executions, 'task'), code_version, identifiers].filter(Boolean).join(', ')
})
</script>

<template>
  <!-- The button in the row answers the keys, and its click bubbles to the row. -->
  <!-- eslint-disable-next-line vuejs-accessibility/click-events-have-key-events, vuejs-accessibility/no-static-element-interactions -->
  <tr class="row-clickable batch-row" @click="open = !open">
    <td />
    <td colspan="2">
      <ExpandButton :open="open">{{ startedAt }}</ExpandButton>
      <span v-for="pill in batchPills(row)" :key="pill.css" class="tag ms-2" :class="pill.css">{{ pill.label }}</span>
      <div class="about text-secondary">{{ about }}</div>
    </td>
    <PerformanceCells :row="row" />
  </tr>
  <tr v-if="open" class="batch-row">
    <td />
    <td colspan="6"><BatchTimeline :workflow="workflow" :batch="row.batch_uuid" :task="task" /></td>
  </tr>
</template>
