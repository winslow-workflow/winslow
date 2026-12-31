<script setup lang="ts">
import { formatRate, formatSeconds } from '@/protocol/format'
import type { Performance } from '@/protocol/performance'

defineProps<{ row: Performance }>()
</script>

<template>
  <td class="col-value">{{ formatSeconds(row.check_seconds) }}</td>
  <td class="col-value">{{ formatSeconds(row.run_seconds) }}</td>
  <td class="col-value">{{ formatSeconds(row.full_seconds) }}</td>
  <td class="col-value" :title="`${row.errors} of ${row.attempts}`">{{ formatRate(row.error_rate) }}</td>
</template>
