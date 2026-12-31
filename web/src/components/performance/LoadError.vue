<script setup lang="ts">
defineProps<{ message: string }>()
const emit = defineEmits<{ retry: [] }>()
</script>

<template>
  <div role="alert" class="text-danger">
    {{ message }}
    <BButton size="sm" variant="outline-secondary" class="ms-2" @click="emit('retry')">Retry</BButton>
  </div>
</template>
