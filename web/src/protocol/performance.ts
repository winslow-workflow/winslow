// The REST reads of the performance history and their types. The names mirror
// src/winslow/performance.py, and the paths src/winslow/serve/api.py.

export type SortField = 'created_at' | 'check_seconds' | 'run_seconds' | 'full_seconds' | 'error_rate'

export interface WorkflowHistory {
  workflow: string
  parameters: Record<string, unknown>[]
}

export interface Performance {
  executions: number
  check_seconds: number | null
  run_seconds: number | null
  full_seconds: number | null
  attempts: number
  errors: number
  error_rate: number | null
}

export interface TaskPerformance extends Performance {
  task: string
  index: number
  batches: number
}

export interface BatchPerformance extends Performance {
  batch_uuid: string
  created_at: string
  parameters: Record<string, unknown>
  code_version: string | null
  action: string
  dry_run: boolean
  force_run: boolean
  force_success: boolean
}

export interface TaskBatches {
  total: number
  batches: BatchPerformance[]
}

export interface ConstraintTiming {
  name: string
  result: string
  started_at: string
  seconds: number
}

export interface PhaseTiming {
  phase: string
  status: string | null
  started_at: string
  seconds: number | null
  constraints: ConstraintTiming[]
}

export interface ExecutionTiming {
  key: string
  label: string
  parameters: Record<string, unknown>
  status: string
  message: string
  phases: PhaseTiming[]
}

export interface UsualTime {
  phase: string
  constraint: string | null
  samples: number
  seconds: number
}

export interface TaskSteps {
  workflow: string
  batch_uuid: string
  task: string
  executions: ExecutionTiming[]
  usual: UsualTime[]
}

// The batches a read covers. parameters is the JSON text of one entry of
// WorkflowHistory.parameters. since and until are ISO 8601 times.
export interface BatchFilter {
  workflow: string
  parameters: string | null
  since: string | null
  until: string | null
}

export interface BatchPage {
  order: SortField
  direction: 'asc' | 'desc'
  limit: number
  offset: number
}

type Params = Record<string, string | number | null>

// The REST root beside a websocket URL: wss://host/prefix/ws gives https://host/prefix/api/performance/.
export function performanceUrl(wsUrl: string): string {
  return new URL('api/performance/', wsUrl.replace(/^ws/, 'http')).href
}

async function reasonOf(response: Response): Promise<string> {
  const body: unknown = await response.json().catch(() => null)
  if (body !== null && typeof body === 'object' && 'error' in body) return String(body.error)
  // Another route answered, so the server has no api endpoint.
  if (response.status === 404) {
    return 'This server does not serve the performance history. Start it with: winslow serve --endpoints ws web api'
  }
  return `the server answered ${response.status}`
}

export class PerformanceReads {
  // credential is a function: the wire replaces an expired credential.
  constructor(
    readonly url: string,
    readonly credential: () => string | null,
  ) {}

  private async get(path: string, params: Params, signal?: AbortSignal): Promise<unknown> {
    const target = new URL(path, this.url)
    for (const [name, value] of Object.entries(params)) {
      if (value !== null) target.searchParams.set(name, String(value))
    }
    const credential = this.credential()
    const headers: HeadersInit = credential === null ? {} : { Authorization: `Bearer ${credential}` }
    const response = await fetch(target, { headers, signal })
    if (!response.ok) throw new Error(await reasonOf(response))
    return response.json()
  }

  async workflows(signal?: AbortSignal): Promise<WorkflowHistory[]> {
    return ((await this.get('workflows', {}, signal)) as { workflows: WorkflowHistory[] }).workflows
  }

  async tasks(filter: BatchFilter, signal?: AbortSignal): Promise<TaskPerformance[]> {
    return ((await this.get('tasks', { ...filter }, signal)) as { tasks: TaskPerformance[] }).tasks
  }

  batches(filter: BatchFilter, task: string, page: BatchPage, signal?: AbortSignal): Promise<TaskBatches> {
    return this.get('batches', { ...filter, task, ...page }, signal) as Promise<TaskBatches>
  }

  steps(workflow: string, batch: string, task: string, signal?: AbortSignal): Promise<TaskSteps> {
    return this.get('steps', { workflow, batch, task }, signal) as Promise<TaskSteps>
  }
}

export interface TaskOrder {
  value: string
  text: string
  field: SortField | null
  direction: 'asc' | 'desc'
}

function bothWays(field: SortField, name: string): TaskOrder[] {
  return [
    { value: `${field}.asc`, text: `${name}, ascending`, field, direction: 'asc' },
    { value: `${field}.desc`, text: `${name}, descending`, field, direction: 'desc' },
  ]
}

// The run order of the workflow, with the newest batch first inside a task.
export const RUN_ORDER: TaskOrder = { value: 'priority', text: 'Priority', field: null, direction: 'desc' }

export const TASK_ORDERS: TaskOrder[] = [
  RUN_ORDER,
  ...bothWays('run_seconds', 'Run time'),
  ...bothWays('check_seconds', 'Check time'),
  ...bothWays('full_seconds', 'Full execution'),
  ...bothWays('error_rate', 'Error rate'),
]

// The tasks in the picked order. The server sends them in run order, and the
// sort is stable, so equal tasks keep it. A task without a value goes last.
export function sortTasks(tasks: TaskPerformance[], { field, direction }: TaskOrder): TaskPerformance[] {
  if (field === null || field === 'created_at') return tasks
  const sign = direction === 'desc' ? -1 : 1
  return [...tasks].sort((a, b) => {
    const [left, right] = [a[field], b[field]]
    if (left === null || right === null) return Number(left === null) - Number(right === null)
    return sign * (left - right)
  })
}

export function describeParameters(parameters: Record<string, unknown>): string {
  const entries = Object.entries(parameters).sort(([a], [b]) => a.localeCompare(b))
  return entries
    .map(([name, value]) => `${name}=${typeof value === 'string' ? value : JSON.stringify(value)}`)
    .join(', ')
}
