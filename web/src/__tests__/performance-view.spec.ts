import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { useConnectionStore } from '@/stores/connection'
import PerformanceView from '@/views/PerformanceView.vue'

const NUMBERS = { executions: 1, check_seconds: 0.5, full_seconds: 2, attempts: 4, errors: 1, error_rate: 0.25 }

function task(name: string, index: number, run: number) {
  return { ...NUMBERS, task: name, index, batches: 60, run_seconds: run }
}

function batch(id: number) {
  const flags = { dry_run: id === 0, force_run: false, force_success: false }
  const about = { created_at: '2026-01-05T09:00:00Z', parameters: { day: 1 }, code_version: 'r1', action: 'RUN' }
  return { ...NUMBERS, ...flags, ...about, batch_uuid: `batch-${id}`, run_seconds: 1 }
}

const STEPS = {
  workflow: 'etl',
  batch_uuid: 'batch-0',
  task: 'load',
  usual: [{ phase: 'run', constraint: null, samples: 3, seconds: 1 }],
  executions: ['load (a)', 'load (b)'].map((label) => ({
    key: label,
    label,
    parameters: {},
    status: 'COMPLETED',
    message: '',
    phases: [{ phase: 'run', status: 'RUN_FINISHED', started_at: '2026-01-05T09:00:00Z', seconds: 3, constraints: [] }],
  })),
}

function respond(url: URL): unknown {
  const offset = Number(url.searchParams.get('offset'))
  switch (url.pathname.split('/').pop()) {
    case 'workflows':
      return { workflows: ['etl', 'reports'].map((workflow) => ({ workflow, parameters: [{ day: 1 }, { day: 2 }] })) }
    case 'tasks':
      return { tasks: [task('extract', 0, 1), task('load', 1, 5)] }
    case 'batches':
      return { total: 60, batches: Array.from({ length: offset ? 10 : 50 }, (_, i) => batch(offset + i)) }
    default:
      return STEPS
  }
}

// Paths with this text fail while it is set.
let broken: string | null = null

async function open(path = '/performance') {
  const asked: URL[] = []
  vi.stubGlobal('fetch', async (url: URL) => {
    asked.push(url)
    if (broken !== null && url.href.includes(broken)) throw new Error('no route to host')
    return new Response(JSON.stringify(respond(url)))
  })
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/performance', component: PerformanceView }],
  })
  await router.push(path)
  const pinia = createPinia()
  useConnectionStore(pinia).state = 'connected'
  const view = mount(PerformanceView, { global: { plugins: [pinia, router] } })
  await flushPromises()
  const last = (name: string) => asked.filter((url) => url.pathname.endsWith(name)).pop()?.searchParams
  const count = (name: string) => asked.filter((url) => url.pathname.endsWith(name)).length
  return { view, router, last, count }
}

type View = Awaited<ReturnType<typeof open>>['view']

async function click(view: View, text: string) {
  await view
    .findAll('button')
    .find((button) => button.text().includes(text))
    ?.trigger('click')
  await flushPromises()
}

function taskNames(view: View) {
  return view.findAll('.task-row button').map((button) => button.text())
}

afterEach(() => {
  broken = null
  vi.unstubAllGlobals()
})

