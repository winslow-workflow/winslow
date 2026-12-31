// The timeline of one task in one batch: the phases and steps of every
// instance on one time axis, beside the usual time of each step.

import type { ExecutionTiming, PhaseTiming, TaskSteps } from './performance'

// A step is slow from this factor over its usual time.
export const SLOW_FACTOR = 1.5

const TICKS = 4
const PROBE_PHASES = new Set(['checkability', 'check'])
// The run is the one step without a constraint of its own: the phase holds its time.
const RUN = 'run'

export type StepResult = 'passed' | 'rejected' | 'errored' | 'open'

// One step of one instance. start is in seconds after the first phase of the instance.
export interface StepBar {
  instance: string
  start: number
  seconds: number
  result: StepResult
  slow: boolean
}

// The same step over the instances of the task: the median bar, and one bar per instance.
export interface StepLine {
  key: string
  name: string
  start: number
  seconds: number
  usual: number | null
  slow: boolean
  // "rejected", or "2 of 6 errored". Empty when every instance passed.
  stops: string
  bars: StepBar[]
}

export interface PhaseLines {
  phase: string
  steps: StepLine[]
}

export interface Timeline {
  end: number
  ticks: number[]
  phases: PhaseLines[]
  // The instances that a dependency held back before their first check.
  waiting: number
  instances: number
}

interface RawStep extends Omit<StepBar, 'slow'> {
  phase: string
  name: string
}

export function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b)
  const middle = Math.floor(sorted.length / 2)
  const upper = sorted[middle] ?? 0
  return sorted.length % 2 ? upper : ((sorted[middle - 1] ?? 0) + upper) / 2
}

// The items per key, in the order the keys first appear.
function groupBy<T>(items: T[], keyOf: (item: T) => string): Map<string, T[]> {
  const groups = new Map<string, T[]>()
  for (const item of items) {
    const group = groups.get(keyOf(item))
    if (group) group.push(item)
    else groups.set(keyOf(item), [item])
  }
  return groups
}

// Round tick values from zero, about count of them.
export function tickValues(end: number, count = TICKS): number[] {
  if (!(end > 0)) return [0]
  const raw = end / count
  const power = 10 ** Math.floor(Math.log10(raw))
  const step = power * ([1, 2, 5].find((factor) => raw <= factor * power * 1.4) ?? 10)
  return Array.from({ length: Math.floor(end / step) + 1 }, (_, i) => Number((i * step).toPrecision(12)))
}

function resultOf(name: string, result: string, phase: string): StepResult {
  // A check before the run that finds work to do has rejected nothing.
  if (name === 'check' && result === 'rejected' && phase !== 'post_run_check') return 'open'
  return result as StepResult
}

function stepsOf({ label, phases }: ExecutionTiming): RawStep[] {
  const first = Date.parse(phases[0]?.started_at ?? '')
  const since = (moment: string) => (Date.parse(moment) - first) / 1000

  return phases.flatMap(({ phase, status, started_at, seconds, constraints }) => {
    if (seconds === null) return []
    const own = { instance: label, phase }
    const steps = constraints.map((item): RawStep => {
      const result = resultOf(item.name, item.result, phase)
      return { ...own, name: item.name, start: since(item.started_at), seconds: item.seconds, result }
    })
    if (phase !== RUN) return steps
    const result = status === 'ERROR' ? 'errored' : 'passed'
    return [{ ...own, name: RUN, start: since(started_at), seconds, result }, ...steps]
  })
}

// A dependency that did not complete leaves the first check FAILED. A task that
// blocks itself leaves it BLOCKED.
function isWaiting({ status, phases }: ExecutionTiming): boolean {
  const own = phases.filter((phase: PhaseTiming) => !PROBE_PHASES.has(phase.phase))
  const last = own[own.length - 1]
  const isHeld = last?.phase === 'pre_run_check' && last.status === 'FAILED'
  return isHeld && (status === 'BLOCKED' || status === 'FAILED')
}

export function isStop({ result }: StepBar): boolean {
  return result === 'rejected' || result === 'errored'
}

function describeStops(bars: StepBar[]): string {
  return (['rejected', 'errored'] as const)
    .map((result) => ({ result, count: bars.filter((bar) => bar.result === result).length }))
    .filter(({ count }) => count > 0)
    .map(({ result, count }) => (bars.length === 1 ? result : `${count} of ${bars.length} ${result}`))
    .join(', ')
}

function isSlow(seconds: number, usual: number | null): boolean {
  return usual !== null && seconds > usual && seconds >= SLOW_FACTOR * usual
}

function toLine(key: string, steps: RawStep[], usual: number | null): StepLine {
  const seconds = median(steps.map((step) => step.seconds))
  const bars = steps.map(({ instance, start, seconds, result }): StepBar => {
    return { instance, start, seconds, result, slow: isSlow(seconds, usual) }
  })
  return {
    key,
    name: steps[0]?.name ?? '',
    start: median(steps.map((step) => step.start)),
    seconds,
    usual,
    slow: isSlow(seconds, usual),
    stops: describeStops(bars),
    bars: [...bars].sort((a, b) => b.seconds - a.seconds),
  }
}

export function buildTimeline({ executions, usual }: TaskSteps): Timeline {
  const usualByKey = new Map(usual.map((item) => [`${item.phase}/${item.constraint ?? RUN}`, item.seconds]))
  const steps = executions.flatMap(stepsOf)
  const byPhase = groupBy(steps, (step) => step.phase)

  // In the order they ran: a check that a dependent task asked for comes after the run.
  const phases = [...byPhase]
    .map(([phase, own]) => ({ phase, own, start: median(own.map((step) => step.start)) }))
    .sort((a, b) => a.start - b.start)
    .map(({ phase, own }): PhaseLines => {
      const byStep = groupBy(own, (step) => `${phase}/${step.name}`)
      return { phase, steps: [...byStep].map(([key, same]) => toLine(key, same, usualByKey.get(key) ?? null)) }
    })

  const last = steps.reduce((end, step) => Math.max(end, step.start + step.seconds), 0.01)
  return {
    // The margin keeps the last bar inside the axis.
    end: last * 1.02,
    ticks: tickValues(last),
    phases,
    waiting: executions.filter(isWaiting).length,
    instances: executions.length,
  }
}
