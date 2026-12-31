<script setup lang="ts">
// One date and time of the filter, as an ISO time or null. The browser reports
// a change on each key while a person types, so typing applies on Enter or on
// leaving the field. A pick from the calendar applies at once.

import { fromLocalInput, toLocalInput } from '@/protocol/format'

defineProps<{ id: string; label: string }>()
const model = defineModel<string | null>({ required: true })

let typing = false

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter') apply(event)
  else typing = true
}

function onChange(event: Event) {
  if (!typing) apply(event)
}

function apply(event: Event) {
  const input = event.target as HTMLInputElement
  typing = false
  const shown = toLocalInput(model.value)
  // A half typed date has no value: the field goes back to the applied one.
  if (input.validity.badInput) input.value = shown
  if (input.value !== shown) model.value = fromLocalInput(input.value)
}
</script>

<template>
  <label :for="id">
    {{ label }}
    <input
      :id="id"
      type="datetime-local"
      max="9999-12-31T23:59"
      class="form-control form-control-sm"
      :value="toLocalInput(model)"
      @keydown="onKeydown"
      @change="onChange"
      @blur="apply"
    />
  </label>
</template>
