<script setup lang="ts">
// One step of a phase. Over several instances it is a median, and it opens to
// one line per instance, the slowest first.

import { computed, ref } from 'vue'

import ExpandButton from '@/components/performance/ExpandButton.vue'
import TimelineTrack from '@/components/performance/TimelineTrack.vue'
import { formatSeconds } from '@/protocol/format'
import { isStop, type StepLine } from '@/protocol/timeline'

const props = defineProps<{ step: StepLine; end: number; ticks: number[] }>()

const open = ref(false)

const isGroup = computed(() => props.step.bars.length > 1)
const label = computed(() =>
  isGroup.value ? `Median of ${props.step.bars.length} instances` : (props.step.bars[0]?.instance ?? ''),
)

function factor(seconds: number): string {
  return props.step.usual ? `${(seconds / props.step.usual).toFixed(1)}x` : ''
}
</script>

<template>
  <div class="timeline-step">
    <ExpandButton v-if="isGroup" :open="open" @click="open = !open">{{ step.name }}</ExpandButton>
    <span v-else class="step-name">{{ step.name }}</span>
    <TimelineTrack
      :start="step.start"
      :seconds="step.seconds"
      :end="end"
      :ticks="ticks"
      :label="label"
      :slow="step.slow"
      :stops="step.stops"
    />
    <span class="seconds" :class="{ slow: step.slow }">
      <small v-if="step.slow">{{ factor(step.seconds) }}</small> {{ formatSeconds(step.seconds) }}
    </span>
    <span class="usual">{{ formatSeconds(step.usual) }}</span>
  </div>
  <template v-if="isGroup && open">
    <div v-for="(bar, i) in step.bars" :key="i" class="timeline-step instance">
      <span class="step-name">{{ bar.instance }}</span>
      <TimelineTrack
        :start="bar.start"
        :seconds="bar.seconds"
        :end="end"
        :ticks="ticks"
        :label="bar.instance"
        :slow="bar.slow"
        :stops="isStop(bar) ? bar.result : ''"
      />
      <span class="seconds" :class="{ slow: bar.slow }">
        <small v-if="bar.slow">{{ factor(bar.seconds) }}</small> {{ formatSeconds(bar.seconds) }}
      </span>
      <span class="usual" />
    </div>
  </template>
</template>
