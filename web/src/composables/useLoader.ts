// One async read that follows its input. A new input aborts the read before
// it, and the last data stays on screen until the new data is there. The read
// waits while the input is null.

import { ref, shallowRef, watch, type Ref, type ShallowRef } from 'vue'

import { messageOf } from '@/protocol/errors'

export interface Loader<T> {
  data: ShallowRef<T | null>
  error: Ref<string | null>
  loading: Ref<boolean>
  // Read again with the same input.
  reload: () => void
}

export function useLoader<I, T>(input: () => I | null, load: (input: I, signal: AbortSignal) => Promise<T>): Loader<T> {
  const data = shallowRef<T | null>(null)
  const error = ref<string | null>(null)
  const loading = ref(false)
  const attempt = ref(0)

  watch(
    [input, attempt] as const,
    async ([value], _previous, onCleanup) => {
      const controller = new AbortController()
      onCleanup(() => controller.abort())
      loading.value = value !== null
      if (value === null) return
      try {
        const result = await load(value, controller.signal)
        if (controller.signal.aborted) return
        data.value = result
        error.value = null
      } catch (failure) {
        if (controller.signal.aborted) return
        data.value = null
        error.value = messageOf(failure)
      }
      loading.value = false
    },
    { immediate: true },
  )

  function reload() {
    attempt.value += 1
  }

  return { data, error, loading, reload }
}
