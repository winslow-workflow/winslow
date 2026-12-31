// The filter of the performance tab, kept in the query of the URL, so a link
// and the back button restore it.

import { computed, reactive } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { RUN_ORDER, TASK_ORDERS, type TaskOrder } from '@/protocol/performance'

export interface PerformanceQuery {
  workflow: string | null
  parameters: string | null
  since: string | null
  until: string | null
  order: string | null
}

export function usePerformanceFilter() {
  const route = useRoute()
  const router = useRouter()

  function field(name: keyof PerformanceQuery) {
    return computed(() => {
      const value = route.query[name]
      return typeof value === 'string' && value !== '' ? value : null
    })
  }

  // One computed per field, so a new order does not reload the tasks.
  const query: PerformanceQuery = reactive({
    workflow: field('workflow'),
    parameters: field('parameters'),
    since: field('since'),
    until: field('until'),
    order: field('order'),
  })
  const order = computed<TaskOrder>(() => TASK_ORDERS.find((item) => item.value === query.order) ?? RUN_ORDER)

  function update(changes: Partial<PerformanceQuery>) {
    const merged = Object.entries({ ...query, ...changes }).filter(([, value]) => value !== null)
    void router.push({ query: Object.fromEntries(merged) })
  }

  return { query, order, update }
}
