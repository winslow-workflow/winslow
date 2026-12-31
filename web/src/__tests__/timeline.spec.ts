import { describe, expect, it } from 'vitest'

import type { ConstraintTiming, ExecutionTiming, PhaseTiming, TaskSteps } from '@/protocol/performance'
import { buildTimeline, median, tickValues } from '@/protocol/timeline'

const START = Date.parse('2026-01-05T09:00:00Z')
const at = (seconds: number) => new Date(START + seconds * 1000).toISOString()

function constraint(name: string, start: number, seconds: number, result = 'passed'): ConstraintTiming {
  return { name, result, started_at: at(start), seconds }
}

function phase(name: string, start: number, seconds: number | null, fields: Partial<PhaseTiming> = {}): PhaseTiming {
  return { phase: name, status: 'RUNNING', started_at: at(start), seconds, constraints: [], ...fields }
}

function execution(label: string, phases: PhaseTiming[], status = 'COMPLETED'): ExecutionTiming {
  return { key: label, label, parameters: {}, status, message: '', phases }
}

function steps(executions: ExecutionTiming[], usual: TaskSteps['usual'] = []): TaskSteps {
  return { workflow: 'etl', batch_uuid: 'b', task: 'load', executions, usual }
}

describe('buildTimeline', () => {
  it('orders the phases by their start and measures from the first phase of each instance', () => {
    const { phases } = buildTimeline(
      steps([
        execution('load', [
          phase('pre_run_check', 10, 1, { constraints: [constraint('check', 10, 1, 'rejected')] }),
          phase('run', 11, 4),
          phase('check', 20, 1, { constraints: [constraint('check', 20, 1)] }),
        ]),
      ]),
    )
    expect(phases.map((group) => [group.phase, group.steps.map((step) => [step.name, step.start])])).toEqual([
      ['pre_run_check', [['check', 0]]],
      ['run', [['run', 1]]],
      ['check', [['check', 10]]],
    ])
  })

  it('takes the median over the instances and lists the slowest one first', () => {
    const { phases } = buildTimeline(
      steps(['a', 'b', 'c'].map((label, i) => execution(label, [phase('run', 0, [2, 9, 4][i] ?? 0)]))),
    )
    const step = phases[0]?.steps[0]
    expect(step?.seconds).toBe(4)
    expect(step?.bars.map((bar) => bar.instance)).toEqual(['b', 'c', 'a'])
  })

  it('marks a step that takes 1.5 times its usual time', () => {
    const slow = (seconds: number, usually: number) => {
      const usual = [{ phase: 'run', constraint: null, samples: 5, seconds: usually }]
      return buildTimeline(steps([execution('a', [phase('run', 0, seconds)])], usual)).phases[0]?.steps[0]?.slow
    }
    expect([slow(2.9, 2), slow(3, 2)]).toEqual([false, true])
    // A step of a few milliseconds counts too.
    expect([slow(0.004, 0.004), slow(0.016, 0.004), slow(0, 0)]).toEqual([false, true, false])
  })

  it('counts the rejected and the errored instances', () => {
    const gate = (label: string, result: string) =>
      execution(label, [phase('runnability', 0, 1, { constraints: [constraint('SignOff', 0, 1, result)] })])
    const stops = (executions: ExecutionTiming[]) => buildTimeline(steps(executions)).phases[0]?.steps[0]?.stops
    expect(stops([gate('a', 'rejected'), gate('b', 'errored'), gate('c', 'passed')])).toBe(
      '1 of 3 rejected, 1 of 3 errored',
    )
    expect(stops([gate('a', 'rejected')])).toBe('rejected')
  })

  it('reads a rejected check as open before the run and as a stop after it', () => {
    const check = (name: string) =>
      execution('a', [phase(name, 0, 1, { constraints: [constraint('check', 0, 1, 'rejected')] })])
    const stops = (name: string) => buildTimeline(steps([check(name)])).phases[0]?.steps[0]?.stops
    expect([stops('pre_run_check'), stops('post_run_check')]).toEqual(['', 'rejected'])
  })

  it('counts the instances that a dependency held back', () => {
    const held = phase('pre_run_check', 0, 1, { status: 'FAILED' })
    const { waiting, instances } = buildTimeline(
      steps([
        execution('a', [held], 'BLOCKED'),
        execution('b', [{ ...held, status: 'ERROR' }], 'FAILED'),
        execution('c', [held, phase('run', 1, 1)], 'FAILED'),
        // This one blocked itself.
        execution('d', [{ ...held, status: 'BLOCKED' }], 'BLOCKED'),
      ]),
    )
    expect([waiting, instances]).toEqual([1, 4])
  })

  it('answers an empty timeline for a task without a phase', () => {
    const timeline = buildTimeline(steps([execution('a', [], 'BLOCKED')]))
    expect(timeline.phases).toEqual([])
    expect(timeline.end).toBeGreaterThan(0)
  })
})

describe('the numbers of the axis', () => {
  it('takes the middle value, or the mean of the two middle ones', () => {
    expect([median([3, 1, 2]), median([4, 1, 2, 3])]).toEqual([2, 2.5])
  })

  it('picks round ticks', () => {
    expect(tickValues(4.1)).toEqual([0, 1, 2, 3, 4])
    expect(tickValues(0.35)).toEqual([0, 0.1, 0.2, 0.3])
    expect(tickValues(130)).toEqual([0, 50, 100])
    expect(tickValues(0)).toEqual([0])
  })
})
