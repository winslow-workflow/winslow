// The graph scene: the dependencies of a workflow, from the data that trace/dependencies.py recorded. A page shows a
// sheet, the lookup of the declarations of one task, the resolved graph, its execution order, or a recorded headless
// run played on the graph. The node half checks the pages and lays out each graph.
import { schema } from '@openbooknetwork/kitap';
import { Sheet } from './sheet.mjs';

const { z, check } = schema;
const TRACE = 'uv run python book/trace/dependencies.py';
const FORMS = ['class', 'name', 'class name', 'group', 'self'];
const VIEWS = ['graph', 'order', 'lookup', 'run'];

const Declared = z.object({ text: z.string(), forms: z.array(z.enum(FORMS)), matches: z.array(z.string()) }).strict();
const Dropped = z.object({ name: z.string(), reason: z.enum(['ineligible', 'depends_on']) }).strict();
const Task = z.object({
  name: z.string(), class: z.string(), base: z.string(), groups: z.array(z.string()), declared: z.array(Declared),
  premier: z.boolean(), terminal: z.boolean(), eligible: z.boolean().optional(), priority: z.number().int().optional(),
  step: z.number().int().optional(), index: z.number().int().optional(), deps: z.array(z.string()).optional(),
  dropped: z.array(Dropped).optional(),
}).strict();
const Row = z.tuple([z.string(), z.array(z.string())]);
const Tables = z.object({ name: z.array(Row), 'class name': z.array(Row), group: z.array(Row) }).strict();
const Failure = z.object({ type: z.string(), message: z.string(), cycle: z.array(z.string()) }).strict();
const Case = z.object({
  id: z.string(), workflow: z.string(), options: z.array(z.string()), tables: Tables, tasks: z.array(Task).min(1),
  error: Failure.nullable(), cli: z.array(z.string()),
}).strict();
const Write = z.object({ task: z.string(), status: z.string(), message: z.string() }).strict();
const Run = z.object({
  id: z.string(), case: z.string(), argv: z.array(z.string()), batch: z.array(z.string()), fails: z.string().nullable(),
  failure: z.string().nullable(), writes: z.array(Write).min(1), start: z.number().int(), final: z.record(z.string(), z.string()),
  log: z.array(z.object({ at: z.number().int(), text: z.string() }).strict()),
}).strict();
const Graph = z.object({
  winslow: z.string(), icons: z.record(z.string(), z.string()), cases: z.array(Case).min(1), runs: z.array(Run).min(1),
}).strict();
const Page = z.object({
  sheet: Sheet.optional(), view: z.enum(VIEWS).default('graph'), case: z.string().optional(), task: z.string().optional(),
  focus: z.array(z.string()).default([]), run: z.string().optional(), explore: z.boolean().default(false),
}).strict();

// The sizes, in the units of the picture. A declaration line is 18 high, and a character of it about 8 wide.
const CARD = { w: 190, h: 54 }, GAP = 104, MARGIN = 44, HEADS = 40, LANE = 16, LINE = 18, CHAR = 8;

// The declaration under a card, as Python writes it: a class bare, a string in quotes, more than one in a tuple. A
// tuple wider than the card puts each entry on its own line.
function declaration(t) {
  const parts = t.declared.map(d => ({ text: d.forms[0] === 'class' ? d.text : `"${d.text}"`, missing: !d.matches.length }));
  if (parts.length < 2) return parts.map(p => [{ text: '= ' }, p]);
  const width = 4 + parts.reduce((n, p) => n + p.text.length + 2, 0);
  if (width * CHAR <= CARD.w + 30) return [[{ text: '= (' }, ...parts.flatMap((p, i) => i ? [{ text: ', ' }, p] : [p]), { text: ')' }]];
  return parts.map((p, i) => [{ text: i ? '   ' : '= (' }, p, { text: i < parts.length - 1 ? ',' : ')' }]);
}

// The height that a card takes in its column: the card, its declaration lines, a line for a stamp and a space. A task
// that is ineligible, or that a depends_on drops, gets a stamp under its card.
const stamped = t => t.eligible === false || t.dropping;
const slot = t => CARD.h + 12 + Math.max(declaration(t).length, 1) * LINE + (stamped(t) ? LINE + 4 : 0) + 22;

