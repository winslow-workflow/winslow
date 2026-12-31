<script setup lang="ts">
import { ref } from 'vue'

import ExpandButton from '@/components/performance/ExpandButton.vue'
import PerformanceCells from '@/components/performance/PerformanceCells.vue'
import TaskBatches from '@/components/performance/TaskBatches.vue'
import type { BatchFilter, TaskOrder, TaskPerformance } from '@/protocol/performance'

defineProps<{ row: TaskPerformance; place: number; filter: BatchFilter; order: TaskOrder }>()

const open = ref(false)
</script>

<template>
  <!-- The button in the row answers the keys, and its click bubbles to the row. -->
  <!-- eslint-disable-next-line vuejs-accessibility/click-events-have-key-events, vuejs-accessibility/no-static-element-interactions -->
  <tr class="row-clickable task-row" @click="open = !open">
    <td class="col-index text-secondary text-end">{{ place }}</td>
    <td>
      <ExpandButton :open="open">{{ row.task }}</ExpandButton>
    </td>
    <td class="col-value">{{ row.batches }}</td>
    <PerformanceCells :row="row" />
  </tr>
  <TaskBatches v-if="open" :task="row.task" :filter="filter" :order="order" />
</template>