describe('the performance view', () => {
  it('shows the tasks of the first workflow in run order', async () => {
    const { view, last } = await open()
    expect(last('tasks')?.get('workflow')).toBe('etl')
    expect(view.findAll('.task-row')[1]?.text()).toBe('2load600.50 s5.00 s2.00 s25%')
  })

  it('reads the filter from the URL and writes a pick back to it', async () => {
    const { view, router, last } = await open(
      '/performance?workflow=reports&parameters={"day":2}&order=run_seconds.desc',
    )
    expect(last('tasks')?.get('parameters')).toBe('{"day":2}')
    expect(taskNames(view)).toEqual(['load', 'extract'])
    expect((view.get('#performance-identifiers').element as HTMLSelectElement).value).toBe('{"day":2}')

    await view.get('#performance-workflow').setValue('etl')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ workflow: 'etl', order: 'run_seconds.desc' })
    expect(last('tasks')?.get('parameters')).toBeNull()
  })

  it('filters the dates and clears them', async () => {
    const { view, last } = await open()
    await view.get('#performance-since').setValue('2026-01-05T09:00')
    await flushPromises()
    expect(last('tasks')?.get('since')).toBe(new Date('2026-01-05T09:00').toISOString())
    await click(view, 'Clear dates')
    expect(last('tasks')?.get('since')).toBeNull()
  })

  it('applies a typed date once, on leaving the field', async () => {
    const { view, last, count } = await open('/performance?since=2026-05-05T09:00:00Z')
    const field = view.get('#performance-since')
    const input = field.element as HTMLInputElement
    for (const year of ['0002', '0020', '0202', '2025']) {
      await field.trigger('keydown', { key: year.slice(-1) })
      await field.setValue(`${year}-04-03T09:00`)
    }
    await flushPromises()
    expect(count('tasks')).toBe(1)
    await field.trigger('blur')
    await flushPromises()
    expect(count('tasks')).toBe(2)
    expect(last('tasks')?.get('since')).toBe(new Date('2025-04-03T09:00').toISOString())

    // A half typed date reports no value and a bad input.
    Object.defineProperty(input, 'validity', { value: { badInput: true } })
    await field.trigger('keydown', { key: '1' })
    input.value = ''
    await field.trigger('blur')
    expect([input.value, count('tasks')]).toEqual(['2025-04-03T09:00', 2])
  })

  it('retries a read that failed', async () => {
    broken = 'workflows'
    const { view } = await open()
    expect(view.get('[role="alert"]').text()).toContain('no route to host')
    broken = null
    await click(view, 'Retry')
    expect(taskNames(view)).toEqual(['extract', 'load'])
  })

  it('keeps the shown batches when the next page fails, and drops them when a new order fails', async () => {
    const { view } = await open()
    await click(view, 'load')
    broken = 'offset=50'
    await click(view, 'Show more')
    expect(view.findAll('.about')).toHaveLength(50)
    broken = null
    await click(view, 'Retry')
    expect(view.findAll('.about')).toHaveLength(60)

    broken = 'order=run_seconds'
    await view.get('#performance-order').setValue('run_seconds.asc')
    await flushPromises()
    expect(view.findAll('.about')).toHaveLength(0)
    expect(view.get('[role="alert"]').text()).toContain('Retry')
  })

  it('searches by task name', async () => {
    const { view } = await open()
    await view.get('#performance-search').setValue('LOA')
    expect(taskNames(view)).toEqual(['load'])
    await view.get('#performance-search').setValue('nothing')
    expect(view.text()).toContain('No task has this name.')
  })

  it('opens the batches in the picked order, page by page, and starts again on a new order', async () => {
    const { view, last, count } = await open('/performance?order=full_seconds.desc')
    await click(view, 'load')
    expect([last('batches')?.get('order'), last('batches')?.get('direction')]).toEqual(['full_seconds', 'desc'])
    expect(view.text()).toContain('run, 1 task, r1, day=1')
    expect(view.findAll('.tag').map((tag) => tag.text())).toEqual(['dry run'])

    await click(view, 'Show more (50 of 60)')
    expect(view.findAll('.about')).toHaveLength(60)
    expect(view.text()).not.toContain('Show more')

    await view.get('#performance-order').setValue('run_seconds.asc')
    await flushPromises()
    expect([last('batches')?.get('order'), last('batches')?.get('offset')]).toEqual(['run_seconds', '0'])
    expect([count('tasks'), count('batches')]).toEqual([1, 3])
    expect(view.findAll('.about')).toHaveLength(50)
  })

  it('opens the steps of a batch and the instances of a step', async () => {
    const { view, last } = await open()
    await click(view, 'load')
    await view.get('.batch-row button').trigger('click')
    await flushPromises()
    expect([last('steps')?.get('workflow'), last('steps')?.get('batch')]).toEqual(['etl', 'batch-0'])
    expect(view.get('.timeline-step:not(.timeline-head) .seconds').text()).toBe('3.0x 3.00 s')
    await click(view, 'run')
    expect(view.findAll('.timeline-step.instance').map((row) => row.get('.step-name').text())).toEqual([
      'load (a)',
      'load (b)',
    ])
  })

  it('shows the reason when the server has no performance history', async () => {
    const pinia = createPinia()
    vi.stubGlobal('fetch', async () => new Response('{"error": "name a backend in STATE_STORE"}', { status: 501 }))
    useConnectionStore(pinia).state = 'connected'
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: PerformanceView }] })
    const view = mount(PerformanceView, { global: { plugins: [pinia, router] } })
    await flushPromises()
    expect(view.get('[role="alert"]').text()).toContain('STATE_STORE')
  })
})