// One column for each step of a run, in the order of the pipeline. The columns stand centred on the tallest one.
function columns(tasks, top) {
  const bySteps = Object.values(Object.groupBy(tasks, t => t.step)).map(col => col.toSorted((a, b) => a.index - b.index));
  const height = col => col.reduce((n, t) => n + slot(t), 0);
  const tallest = Math.max(...bySteps.map(height));
  return Object.fromEntries(bySteps.flatMap(col => col.map((t, row) => [t.name, {
    x: MARGIN + t.step * (CARD.w + GAP),
    y: top + (tallest - height(col)) / 2 + col.slice(0, row).reduce((n, u) => n + slot(u), 0),
  }])));
}

// A graph that did not resolve has no order, so its tasks stand on a circle. A task in the top half has its
// declaration above the card, out of the way of the arrows.
function circle(tasks) {
  const n = tasks.length, r = n <= 2 ? 230 : 200, start = n <= 2 ? Math.PI : -Math.PI / 2;
  const angles = tasks.map((_, i) => start + (2 * Math.PI * i) / n);
  const xs = angles.map(a => r * 1.3 * Math.cos(a)), ys = angles.map(a => r * Math.sin(a));
  const dx = MARGIN - Math.min(...xs), dy = MARGIN + 2 * LINE - Math.min(...ys);
  return Object.fromEntries(tasks.map((t, i) => [t.name, { x: Math.round(xs[i] + dx), y: Math.round(ys[i] + dy), above: ys[i] < -1 }]));
}

// An arrow points from a dependency to the task that waits for it. Between neighbour columns it is a smooth curve.
function curve(a, b) {
  const x1 = a.x + CARD.w, y1 = a.y + CARD.h / 2, x2 = b.x - 12, y2 = b.y + CARD.h / 2, k = (x2 - x1) / 2;
  return `M${x1} ${y1} C${x1 + k} ${y1} ${x2 - k} ${y2} ${x2} ${y2}`;
}

// An arrow that skips a column rises to its own lane above the cards, runs along it and drops into its task.
function lane(a, b, y, k) {
  const r = 12, x1 = a.x + CARD.w, y1 = a.y + CARD.h / 2, x2 = b.x - 12, y2 = b.y + CARD.h / 2;
  const xa = x1 + 26 + k * 12, xb = b.x - 34 - k * 12;
  return `M${x1} ${y1} H${xa - r} Q${xa} ${y1} ${xa} ${y1 - r} V${y + r} Q${xa} ${y} ${xa + r} ${y} H${xb - r} Q${xb} ${y} ${xb} ${y + r}`
    + ` V${y2 - r} Q${xb} ${y2} ${xb + r} ${y2} H${x2}`;
}

// In a circle an arrow runs from centre to centre, cut at the card borders, with a bend.
function chord(a, b) {
  const ca = { x: a.x + CARD.w / 2, y: a.y + CARD.h / 2 }, cb = { x: b.x + CARD.w / 2, y: b.y + CARD.h / 2 };
  const cut = (from, to) => {
    const dx = to.x - from.x, dy = to.y - from.y, s = Math.min((CARD.w / 2 + 14) / Math.abs(dx || 1e-9), (CARD.h / 2 + 14) / Math.abs(dy || 1e-9));
    return { x: from.x + dx * s, y: from.y + dy * s };
  };
  const p1 = cut(ca, cb), p2 = cut(cb, ca), nx = p1.y - p2.y, ny = p2.x - p1.x, n = Math.hypot(nx, ny) || 1;
  const round = v => Math.round(v * 10) / 10;
  return `M${round(p1.x)} ${round(p1.y)} Q${round((p1.x + p2.x) / 2 + (nx / n) * 46)} ${round((p1.y + p2.y) / 2 + (ny / n) * 46)} ${round(p2.x)} ${round(p2.y)}`;
}

// A dependency that no declaration matched is a premier task, which each other task depends on.
const implicit = (task, dep) => !task.declared.some(d => d.matches.includes(dep));

// The head of a column names its step: the premier tasks, a generation, or the terminal tasks.
function headOf(tasks) {
  const t = tasks[0];
  return t.premier ? { kind: 'premier' } : t.terminal ? { kind: 'terminal' } : { kind: 'generation', n: t.priority };
}

