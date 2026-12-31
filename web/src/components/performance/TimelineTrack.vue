<script setup lang="ts">
import { computed } from 'vue'

import { formatSeconds } from '@/protocol/format'

const props = defineProps<{
  start: number
  seconds: number
  end: number
  ticks: number[]
  label: string
  slow: boolean
  // Why the step stopped, or an empty text.
  stops: string
}>()

const tip = computed(
  () => `${props.label}: starts at ${formatSeconds(props.start)}, takes ${formatSeconds(props.seconds)}`,
)
// The texts of a bar in the right half open to the left, so they stay inside the track.
const isLate = computed(() => props.start + props.seconds / 2 > props.end / 2)

function percent(value: number): string {
  return `${(value / props.end) * 100}%`
}

const stopsStyle = computed(() =>
  isLate.value ? { right: percent(props.end - props.start) } : { left: percent(props.start + props.seconds) },
)
</script>

<template>
  <span class="track">
    <span v-for="tick in ticks" :key="tick" class="tick" :style="{ left: percent(tick) }" />
    <span
      role="img"
      class="timeline-bar"
      :class="{ stopped: stops, slow: slow && !stops, late: isLate }"
      :style="{ left: percent(start), width: percent(seconds) }"
      :aria-label="tip"
      :data-tip="tip"
    />
    <span v-if="stops" class="stops" :style="stopsStyle">{{ stops }}</span>
  </span>
</template>
