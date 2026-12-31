<script setup lang="ts">
import { computed } from 'vue'

import LoadError from '@/components/performance/LoadError.vue'
import TimelineStep from '@/components/performance/TimelineStep.vue'
import { useLoader } from '@/composables/useLoader'
import { SLOW_FACTOR, buildTimeline, isStop, type StepLine } from '@/protocol/timeline'
import { useConnectionStore } from '@/stores/connection'

const props = defineProps<{ workflow: string; batch: string; task: string }>()

const connection = useConnectionStore()
const { data, error, reload } = useLoader(
  () => ({ workflow: props.workflow, batch: props.batch, task: props.task }),
  ({ workflow, batch, task }, signal) => connection.performance.steps(workflow, batch, task, signal),
)

const timeline = computed(() => (data.value === null ? null : buildTimeline(data.value)))

// The instance bars count too: they show once their step opens.
function hasSlowBar(step: StepLine): boolean {
  return (step.slow && !step.stops) || step.bars.some((bar) => bar.slow && !isStop(bar))
}

const legend = computed(() => {
  const steps = timeline.value?.phases.flatMap((phase) => phase.steps) ?? []
  const marks = [
    { css: '', text: 'time taken', shown: true },
    {
      css: 'slow',
      text: `${SLOW_FACTOR}x the usual time or more`,
      shown: steps.some(hasSlowBar),
    },
    { css: 'stopped', text: 'rejected or errored', shown: steps.some((step) => step.stops) },
  ].filter((mark) => mark.shown)
  return marks.length > 1 ? marks : []
})
</script>

<template>
  <LoadError v-if="error" :message="error" @retry="reload" />
  <div v-else-if="timeline === null" class="text-secondary">Loading...</div>
  <div v-else class="timeline">
    <p v-if="timeline.waiting" class="mb-2">
      {{ timeline.waiting }} of {{ timeline.instances }} never started: a dependency did not complete.
    </p>
    <template v-if="timeline.phases.length">
      <div class="timeline-step timeline-head">
        <span />
        <span class="track">
          <span v-for="tick in timeline.ticks" :key="tick" :style="{ left: `${(tick / timeline.end) * 100}%` }">
            {{ tick }} s
          </span>
        </span>
        <span class="text-end">This batch</span>
        <span class="text-end usual">Usual</span>
      </div>
      <section v-for="group in timeline.phases" :key="group.phase">
        <h3 class="timeline-phase">{{ group.phase.replace(/_/g, ' ') }}</h3>
        <TimelineStep
          v-for="step in group.steps"
          :key="step.key"
          :step="step"
          :end="timeline.end"
          :ticks="timeline.ticks"
        />
      </section>
      <div v-if="legend.length" class="timeline-legend">
        <span v-for="mark in legend" :key="mark.css"><i class="timeline-bar" :class="mark.css" /> {{ mark.text }}</span>
      </div>
    </template>
    <p v-else-if="!timeline.waiting" class="text-secondary mb-0">No phase ran in this batch.</p>
  </div>
</template>
