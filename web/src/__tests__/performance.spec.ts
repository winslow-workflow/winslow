import { afterEach, describe, expect, it, vi } from 'vitest'

import { fromLocalInput, toLocalInput } from '@/protocol/format'
import {
  PerformanceReads,
  RUN_ORDER,
  TASK_ORDERS,
  describeParameters,
  performanceUrl,
  sortTasks,
  type TaskPerformance,
} from '@/protocol/performance'

const ROOT = 'http://host/api/performance/'
const FILTER = { workflow: 'etl', parameters: '{"day": 1}', since: '2026-01-01T00:00:00+01:00', until: null }

function answer(body: string, status = 200) {
  const fetched = vi.fn<typeof fetch>(async () => new Response(body, { status }))
  vi.stubGlobal('fetch', fetched)
  return fetched
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('the performance reads', () => {
  it('sits beside the websocket, under any prefix', () => {
    expect(performanceUrl('ws://127.0.0.1:8866/ws')).toBe('http://127.0.0.1:8866/api/performance/')
    expect(performanceUrl('wss://etl.example/winslow/ws')).toBe('https://etl.example/winslow/api/performance/')
  })

  it('sends the filter without its empty fields, and the credential of the moment', async () => {
    const fetched = answer('{"tasks": []}')
    let credential: string | null = null
    const reads = new PerformanceReads(ROOT, () => credential)
    await reads.tasks(FILTER)
    credential = 'fresh'
    await reads.tasks(FILTER)

    const [first, second] = fetched.mock.calls
    const url = first?.[0] as URL
    expect(Object.fromEntries(url.searchParams)).toEqual({
      workflow: 'etl',
      parameters: '{"day": 1}',
      since: '2026-01-01T00:00:00+01:00',
    })
    expect(first?.[1]?.headers).toEqual({})
    expect(second?.[1]?.headers).toEqual({ Authorization: 'Bearer fresh' })
  })

  it('passes the reason of the server, and names the endpoint when the server lacks it', async () => {
    const reads = new PerformanceReads(ROOT, () => null)
    answer('{"error": "ada lacks etl:view_task"}', 403)
    await expect(reads.workflows()).rejects.toThrow('ada lacks etl:view_task')
    answer('Not Found', 404)
    await expect(reads.workflows()).rejects.toThrow('--endpoints ws web api')
  })
})

describe('the task order', () => {
  const task = (name: string, run: number | null) => ({ task: name, run_seconds: run }) as TaskPerformance
  const tasks = [task('a', 2), task('b', null), task('c', 9), task('d', 2)]
  const sorted = (value: string) => {
    const order = TASK_ORDERS.find((item) => item.value === value) ?? RUN_ORDER
    return sortTasks(tasks, order)
      .map((row) => row.task)
      .join('')
  }

  it('keeps the run order for equal tasks and puts a task without a value last', () => {
    expect(sorted('run_seconds.asc')).toBe('adcb')
    expect(sorted('run_seconds.desc')).toBe('cadb')
    expect(sorted('priority')).toBe('abcd')
  })
})

describe('the filter texts', () => {
  it('describes the parameters by name', () => {
    expect(describeParameters({ product: 'spot', coin: 'ADA', days: 3 })).toBe('coin=ADA, days=3, product=spot')
  })

  it('takes a date input to a time and back', () => {
    expect(toLocalInput(fromLocalInput('2026-03-01T09:30'))).toBe('2026-03-01T09:30')
    expect([fromLocalInput(''), toLocalInput(null)]).toEqual([null, ''])
  })
})