function resolvedCase(c) {
  const byName = Object.fromEntries(c.tasks.map(t => [t.name, t]));
  const edges = c.tasks.flatMap(t => [
    ...t.deps.map(dep => ({ from: dep, to: t.name, implicit: implicit(t, dep) })),
    ...t.dropped.map(d => ({ from: d.name, to: t.name, dropped: d.reason })),
  ]);
  const long = edges.filter(e => byName[e.to].step - byName[e.from].step > 1);
  const top = MARGIN + HEADS + long.length * LANE + 26;
  const dropping = new Set(edges.filter(e => e.dropped === 'depends_on').map(e => e.from));
  const pos = columns(c.tasks.map(t => ({ ...t, dropping: dropping.has(t.name) })), top);
  const pathOf = (e, k) => k < 0 ? curve(pos[e.from], pos[e.to]) : lane(pos[e.from], pos[e.to], top - 30 - k * LANE, k);
  const steps = Object.values(Object.groupBy(c.tasks, t => t.step));
  return {
    pos,
    edges: edges.map(e => ({ ...e, d: pathOf(e, long.indexOf(e)) })),
    heads: steps.map(tasks => ({ ...headOf(tasks), x: MARGIN + tasks[0].step * (CARD.w + GAP) + CARD.w / 2, y: MARGIN + 10 })),
  };
}

function brokenCase(c) {
  const pos = circle(c.tasks);
  // The message names the cycle as "a ==> b ==> c ==> a": a depends on b.
  const pairs = c.error.cycle.slice(1).map((b, i) => `${c.error.cycle[i]}<${b}`);
  const edges = c.tasks.flatMap(t => t.declared.flatMap(d => d.matches.map(m => ({ from: m, to: t.name, cycle: pairs.includes(`${t.name}<${m}`) }))));
  return { pos, edges: edges.map(e => ({ ...e, d: chord(pos[e.from], pos[e.to]) })), heads: [] };
}

function caseOf(c) {
  const layout = c.error ? brokenCase(c) : resolvedCase(c);
  const tasks = c.tasks.map(t => ({ ...t, decl: declaration(t) }));
  const bottom = Math.max(...tasks.map(t => layout.pos[t.name].y + slot(t)));
  const widest = t => Math.max(CARD.w, ...t.decl.map(line => line.reduce((n, p) => n + p.text.length, 0) * CHAR));
  const right = Math.max(...tasks.map(t => layout.pos[t.name].x + widest(t)));
  return { ...c, ...layout, tasks, card: CARD, w: right + MARGIN, h: bottom + MARGIN - 22 };
}

function pageOf(page, at, state, ctx) {
  if (page.sheet) return { sheet: page.sheet };
  if (page.view === 'run') {
    const run = state.runs[page.run];
    if (!run) return ctx.fail(at, `flow: no traced run is "${page.run}", the runs are ${Object.keys(state.runs).join(', ')}`);
    return { view: 'run', run: run.id, explore: page.explore };
  }
  const c = state.cases[page.case];
  if (!c) return ctx.fail(at, `flow: no traced case is "${page.case}", the cases are ${Object.keys(state.cases).join(', ')}`);
  const names = c.tasks.map(t => t.name), unknown = [...page.focus, ...(page.task ? [page.task] : [])].filter(f => !names.includes(f));
  if (unknown.length) return ctx.fail(at, `flow: the page names ${unknown.join(', ')}, and the tasks of ${page.case} are ${names.join(', ')}`);
  if (page.view === 'lookup' && !page.task) return ctx.fail(at, 'flow: a lookup page names the task whose declarations it looks up, in task');
  return { view: page.view, case: c.id, task: page.task ?? null, focus: page.focus };
}

export default {
  file: 'graph.json',
  trace: TRACE,
  read(file, ctx) {
    const graph = ctx.readJson(file, Graph);
    const cases = graph.cases.map(c => ctx.attempt(file, () => caseOf(c))).filter(Boolean);
    return {
      winslow: graph.winslow,
      icons: graph.icons,
      cases: Object.fromEntries(cases.map(c => [c.id, c])),
      runs: Object.fromEntries(graph.runs.map(r => [r.id, r])),
    };
  },
  page(fields, { at }, ctx) {
    return pageOf(check(Page, fields, at), at, ctx.state, ctx);
  },
  places: state => [...new Set(Object.values(state.cases).flatMap(c => c.tasks.map(t => t.name)))],
  bundle: state => ({ cases: state.cases, runs: state.runs, icons: state.icons }),
  credit: state => `The graphs are resolved, and the runs recorded, by winslow ${state.winslow}.`,
};
