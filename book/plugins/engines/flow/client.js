// The browser half of the flow engine. The lifecycle scene is a transit map of the life of one task: the route of a
// recorded run plays as a dot that travels the lines, and a status line shows each status that the runner wrote.
// The graph scene draws the dependencies of a workflow: the lookup of a declaration in the task registry, the
// resolved graph with a column for each step of a run, and recorded headless runs played on the cards.
(() => {
  const SVG = 'http://www.w3.org/2000/svg';
  const FLAGS = [['force_run', '--force-run'], ['force_success', '--force-success'], ['dry_run', '--dry-run']];
  // The colour of a status is the colour of its icon in the winslow UIs (see winslow.ui.icons).
  const ICON_TONES = { '🟢': 'green', '🔴': 'red', '🟡': 'yellow', '🟠': 'orange', '🔵': 'blue', '⚪': 'grey', '🟣': 'violet', '❗': 'red', '🚫': 'red' };
  // A text can point at a run option. The option lights the lines that only it takes.
  const OPTION_LINES = { 'force-run': ['start-deps'], 'force-success': ['start-forced', 'join-forced'], 'dry-run': ['gate-dry', 'dry-join'] };
  // The colours in the legend of a still page, each with a status that has it.
  const STATUS_LEGEND = [['COMPLETED', 'done'], ['FAILED', 'failed'], ['READY_TO_RUN', 'ready'], ['RUNNING', 'in progress']];
  // The time that each status stays on the status line.
  const HOLD = 500;

  // The maps. A station is a step of the runner, an end is the status that the task ends with. A task with a run goes
  // on the full map. A task with only a check goes on the check map, because the runner only checks it.
  const MAPS = {
    full: {
      places: {
        start: { x: 80, y: 340, label: 'start', kind: 'station' },
        check: { x: 220, y: 340, label: 'check()', kind: 'station' },
        deps: { x: 380, y: 340, label: 'dependencies', kind: 'station' },
        gate: { x: 510, y: 340, label: '', kind: 'junction' },
        run: { x: 640, y: 340, label: 'run()', kind: 'station' },
        dry: { x: 640, y: 470, label: 'dry_run()', kind: 'station' },
        join: { x: 770, y: 340, label: '', kind: 'junction' },
        recheck: { x: 880, y: 340, label: 'check()', kind: 'station', at: 'left' },
        forced: { x: 1010, y: 80, label: 'FORCE SUCCESS', kind: 'end', status: 'FORCE_SUCCESS' },
        previously: { x: 1010, y: 210, label: 'COMPLETED PREVIOUSLY', kind: 'end', status: 'COMPLETED_PREVIOUSLY' },
        completed: { x: 1010, y: 340, label: 'COMPLETED', kind: 'end', status: 'COMPLETED' },
        failed: { x: 1010, y: 470, label: 'FAILED', kind: 'end', status: 'FAILED' },
      },
      // The main lines are the routes of a run with no option. Each page shows them.
      main: ['start-check', 'check-deps', 'deps-gate', 'gate-run', 'run-join', 'join-recheck', 'recheck-completed', 'check-previously', 'recheck-failed'],
      // The ids of the lines are the ones that the node half writes.
      lines: {
        'start-check': 'M80 340 H220',
        'check-deps': 'M220 340 H380',
        'deps-gate': 'M380 340 H510',
        'gate-run': 'M510 340 H640',
        'run-join': 'M640 340 H770',
        'join-recheck': 'M770 340 H880',
        'recheck-completed': 'M880 340 H1010',
        'start-deps': 'M80 340 L160 420 H250 L330 340 H380',
        'start-forced': 'M80 340 V140 L140 80 H1010',
        'join-forced': 'M770 340 V160 L850 80 H1010',
        'gate-dry': 'M510 340 L640 470',
        'dry-join': 'M640 470 L770 340',
        'check-previously': 'M220 340 V270 L280 210 H1010',
        'recheck-previously': 'M880 340 L1010 210',
        'recheck-failed': 'M880 340 L1010 470',
      },
      // A sign names the line that it stands beside.
      signs: [
        { x: 205, y: 458, text: '--force-run', line: 'start-deps' },
        { x: 470, y: 62, text: '--force-success', line: 'start-forced' },
        { x: 560, y: 192, text: 'already done', line: 'check-previously' },
        { x: 300, y: 322, text: 'not done', line: 'check-deps' },
      ],
    },
    check: {
      places: {
        start: { x: 300, y: 300, label: 'start', kind: 'station' },
        check: { x: 620, y: 300, label: 'check()', kind: 'station', at: 'left' },
        forced: { x: 940, y: 110, label: 'FORCE SUCCESS', kind: 'end', status: 'FORCE_SUCCESS' },
        completed: { x: 940, y: 300, label: 'COMPLETED', kind: 'end', status: 'COMPLETED' },
        failed: { x: 940, y: 470, label: 'FAILED', kind: 'end', status: 'FAILED' },
      },
      main: ['start-check', 'check-completed', 'check-failed'],
      lines: {
        'start-check': 'M300 300 H620',
        'check-completed': 'M620 300 H940',
        'check-failed': 'M620 300 L790 470 H940',
        'start-forced': 'M300 300 V170 L360 110 H940',
      },
      signs: [
        { x: 620, y: 92, text: '--force-success', line: 'start-forced' },
        { x: 780, y: 282, text: 'already done', line: 'check-completed' },
        { x: 640, y: 430, text: 'not done', line: 'check-failed' },
      ],
    },
  };

  const svg = (tag, attrs = {}, kids = []) => {
    const n = document.createElementNS(SVG, tag);
    Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
    n.append(...kids);
    return n;
  };
  const html = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  const keyOf = (task, flags, world) => `${task}:${FLAGS.map(([f]) => f).filter(f => flags.includes(f)).join('+') || 'plain'}/${world}`;
  const wait = ms => new Promise(done => setTimeout(done, ms));
  const ease = t => t < .5 ? 2 * t * t : 1 - (-2 * t + 2) ** 2 / 2;

  // A label sits under its station, or above it or to the left of it where a line crosses that space.
  const LABEL_AT = {
    under: p => ({ x: p.x, y: p.y + 46, 'text-anchor': 'middle' }),
    above: p => ({ x: p.x, y: p.y - 30, 'text-anchor': 'middle' }),
    left: p => ({ x: p.x + 16, y: p.y + 46, 'text-anchor': 'end' }),
  };
  const drawStation = p => [svg('circle', { cx: p.x, cy: p.y, r: 14 }), svg('text', LABEL_AT[p.at ?? 'under'](p), [p.label])];
  // An end is a dot with its status in a label beside it.
  function drawEnd(p) {
    const w = p.label.length * 12 + 32, x = p.x + 26, y = p.y - 22;
    return [svg('circle', { cx: p.x, cy: p.y, r: 17 }), svg('g', { class: 'flow-pill' }, [
      svg('rect', { x, y, width: w, height: 44, rx: 8, class: 'flow-pill-face' }),
      svg('text', { x: x + w / 2, y: y + 29, 'text-anchor': 'middle' }, [p.label])])];
  }
  const DRAW = { station: drawStation, end: drawEnd, junction: () => [] };

  // A sheet: each group has a heading, its notes and one row for each term.
  function paintSheet(sheet, groups) {
    sheet.replaceChildren(...groups.map(group => {
      const items = html('dl');
      items.append(...group.items.flatMap(e => [html('dt', '', e.term), html('dd', '', e.text)]));
      const notes = html('div', 'flow-sheet-note');
      notes.append(...(group.notes ?? []).map(n => {
        const line = html('p');
        line.append(...(n.label ? [html('strong', '', n.label + ':'), ' '] : []), n.text);
        return line;
      }));
      const section = html('section');
      section.append(html('h3', '', group.title), ...(group.notes ? [notes] : []), items);
      return section;
    }));
  }

  // The lifecycle scene: the route of one task through the runner. A page plays its own run. The map shows the main
  // lines and the lines of that run, and hides the lines that no step of the run takes. A still page shows the whole
  // map with no run. The page with explore has switches, which play another task, other run options or another start
  // state.
  function lifecycle(host, T) {
    const { runs, icons } = host.B.flow;
    const toneOf = status => ICON_TONES[icons[status]] ?? 'grey';

    const root = html('div', 'flow');
    const tip = html('p', 'flow-tip', T('flow_tip', 'Click the switches to explore other execution flows'));
    const switches = FLAGS.map(([flag, name]) => {
      const b = html('button', 'flow-switch', name);
      b.type = 'button'; b.dataset.flag = flag;
      b.onclick = () => pick({ ...now, flags: now.flags.includes(flag) ? now.flags.filter(f => f !== flag) : [...now.flags, flag] });
      return b;
    });
    const task = html('button', 'flow-switch');
    task.type = 'button';
    task.onclick = () => pick({ ...now, task: now.task === 'CheckReport' ? 'WriteReport' : 'CheckReport' });
    const world = html('button', 'flow-switch');
    world.type = 'button';
    world.onclick = () => pick({ ...now, world: now.world === 'done' ? 'empty' : 'done' });
    const replay = html('button', 'flow-switch flow-replay', T('flow_replay', 'Replay'));
    replay.type = 'button';
    replay.onclick = () => play(runs[keyOf(now.task, now.flags, now.world)]);
    const bar = html('div', 'flow-switches');

    // Each map has its own layer. The layer of the map on show is visible.
    const layers = Object.fromEntries(Object.entries(MAPS).map(([id, m]) => {
      const ghosts = svg('g'), lit = svg('g'), signs = svg('g'), marks = svg('g');
      const lines = Object.fromEntries(Object.entries(m.lines).map(([line, d]) => {
        const ghost = svg('path', { d, class: 'flow-ghost' }), path = svg('path', { d, class: 'flow-line' });
        ghosts.append(ghost);
        lit.append(path);
        return [line, { ghost, path, len: 0 }];
      }));
      const signOf = Object.fromEntries(m.signs.map(s => {
        const text = svg('text', { x: s.x, y: s.y, 'text-anchor': 'middle', class: 'flow-sign' }, [s.text]);
        signs.append(text);
        return [s.line, text];
      }));
      const places = Object.fromEntries(Object.entries(m.places).map(([place, p]) => {
        const tone = p.status ? ` tone-${toneOf(p.status)}` : '';
        const g = svg('g', { class: `flow-${p.kind}${tone}`, 'data-place': place }, DRAW[p.kind](p));
        marks.append(g);
        return [place, g];
      }));
      return [id, { g: svg('g', { 'data-map': id }, [ghosts, signs, lit, marks]), lines, signOf, places, main: m.main, start: m.places.start }];
    }));
    const dot = svg('circle', { r: 11, class: 'flow-dot' });
    const map = svg('svg', { viewBox: '0 0 1340 560', class: 'flow-map', role: 'img', 'aria-label': T('flow_map', 'The route of a task through the runner') },
      [...Object.values(layers).map(l => l.g), dot]);

    // The terminal: the command line, the start state, the status line and, at the end, the state after the run.
    const cmd = html('div', 'flow-cmd'), before = html('div', 'flow-state'), after = html('div', 'flow-state');
    const status = html('div', 'flow-status'), chip = html('span', 'flow-chip');
    status.append(html('span', 'flow-status-label', T('flow_status', 'task status:')), chip);
    status.setAttribute('aria-live', 'polite');
    const legend = html('div', 'flow-legend');
    legend.append(...STATUS_LEGEND.map(([name, word]) => html('span', `flow-chip tone-${toneOf(name)}`, T(`flow_legend_${word.replace(' ', '_')}`, word))));
    const term = html('div', 'flow-term');
    term.append(cmd, before, status, after, legend);
    // A sheet lists groups of terms with their explanations, in place of the map.
    const sheet = html('div', 'flow-sheet');
    root.append(tip, bar, term, map, sheet);
    host.el.map.appendChild(root);
    Object.values(layers).flatMap(l => Object.values(l.lines)).forEach(l => {
      l.len = l.path.getTotalLength();
      l.path.style.strokeDasharray = `${l.len} ${l.len}`;
    });

    // now is the run on show, layer its map. turn counts the plays, so a play that a newer one replaced stops.
    let now = { task: 'WriteReport', flags: [], world: 'empty' }, layer = layers.full, turn = 0, mode = 'demo';

    function paintBar() {
      tip.hidden = mode !== 'explore';
      bar.replaceChildren(...(mode === 'explore' ? [...switches, task, world, replay] : mode === 'demo' ? [replay] : []));
      cmd.replaceChildren('$ winslow run', ...FLAGS.filter(([f]) => now.flags.includes(f)).map(([, name]) => ` ${name}`));
      switches.forEach(b => b.setAttribute('aria-pressed', String(now.flags.includes(b.dataset.flag))));
      task.setAttribute('aria-pressed', String(now.task === 'CheckReport'));
      task.textContent = now.task === 'CheckReport' ? T('flow_task_check', 'check only') : T('flow_task_write', 'check and run');
      world.setAttribute('aria-pressed', String(now.world === 'done'));
      world.textContent = now.world === 'done' ? T('flow_world_done', 'report.txt is there') : T('flow_world_empty', 'no report.txt yet');
      root.classList.toggle('is-still', mode === 'still');
      root.classList.toggle('is-sheet', mode === 'sheet');
    }

    // The map shows the main lines, the lines of the run and the places at their ends. A still page, or the page with
    // switches, shows each line of the map.
    function trim(run) {
      const all = mode !== 'demo';
      const shown = new Set([...layer.main, ...(run?.steps ?? []).map(s => s.line).filter(Boolean)]);
      const lineOn = id => all || shown.has(id);
      const ends = new Set(Object.keys(layer.lines).filter(lineOn).flatMap(id => id.split('-')));
      Object.entries(layer.lines).forEach(([id, l]) => { l.ghost.style.display = l.path.style.display = lineOn(id) ? '' : 'none'; });
      Object.entries(layer.signOf).forEach(([id, sign]) => { sign.style.display = lineOn(id) ? '' : 'none'; });
      Object.entries(layer.places).forEach(([id, g]) => { g.style.display = all || ends.has(id) ? '' : 'none'; });
    }

    function clear(run) {
      layer = layers[run.map];
      Object.values(layers).forEach(l => { l.g.style.display = l === layer ? '' : 'none'; });
      Object.values(layer.lines).forEach(l => { l.path.classList.remove('is-on'); l.path.style.strokeDashoffset = l.len; });
      Object.values(layer.places).forEach(g => { g.classList.remove('is-visited', 'is-here', 'is-reached'); g.style.removeProperty('--tone'); });
      trim(run);
      root.classList.remove('is-done');
      dot.classList.remove('is-on');
      dot.setAttribute('cx', layer.start.x); dot.setAttribute('cy', layer.start.y);
      before.textContent = run.world === 'done' ? T('flow_before_there', 'before: report.txt is there') : T('flow_before_missing', 'before: no report.txt');
      after.textContent = '';
      chip.className = 'flow-chip';
      chip.textContent = '';
    }

    // The dot travels one line, and the line fills in behind it in the colour of the status that the move writes.
    const travel = (line, tone, mine) => new Promise(done => {
      const { path, len } = line, ms = Math.max(280, len * 2.2), t0 = performance.now();
      path.classList.add('is-on');
      path.style.setProperty('--tone', `var(--${tone})`);
      dot.setAttribute('class', 'flow-dot is-on');
      const frame = at => {
        if (mine !== turn) return done();
        const t = Math.min(1, (at - t0) / ms), point = path.getPointAtLength(ease(t) * len);
        dot.setAttribute('cx', point.x); dot.setAttribute('cy', point.y);
        path.style.strokeDashoffset = len * (1 - ease(t));
        return t < 1 ? requestAnimationFrame(frame) : done();
      };
      requestAnimationFrame(frame);
    });

    // A status changes the status line in place, and the station where it leaves the task takes its colour.
    function land(step) {
      const line = step.line && layer.lines[step.line], g = layer.places[step.at], tone = toneOf(step.status);
      if (line) {
        line.path.classList.add('is-on');
        line.path.style.setProperty('--tone', `var(--${tone})`);
        line.path.style.strokeDashoffset = 0;
      }
      Object.values(layer.places).forEach(p => p.classList.remove('is-here'));
      g.classList.add('is-visited', 'is-here');
      if (!g.classList.contains('flow-end')) g.style.setProperty('--tone', `var(--${tone})`);
      chip.className = `flow-chip tone-${tone}`;
      chip.textContent = step.status.replaceAll('_', ' ');
      // The animation restarts for each status, so a change shows.
      chip.style.animation = 'none';
      void chip.offsetWidth;
      chip.style.removeProperty('animation');
    }

    function finish(run) {
      layer.places[run.end].classList.add('is-reached');
      root.classList.add('is-done');
      chip.classList.add('is-end');
      after.textContent = run.report ? T('flow_file_there', 'after: report.txt is there') : T('flow_file_missing', 'after: no report.txt');
    }

    async function play(run) {
      const mine = ++turn;
      clear(run);
      if (host.reduced) { run.steps.forEach(land); finish(run); return; }
      await wait(300);
      for (const step of run.steps) {
        if (mine !== turn) return;
        if (step.line) await travel(layer.lines[step.line], toneOf(step.status), mine);
        if (mine !== turn) return;
        land(step);
        await wait(HOLD);
      }
      if (mine === turn) finish(run);
    }

    // A still page shows the whole full map, with no dot and no status.
    function still() {
      ++turn;
      layer = layers.full;
      Object.values(layers).forEach(l => { l.g.style.display = l === layer ? '' : 'none'; });
      Object.values(layer.lines).forEach(l => { l.path.classList.remove('is-on'); l.path.style.strokeDashoffset = l.len; });
      Object.values(layer.places).forEach(g => { g.classList.remove('is-visited', 'is-here', 'is-reached'); g.style.removeProperty('--tone'); });
      trim(null);
      dot.classList.remove('is-on');
      root.classList.remove('is-done');
    }

    function pick(next) {
      now = next;
      paintBar();
      play(runs[keyOf(now.task, now.flags, now.world)]);
    }

    return {
      show(page) {
        const flow = page?.flow ?? {}, run = runs[flow.key] ?? runs[keyOf('WriteReport', [], 'empty')];
        mode = flow.sheet ? 'sheet' : flow.still ? 'still' : flow.explore ? 'explore' : 'demo';
        if (mode === 'sheet') {
          ++turn;
          paintSheet(sheet, flow.sheet);
          paintBar();
          return;
        }
        if (mode === 'still') { now = { task: 'WriteReport', flags: [], world: 'empty' }; paintBar(); still(); return; }
        pick({ task: run.task, flags: run.flags, world: run.world });
      },
      // A text points at a place, or at a run option, which lights its own lines.
      point(id, on) {
        (OPTION_LINES[id] ?? []).forEach(line => layer.lines[line]?.ghost.classList.toggle('is-pointed', on));
        layer.places[id]?.classList.toggle('is-pointed', on);
      },
    };
  }

  // The graph scene: the dependencies of a workflow. The node half lays out each graph. A lookup page shows how the
  // task registry matches the declarations of one task. A graph page draws the resolved graph, an order page adds the
  // steps of a run, and a run page plays the status writes of a recorded headless run on the cards.
  const TASK_LINE = /^\t(\d+)\. (\S+)$/;
  const TABLES = [['name', 'task names'], ['class name', 'class names'], ['group', 'groups']];
  const RUN_OPTIONS = ['legacy', 'fails', 'filter'];
  // A run plays a status write in BEAT, and holds a status that ends a step of the task for SETTLE.
  const BEAT = 150, SETTLE = 450;
  const SETTLED = new Set(['COMPLETED', 'COMPLETED_PREVIOUSLY', 'FORCE_SUCCESS', 'FAILED', 'BLOCKED', 'ERROR', 'SKIPPED']);
  const ACTIVE = new Set(['CHECKING_COMPLETION', 'CHECKING_DEPENDENCIES', 'CHECKING_RUNNABILITY', 'RUNNING', 'RUN_FINISHED']);
  // The lookup picture: its width, the code box, the three tables and the row heights.
  // A class bypasses the tables: its link runs down a lane on their left.
  const L = { w: 860, x: 40, code: 24, codeH: 84, top: 150, tables: 100, col: 228, gap: 14, row: 26, member: 21, card: 44 };

  // A long reason wraps at the width of a card.
  const wrap = (text, width) => text.split(' ').reduce((lines, word) => {
    const last = lines.at(-1);
    return last && (last + ' ' + word).length <= width ? [...lines.slice(0, -1), last + ' ' + word] : [...lines, word];
  }, []);

  function graph(host, T) {
    const { cases, runs, icons } = host.B.flow;
    const toneOf = status => ICON_TONES[icons[status]] ?? 'grey';
    const root = html('div', 'flow flow-graph');
    const tip = html('p', 'flow-tip', T('graph_tip', 'Click the switches to explore other runs'));
    const bar = html('div', 'flow-switches');
    const cmd = html('div', 'flow-cmd'), out = html('pre', 'graph-out');
    const term = html('div', 'flow-term');
    term.append(cmd, out);
    const map = svg('svg', { class: 'flow-map', role: 'img', 'aria-label': T('graph_map', 'The dependencies of a workflow') });
    // On a phone the graph keeps a readable size, and its box scrolls sideways.
    const scroll = html('div', 'graph-scroll');
    scroll.append(map);
    const sheet = html('div', 'flow-sheet');
    root.append(tip, bar, term, scroll, sheet);
    host.el.map.appendChild(root);

    // now is the page on show. turn counts the renders, so a newer one stops an older one. marks holds the elements
    // that a text can point at, by task name.
    let now = null, turn = 0, marks = {};
    const later = (mine, ms, fn) => setTimeout(() => mine === turn && fn(), host.reduced ? 0 : ms);
    const headText = h => h.kind === 'generation' ? `${T('graph_generation', 'generation')} ${h.n}` : T(`graph_${h.kind}`, h.kind);
    const failing = Object.values(runs).find(r => r.fails)?.fails;
    const runId = chosen => RUN_OPTIONS.filter(o => chosen.includes(o)).join('+') || 'plain';

    function setMode(mode) {
      ['sheet', 'lookup', 'graph', 'run'].forEach(m => root.classList.toggle(`is-${m}`, m === mode));
    }

    function paintBar(page) {
      const replay = html('button', 'flow-switch flow-replay', T('flow_replay', 'Replay'));
      replay.type = 'button';
      replay.onclick = () => render(now);
      tip.hidden = !page.explore;
      if (!page.explore) return bar.replaceChildren(...(page.sheet ? [] : [replay]));
      const chosen = page.run === 'plain' ? [] : page.run.split('+');
      const labels = { legacy: '--legacy', filter: '--filter transform', fails: T('graph_fails', '{task} raises an error').replace('{task}', failing) };
      bar.replaceChildren(...RUN_OPTIONS.map(option => {
        const b = html('button', 'flow-switch', labels[option]);
        b.type = 'button';
        b.setAttribute('aria-pressed', String(chosen.includes(option)));
        b.onclick = () => render({ ...now, run: runId(chosen.includes(option) ? chosen.filter(o => o !== option) : [...chosen, option]) });
        return b;
      }), replay);
    }

    // The terminal of a graph prints the real output of winslow show, a line at a time. The lines of a task in focus
    // light up.
    function showOutput(c, page, mine) {
      cmd.replaceChildren(`$ winslow show --initialize --workflow ${c.workflow} --with-deps`, ...c.options.map(o => html('span', '', ` ${o}`)));
      out.replaceChildren();
      const owners = c.cli.reduce((acc, line) => [...acc, TASK_LINE.exec(line)?.[2] ?? acc.at(-1) ?? null], []);
      c.cli.forEach((line, i) => later(mine, 120 + i * 28, () => {
        const lit = page.focus?.includes(owners[i]), error = line.startsWith('Error:');
        const row = html('span', `${lit ? 'is-lit' : ''}${error ? ' is-error' : ''}`, `${line.replaceAll('\t', '  ')}\n`);
        out.append(row);
        if (lit) out.scrollTop = Math.max(0, row.offsetTop - out.offsetTop - 30);
      }));
    }

    const markers = () => svg('defs', {}, ['mute', 'ink', 'red'].map(tone => svg('marker', { id: `g-arrow-${tone}`, viewBox: '0 0 10 10', refX: 7,
      refY: 5, markerWidth: 3.6, markerHeight: 3.6, orient: 'auto-start-reverse' }, [svg('path', { d: 'M0,0 L10,5 L0,10 z', class: `g-arrow is-${tone}` })])));

    // A stamp hangs under the bottom right corner of a card.
    const stamp = (text, tone, card) => svg('g', { class: `g-stamp tone-${tone}`, transform: `translate(${card.w - 50} ${card.h + 12})` }, [
      svg('rect', { x: -(text.length * 4.3 + 10), y: -13, width: text.length * 8.6 + 20, height: 26, rx: 6 }),
      svg('text', { y: 5, 'text-anchor': 'middle' }, [text])]);

    // A card: the task name, its groups as tabs on the top border, and its declaration under it. On a run page the
    // status of the task takes the place of the declaration.
    function card(t, c, page, role, dropped) {
      const p = c.pos[t.name], { w, h } = c.card, running = page.view === 'run';
      const g = svg('g', { class: `g-card ${role}${!running && t.eligible === false ? ' is-skipped' : ''}`, transform: `translate(${p.x} ${p.y})` });
      g.append(svg('rect', { width: w, height: h, rx: 10, class: 'g-face' }), svg('text', { x: 16, y: 33, class: 'g-name' }, [t.name]));
      t.groups.reduceRight((right, group) => {
        const cw = group.length * 7.4 + 18, x = right - cw;
        g.append(svg('rect', { x, y: -12, width: cw, height: 22, rx: 11, class: 'g-chip' }),
          svg('text', { x: x + cw / 2, y: 3.5, 'text-anchor': 'middle', class: 'g-chip-text' }, [group]));
        return x - 6;
      }, w - 14);
      if (running) {
        g.append(svg('text', { x: 4, y: h + 26, class: 'g-status' }), svg('text', { x: 4, y: h + 46, class: 'g-reason' }));
        return g;
      }
      const top = p.above ? -12 - (t.decl.length - 1) * 18 : h + 28;
      t.decl.forEach((line, i) => g.append(svg('text', { x: 4, y: top + i * 18, class: 'g-decl' },
        line.map(part => svg('tspan', { class: part.missing ? 'is-missing' : '' }, [part.text])))));
      if (t.eligible === false) g.append(stamp('SKIPPED', toneOf('SKIPPED'), c.card));
      else if (dropped) g.append(stamp('depends_on: False', 'mute', c.card));
      if (page.view === 'order' && t.index) g.append(svg('g', { class: 'g-badge', transform: 'translate(-2 -2)' },
        [svg('circle', { r: 15 }), svg('text', { y: 5.5, 'text-anchor': 'middle' }, [String(t.index)])]));
      return g;
    }

    // The graph: the heads of the steps, the arrows and the cards. With a focus, its arrows stay lit, and so do its
    // dependencies and the candidates that it dropped.
    function drawGraph(c, page, mine) {
      const focus = page.focus ?? [];
      const lit = e => !focus.length || focus.includes(e.to);
      const from = test => new Set(c.edges.filter(e => focus.includes(e.to) && test(e)).map(e => e.from));
      const deps = from(e => !e.dropped), cands = from(e => e.dropped);
      const roleOf = name => focus.includes(name) ? 'is-focus' : deps.has(name) ? 'is-dep' : cands.has(name) ? 'is-cand' : focus.length ? 'is-back' : '';
      const dropping = name => cands.has(name) && c.edges.some(e => e.from === name && e.dropped === 'depends_on' && focus.includes(e.to));
      const extra = page.view === 'run' ? 50 : 0;
      map.setAttribute('viewBox', `0 0 ${c.w} ${c.h + extra}`);

      const heads = svg('g'), arrows = svg('g'), nodes = svg('g');
      const ordered = page.view === 'order' || page.view === 'run';
      if (ordered) c.heads.forEach((head, i) => heads.append(svg('text', { x: head.x, y: head.y, 'text-anchor': 'middle', class: 'g-head',
        'data-step': i }, [headText(head)])));
      // A run page leaves out the matches that the graph dropped.
      const shown = page.view === 'run' ? c.edges.filter(e => !e.dropped) : c.edges;
      const edges = shown.map(e => {
        const tone = e.cycle ? 'red' : focus.length && lit(e) ? 'ink' : 'mute';
        const kind = e.cycle ? ' is-cycle' : e.dropped ? ' is-dropped' : e.implicit ? ' is-implicit' : '';
        const path = svg('path', { d: e.d, class: `g-edge${kind}${focus.length && lit(e) ? ' is-lit' : ''}${lit(e) ? '' : ' is-back'}` });
        arrows.append(path);
        return { ...e, path, tone };
      });
      const cards = Object.fromEntries(c.tasks.map(t => [t.name, card(t, c, page, roleOf(t.name), dropping(t.name))]));
      nodes.append(...Object.values(cards));
      map.replaceChildren(markers(), heads, arrows, nodes);
      marks = Object.fromEntries(Object.entries(cards).map(([name, g]) => [name, [g]]));

      // The arrows draw in the order of the pipeline: those of the focus one by one, the others at once.
      edges.forEach(e => e.path.style.setProperty('--len', e.path.getTotalLength()));
      const draw = e => { e.path.classList.add('is-drawn'); e.path.setAttribute('marker-end', `url(#g-arrow-${e.tone})`); };
      const order = name => c.tasks.findIndex(t => t.name === name);
      const queue = edges.filter(lit).toSorted((a, b) => order(a.to) - order(b.to) || !!a.dropped - !!b.dropped);
      if (page.view === 'run') edges.forEach(draw);
      else {
        edges.filter(e => !lit(e)).forEach(draw);
        const step = focus.length ? 420 : 120;
        queue.forEach((e, i) => later(mine, 400 + i * step, () => draw(e)));
      }
      heads.querySelectorAll('.g-head').forEach(head => later(mine, page.view === 'run' ? 0 : 300 + head.dataset.step * 260, () => head.classList.add('is-on')));
      nodes.querySelectorAll('.g-badge').forEach((badge, i) => later(mine, 500 + i * 90, () => badge.classList.add('is-on')));
      if (c.error) later(mine, 400 + queue.length * 120 + 200, () => root.classList.add('is-broken'));
      return { cards, heads };
    }

    // A run: the cards start with the statuses of the eligibility pass, then each status write of the runner plays in
    // place on its card. The log lines of the runner print in the terminal where the runner wrote them.
    async function play(run, page, mine) {
      const c = cases[run.case], { cards, heads } = drawGraph(c, page, mine);
      cmd.replaceChildren('$ winslow run --mode headless --workflow delivery', ...run.argv.map(a => html('span', '', ` ${a}`)));
      out.replaceChildren();
      const log = at => run.log.filter(l => l.at === at).forEach(l => {
        out.append(html('span', l.text.includes(' errored: ') ? 'is-error' : '', `${l.text}\n`));
        out.scrollTop = out.scrollHeight;
      });
      const inBatch = new Set(run.batch);
      const stepOf = Object.fromEntries(c.tasks.map(t => [t.name, t.step]));
      let step = -1;
      function set(write) {
        const g = cards[write.task], tone = toneOf(write.status);
        g.classList.remove('is-out');
        g.classList.add('has-status');
        g.classList.toggle('is-active', ACTIVE.has(write.status));
        g.classList.toggle('is-settled', SETTLED.has(write.status));
        g.style.setProperty('--tone', `var(--${tone})`);
        const label = g.querySelector('.g-status');
        label.textContent = `● ${write.status.replaceAll('_', ' ')}`;
        label.style.animation = 'none';
        void label.getBBox();
        label.style.removeProperty('animation');
        if (write.message) {
          const reason = g.querySelector('.g-reason');
          reason.replaceChildren(...wrap(write.message, 23).map((line, i) => svg('tspan', { x: 4, dy: i ? 18 : 0 }, [line])));
        }
        if (inBatch.has(write.task) && stepOf[write.task] > step) {
          step = stepOf[write.task];
          heads.querySelectorAll('.g-head').forEach(h => h.classList.toggle('is-now', Number(h.dataset.step) === step));
        }
      }
      run.writes.slice(0, run.start).forEach(set);
      Object.keys(cards).filter(name => !inBatch.has(name)).forEach(name => cards[name].classList.add('is-out'));
      heads.querySelectorAll('.g-head').forEach(h => h.classList.remove('is-now'));
      step = -1;
      log(run.start);
      if (host.reduced) {
        run.writes.slice(run.start).forEach((w, i) => { set(w); log(run.start + i + 1); });
        return;
      }
      await wait(600);
      for (let i = run.start; i < run.writes.length; i++) {
        if (mine !== turn) return;
        set(run.writes[i]);
        log(i + 1);
        await wait(SETTLED.has(run.writes[i].status) ? SETTLE : BEAT);
      }
      if (mine === turn) heads.querySelectorAll('.g-head').forEach(h => h.classList.remove('is-now'));
    }

    // The lookup of one task: its code, the three tables of the task registry and the tasks that the declarations
    // match. Each entry of the declaration plays in turn: a class leads to its task at once, a string is looked up in
    // each table, and each table that holds it lights the key.
    function drawLookup(c, page, mine) {
      const t = c.tasks.find(x => x.name === page.task);
      const tables = TABLES.map(([form, title], i) => {
        const x = L.tables + i * (L.col + L.gap);
        const rows = c.tables[form].flatMap(([key, names]) => form === 'group'
          ? [{ key, names, h: L.row }, ...names.map(n => ({ member: n, h: L.member }))]
          : [{ key, names, h: L.row }]);
        return { form, title, x, rows, h: 38 + rows.reduce((n, r) => n + r.h, 0) + 10 };
      });
      const bottom = L.top + Math.max(...tables.map(tb => tb.h));
      const matches = [...new Set(t.declared.flatMap(d => d.matches))];
      const cw = name => Math.max(150, name.length * 9.6 + 34);
      const total = matches.reduce((n, m) => n + cw(m), 0) + Math.max(0, matches.length - 1) * 22;
      const resultsY = bottom + 74;
      const height = resultsY + (matches.length ? L.card : 60) + 50;
      map.setAttribute('viewBox', `0 0 ${L.w} ${height}`);

      // The code box, with each entry of the declaration as its own piece of text.
      const code = svg('g', { class: 'l-code' }, [svg('rect', { x: L.x, y: L.code, width: L.w - 2 * L.x, height: L.codeH, rx: 8 })]);
      const line1 = svg('text', { x: L.x + 20, y: L.code + 33 }, [`class ${t.class}(${t.base}):`]);
      code.append(line1);
      map.replaceChildren(markers(), code);
      let cursor = L.x + 20;
      const piece = (text, cls = '') => {
        const n = svg('text', { x: cursor, y: L.code + 64, class: cls }, [text]);
        code.append(n);
        cursor += n.getComputedTextLength();
        return n;
      };
      piece('    dependencies = ');
      const tuple = t.declared.length > 1;
      if (tuple) piece('(');
      const entries = t.declared.map((d, i) => {
        const n = piece(d.forms[0] === 'class' ? d.text : `"${d.text}"`, 'l-entry');
        if (tuple && i < t.declared.length - 1) piece(', ');
        return { ...d, n, at: { x: Number(n.getAttribute('x')) + n.getComputedTextLength() / 2, y: L.code + L.codeH } };
      });
      if (tuple) piece(')');

      // The tables, with a row for each key. A group row lists its tasks under it.
      const rowsOf = {};
      const tableEls = tables.map(tb => {
        const g = svg('g', { class: 'l-table', 'data-form': tb.form }, [
          svg('rect', { x: tb.x, y: L.top, width: L.col, height: tb.h, rx: 8, class: 'l-box' }),
          svg('text', { x: tb.x + 14, y: L.top + 24, class: 'l-title' }, [T(`graph_table_${tb.form.replace(' ', '_')}`, tb.title)]),
          svg('text', { x: tb.x + L.col - 14, y: L.top + 24, 'text-anchor': 'end', class: 'l-miss' }, [T('graph_no_match', 'no match')])]);
        let y = L.top + 38;
        tb.rows.forEach(r => {
          if (r.member) g.append(svg('text', { x: tb.x + 34, y: y + 15, class: 'l-member' }, [`→ ${r.member}`]));
          else {
            const row = svg('g', { class: 'l-row' }, [svg('rect', { x: tb.x + 6, y, width: L.col - 12, height: r.h, rx: 5 }),
              svg('text', { x: tb.x + 14, y: y + 18 }, [r.key])]);
            g.append(row);
            (rowsOf[tb.form] ??= {})[r.key] = { row, names: r.names };
            r.names.forEach(n => ((marks[n] ??= []).push(row)));
          }
          y += r.h;
        });
        map.append(g);
        return { ...tb, g };
      });

      // The tasks that the declarations match, in a row under the tables.
      const label = svg('text', { x: L.w / 2, y: resultsY + (matches.length ? L.card : 0) + 30, 'text-anchor': 'middle', class: 'l-label' },
        [T('graph_matches', 'dependencies of {task}').replace('{task}', t.name)]);
      map.append(label);
      let x = (L.w - total) / 2;
      const results = Object.fromEntries(matches.map(m => {
        const w = cw(m), g = svg('g', { class: 'l-result', transform: `translate(${x} ${resultsY})` }, [
          svg('rect', { width: w, height: L.card, rx: 10 }), svg('text', { x: w / 2, y: 28, 'text-anchor': 'middle' }, [m])]);
        const at = { x: x + w / 2, y: resultsY };
        x += w + 22;
        map.append(g);
        (marks[m] ??= []).push(g);
        return [m, { g, at }];
      }));
      // The links draw over the tables: a link from a class crosses them.
      const links = svg('g');
      map.append(links);
      if (!matches.length) map.append(svg('text', { x: L.w / 2, y: resultsY + 4, 'text-anchor': 'middle', class: 'l-none' },
        [T('graph_no_dependency', 'no task matches')]));

      // A link from a table curves down to its task. A link from a class takes the lane around the tables.
      const link = (from, to, lane) => {
        const k = (to.y - from.y) / 2;
        const d = lane == null ? `M${from.x} ${from.y} C${from.x} ${from.y + k} ${to.x} ${to.y - k} ${to.x} ${to.y - 8}`
          : `M${from.x} ${from.y} V${L.top - 22 - lane * 9} H${L.x + 16 + lane * 13} V${bottom + 24 + lane * 9} H${to.x} V${to.y - 8}`;
        const halo = svg('path', { d, class: 'l-halo' }), path = svg('path', { d, class: 'l-link' });
        links.append(halo, path);
        path.style.setProperty('--len', path.getTotalLength());
        halo.style.setProperty('--len', path.getTotalLength());
        later(mine, 30, () => { path.classList.add('is-drawn'); halo.classList.add('is-drawn'); path.setAttribute('marker-end', 'url(#g-arrow-ink)'); });
      };

      const STEP = 2300;
      entries.forEach((e, k) => {
        const t0 = 500 + k * STEP;
        later(mine, t0, () => {
          entries.forEach(o => o.n.classList.toggle('is-on', o === e));
          tableEls.forEach(tb => { tb.g.classList.remove('is-scan', 'is-idle', 'is-hit', 'is-missed'); tb.g.querySelectorAll('.is-match').forEach(r => r.classList.remove('is-match')); });
          if (e.forms[0] === 'class') tableEls.forEach(tb => tb.g.classList.add('is-idle'));
        });
        if (e.forms[0] === 'class') {
          const lane = entries.filter(o => o.forms[0] === 'class').indexOf(e);
          later(mine, t0 + 400, () => e.matches.forEach(m => link(e.at, results[m].at, lane)));
          later(mine, t0 + 900, () => e.matches.forEach(m => results[m].g.classList.add('is-on')));
          return;
        }
        tableEls.forEach((tb, j) => later(mine, t0 + 350 + j * 380, () => {
          const hit = rowsOf[tb.form]?.[e.text];
          tb.g.classList.add('is-scan', hit ? 'is-hit' : 'is-missed');
          if (hit) hit.row.classList.add('is-match');
        }));
        later(mine, t0 + 350 + TABLES.length * 380, () => tableEls.forEach(tb => {
          const hit = rowsOf[tb.form]?.[e.text];
          if (hit) hit.names.forEach(n => link({ x: tb.x + L.col / 2, y: L.top + tb.h }, results[n].at));
        }));
        later(mine, t0 + 750 + TABLES.length * 380, () => e.matches.forEach(m => results[m].g.classList.add('is-on')));
      });
      later(mine, 500 + entries.length * STEP, () => entries.forEach(o => o.n.classList.remove('is-on')));
    }

    function render(page) {
      const mine = ++turn;
      now = page;
      marks = {};
      root.classList.remove('is-broken');
      host.lead?.(T('graph_hint', 'The pictures show winslow resolving and running dependencies.'));
      paintBar(page);
      if (page.sheet) {
        setMode('sheet');
        paintSheet(sheet, page.sheet);
        return;
      }
      if (page.view === 'run') {
        setMode('run');
        term.hidden = false;
        play(runs[page.run], page, mine);
        return;
      }
      const c = cases[page.case];
      if (page.view === 'lookup') {
        setMode('lookup');
        term.hidden = !c.error;
        if (c.error) showOutput(c, page, mine);
        drawLookup(c, page, mine);
        return;
      }
      setMode('graph');
      term.hidden = false;
      showOutput(c, page, mine);
      drawGraph(c, page, mine);
    }

    return {
      show(page) {
        const flow = page?.flow ?? {};
        term.hidden = false;
        render(flow.sheet || flow.view ? flow : { view: 'graph', case: Object.keys(cases)[0], focus: [] });
      },
      point(id, on) { (marks[id] ?? []).forEach(el => el.classList.toggle('is-pointed', on)); },
    };
  }

  const SCENES = { lifecycle, graph };
  window.KITAP_ENGINE = host => {
    const T = (key, fallback) => host.T()[key] ?? fallback;
    host.el.legendButton.hidden = true; host.el.legend.hidden = true; host.el.view.hidden = true;
    return SCENES[host.B.flow.scene](host, T);
  };
})();
