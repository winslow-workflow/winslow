// The lifecycle scene: the life of one task as a transit map. It reads the runs that trace/lifecycle.py recorded
// from the real runner, and turns each ladder of statuses into a route on the map. A page names one recorded run:
// its task, its run options and its start state. The page with explore: true lets the reader pick the run. A page
// with still: true shows the whole map with no run. A page with a sheet shows groups of terms with their
// explanations in place of the map.
import { schema } from '@openbooknetwork/kitap';
import { Sheet } from './sheet.mjs';

const { z, check } = schema;
const TASKS = ['WriteReport', 'CheckReport'];
const FLAGS = ['force_run', 'force_success', 'dry_run'];
const WORLDS = ['empty', 'done'];
const TRACE = 'uv run python book/trace/lifecycle.py';

// Each status moves the task from a place on the map to the next place, along a line. The key is "<place> <status>".
// A status with no line keeps the task where it is. In a dry run, RUNNING goes to the dry track. A task with only a
// check (is_noop) goes to the check alone, so it has a map of its own.
const START = { 'start INITIALIZED': ['start', null], 'start CHECKING_ELIGIBILITY': ['start', null], 'start READY_TO_PROCESS': ['start', null] };
const MOVES = {
  full: {
    ...START,
    'start CHECKING_COMPLETION': ['check', 'start-check'],
    'start CHECKING_DEPENDENCIES': ['deps', 'start-deps'],
    'start FORCE_SUCCESS': ['forced', 'start-forced'],
    'check FAILED': ['check', null],
    'check COMPLETED_PREVIOUSLY': ['previously', 'check-previously'],
    'check CHECKING_DEPENDENCIES': ['deps', 'check-deps'],
    'deps CHECKING_RUNNABILITY': ['gate', 'deps-gate'],
    'gate READY_TO_RUN': ['gate', null],
    'gate RUNNING': ['run', 'gate-run'],
    'gate DRY_RUNNING': ['dry', 'gate-dry'],
    'run RUN_FINISHED': ['join', 'run-join'],
    'dry RUN_FINISHED': ['join', 'dry-join'],
    'join CHECKING_COMPLETION': ['recheck', 'join-recheck'],
    'join FORCE_SUCCESS': ['forced', 'join-forced'],
    'recheck COMPLETED': ['completed', 'recheck-completed'],
    'recheck COMPLETED_PREVIOUSLY': ['previously', 'recheck-previously'],
    'recheck FAILED': ['failed', 'recheck-failed'],
  },
  check: {
    ...START,
    'start CHECKING_COMPLETION': ['check', 'start-check'],
    'start FORCE_SUCCESS': ['forced', 'start-forced'],
    'check COMPLETED': ['completed', 'check-completed'],
    'check FAILED': ['failed', 'check-failed'],
  },
};
const ENDS = ['completed', 'previously', 'failed', 'forced'];
// The places that a text can point at with [word](@place), and the run options, which point at their own lines.
const PLACES = ['start', 'check', 'deps', 'gate', 'run', 'dry', 'recheck', ...ENDS, 'force-run', 'force-success', 'dry-run'];

const Run = z.object({
  task: z.enum(TASKS), noop: z.boolean(), flags: z.array(z.enum(FLAGS)), world: z.enum(WORLDS),
  statuses: z.array(z.string()).min(1), report: z.boolean(),
}).strict();
const Flow = z.object({ winslow: z.string(), icons: z.record(z.string(), z.string()), runs: z.array(Run).min(1) }).strict();
const Page = z.object({
  task: z.enum(TASKS).default('WriteReport'), flags: z.array(z.enum(FLAGS)).default([]), world: z.enum(WORLDS).default('empty'),
  explore: z.boolean().default(false), still: z.boolean().default(false),
  sheet: Sheet.optional(),
}).strict();

const keyOf = (task, flags, world) => `${task}:${FLAGS.filter(f => flags.includes(f)).join('+') || 'plain'}/${world}`;

// A route walks the ladder over the moves of its map: one step for each status, with the place where the status
// leaves the task.
function routeOf(run) {
  const key = keyOf(run.task, run.flags, run.world), map = run.noop ? 'check' : 'full', dry = run.flags.includes('dry_run');
  const steps = run.statuses.reduce((done, status) => {
    const from = done.at(-1)?.at ?? 'start', name = dry && status === 'RUNNING' ? 'DRY_RUNNING' : status;
    const move = MOVES[map][`${from} ${name}`];
    if (!move) throw new Error(`run ${key}: the status ${status} at the place "${from}" has no line on the ${map} map, add "${from} ${name}" to MOVES.${map} in plugins/engines/flow/lifecycle.mjs`);
    return [...done, { status, at: move[0], line: move[1] }];
  }, []);
  const end = steps.at(-1).at;
  if (!ENDS.includes(end)) throw new Error(`run ${key}: the last status leaves the task at "${end}", and a route ends at one of ${ENDS.join(', ')}`);
  return { key, task: run.task, map, flags: run.flags, world: run.world, report: run.report, steps, end };
}

export default {
  file: 'flow.json',
  trace: TRACE,
  read(file, ctx) {
    const flow = ctx.readJson(file, Flow);
    const runs = flow.runs.map(run => ctx.attempt(file, () => routeOf(run))).filter(Boolean);
    return { winslow: flow.winslow, icons: flow.icons, runs: Object.fromEntries(runs.map(r => [r.key, r])) };
  },
  page(fields, { at }, ctx) {
    const page = check(Page, fields, at), key = keyOf(page.task, page.flags, page.world);
    if (!ctx.state.runs[key]) ctx.fail(at, `flow: no recorded run is ${key}, record the runs again: ${TRACE}`);
    return { key, explore: page.explore, still: page.still, sheet: page.sheet ?? null };
  },
  places: () => PLACES,
  bundle: state => ({ icons: state.icons, runs: state.runs }),
  credit: state => `The routes are recorded from the runner of winslow ${state.winslow}.`,
};
