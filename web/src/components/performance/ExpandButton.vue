<script setup lang="ts">
// The toggle of a row that opens. The parent listens to the click: on the
// button, or on the whole row the button is in.
defineProps<{ open: boolean }>()
</script>

<template>
  <button type="button" class="expand-button" :aria-expanded="open"><slot /></button>
</template>
