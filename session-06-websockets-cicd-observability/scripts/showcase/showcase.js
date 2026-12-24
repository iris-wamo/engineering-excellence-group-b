const session = document.querySelector('#session');
const title = document.querySelector('#title');
const description = document.querySelector('#description');
const run = document.querySelector('#run');
const status = document.querySelector('#status');
const results = document.querySelector('#results');
const nav = document.querySelectorAll('nav a');
const number = new Intl.NumberFormat('en-US');
const millis = value => `${value.toFixed(3)}\u00a0ms`;
const tenths = value => `${value.toFixed(1)}\u00a0ms`;
const percent = share => `${number.format(share * 100)}%`;
const ratio = new Intl.NumberFormat('en-US', {maximumFractionDigits: 1});

const demos = {
  database: {
    session: 'Session 03',
    title: 'Database indexing',
    description: 'Compare the same query across 50,000 tasks, before and after indexing, to see how PostgreSQL reduces query execution time.',
    action: 'Run comparison',
    progress: 'Running PostgreSQL queries on the temporary fixture…',
  },
  queries: {
    session: 'Session 03',
    title: 'N+1 queries',
    description: 'Load the same 100 tasks with lazy loading and with selectinload() to see how many SQL statements each approach sends.',
    action: 'Count queries',
    output: 'SQLAlchemy and PostgreSQL output',
    result: 'Query counts',
    progress: 'Creating a temporary fixture and counting SQL statements…',
    render: showQueries,
  },
  jobs: {
    session: 'Session 05',
    title: 'Cache and background jobs',
    description: 'Watch Redis caching in action, then follow a task assignment through cache invalidation and Celery background processing.',
    action: 'Run assignment',
    output: 'Redis, API and worker output',
    result: 'Cache and job result',
    progress: 'Checking Redis, assigning a task, and waiting for the worker…',
    render: showJobs,
    // shortcut: labels come from the backend's step wording; add a source field to the events if that wording changes.
    source: message => /cache|redis/i.test(message) ? 'Redis'
      : /celery|notification|worker/i.test(message) ? 'Worker' : 'API',
  },
  websockets: {
    session: 'Session 06',
    title: 'Real-time connections',
    description: 'Open a live WebSocket, then watch the server refuse bad tokens, untrusted origins, forbidden projects and message floods.',
    action: 'Open connection',
    output: 'WebSocket session',
    result: 'Connection and guards',
    progress: 'Opening the task-activity WebSocket…',
    render: showWebsockets,
  },
  traces: {
    session: 'Session 06',
    title: 'Logs and traces',
    description: 'Follow a single API request through Loki logs and Tempo traces to understand where time is spent.',
    action: 'Find trace',
    output: 'Loki and Tempo output',
    result: 'Request → log → trace',
    progress: 'Waiting for Loki and Tempo to receive the request…',
    render: showTrace,
    source: message => /loki|\blog\b/i.test(message) ? 'Loki'
      : /tempo|trace/i.test(message) ? 'Tempo' : 'API',
  },
  load: {
    session: 'Session 06',
    title: 'Load and latency',
    description: 'Send 10 seconds of real traffic to the API and check throughput, p95 latency and errors against their targets.',
    action: 'Run load',
    output: 'Load generator output',
    result: 'Throughput and latency',
    progress: 'Starting the load…',
    render: showLoad,
  },
  releases: {
    session: 'Session 06',
    title: 'Release verification',
    description: 'Verify the running application version and check that valid and invalid API requests behave as expected.',
    action: 'Check local build',
    output: 'Local build checks',
    result: 'Build identity and checks',
    progress: 'Checking the version endpoint and project responses…',
    render: showRelease,
  },
};

const completed = new Map();
const errors = new Map();
const liveOutput = new Map();
let pending;
let assignmentRequestId;
let databaseProgress;
let started;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function metrics(...items) {
  const list = element('dl', null, 'metrics');
  for (const [label, value, note, variant] of items) {
    const entry = element('div', null, 'metric');
    const detail = element('dd');
    const className = ['value', variant, value == null && 'empty'].filter(Boolean).join(' ');
    detail.append(element('span', value ?? '—', className));
    if (note) detail.append(element('span', note, 'metric-note'));
    entry.append(element('dt', label), detail);
    list.append(entry);
  }
  return list;
}

function facts(rows, className = 'facts') {
  const list = element('dl', null, className);
  for (const [label, value] of rows) {
    const row = element('div');
    row.append(element('dt', label), element('dd', value));
    list.append(row);
  }
  return list;
}

function link(label, url) {
  const anchor = element('a', label, 'external');
  anchor.href = url;
  anchor.target = '_blank';
  anchor.rel = 'noopener noreferrer';
  return anchor;
}

function checklist(rows) {
  const list = element('ol', null, 'checklist');
  for (const [label, observed, ok] of rows) {
    const row = element('li', null, ok ? 'pass' : ok === false ? 'fail' : null);
    row.append(
      element('span', label),
      element('code', observed),
      element('strong', ok ? 'Pass' : ok === false ? 'Fail' : 'Unknown'),
    );
    list.append(row);
  }
  return list;
}

function verdict(passed, success, failure) {
  return element('p', passed ? success : failure, passed ? 'verdict' : 'verdict fail');
}

function evidence(label, text) {
  const details = element('details');
  const code = element('pre', text);
  code.tabIndex = 0;
  details.append(element('summary', label), code);
  return details;
}

function showDatabase(progress, data) {
  const timings = element('div', null, 'query-comparison');
  const plans = element('div', null, 'query-comparison');
  const maxTime = data && Math.max(data.before.ms, data.after.ms);
  for (const [key, label] of [['before', 'Before index'], ['after', 'After index']]) {
    const {measurement, messages} = progress[key];
    const timing = element('section', null, `query-panel query-${key}`);
    timing.append(
      element('h2', label, 'label'),
      element('p', measurement ? millis(measurement.ms) : '—', measurement ? 'query-time' : 'query-time empty'),
      element('p', measurement?.scan ?? 'Waiting for query', 'query-scan'),
    );
    if (maxTime > 0 && measurement) {
      const bar = element('div', null, 'query-bar');
      const fill = element('span');
      fill.style.width = `${100 * measurement.ms / maxTime}%`;
      bar.setAttribute('aria-hidden', 'true');
      bar.append(fill);
      timing.append(bar);
    }
    timings.append(timing);

    const output = element('section', null, `query-panel query-output query-${key}`);
    output.append(element('h3', `${label} · PostgreSQL output`, 'label'));
    if (messages.length) {
      const steps = element('ol', null, 'query-steps');
      for (const message of messages) steps.append(element('li', message));
      output.append(steps);
    }
    if (measurement) {
      const node = measurement.plan.Plan.Plans[0];
      const rows = [];
      for (const field of ['Filter', 'Index Cond']) {
        if (node[field] != null) rows.push([field, node[field]]);
      }
      for (const field of [
        'Actual Rows', 'Rows Removed by Filter', 'Heap Fetches',
        'Local Hit Blocks', 'Local Read Blocks',
      ]) {
        if (node[field] != null) rows.push([field, number.format(node[field])]);
      }
      rows.push(['Samples', measurement.samples_ms.map(millis).join(' · ')]);
      output.append(element('p', node['Node Type'], 'plan-node'), facts(rows, 'facts plan'));
      if (pending !== 'database') {
        output.append(evidence('View full query plan', JSON.stringify(measurement.plan, null, 2)));
      }
    } else if (!messages.length) {
      output.append(element('p', 'Waiting for the before-index query.', 'waiting'));
    }
    plans.append(output);
  }

  const row = element('p', null, data ? 'outcome' : 'outcome waiting');
  if (data) {
    const {before, after} = data;
    const ratio = Math.max(before.ms, after.ms) / Math.min(before.ms, after.ms);
    let change = 'No measured change';
    if (Number.isFinite(ratio) && ratio.toFixed(2) !== '1.00') {
      change = `${ratio.toFixed(2)}× ${after.ms < before.ms ? 'faster' : 'slower'}`;
    }
    row.append(
      element('strong', change),
      element('span', `${number.format(after.rows)} matching rows in both runs · Median of 5 runs`),
    );
  } else {
    row.append(element('strong', 'Waiting for both runs'));
  }
  results.append(timings, row, plans);
  if (data) results.append(evidence('View SQL', data.sql));
}

async function readDemoStream(response, key) {
  if (!response.body) throw new Error('The local demo did not return a stream.');
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  let result;
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split('\n');
      buffer = lines.pop();
      for (const line of lines) {
        const event = JSON.parse(line);
        if (event.error) throw new Error(event.error);
        if (event.result) {
          result = event.result;
          continue;
        }
        if (key === 'database') {
          const phase = databaseProgress[event.phase];
          if (event.message) {
            phase.messages.push(event.message);
            databaseProgress.message = event.message;
          }
          if (event.measurement) phase.measurement = event.measurement;
        } else if (event.message) {
          liveOutput.get(key).push({...event, elapsed: performance.now() - started});
        }
        if (currentDemo() === key) update();
      }
    }
    if (result) return result;
    throw new Error('The live demo ended before returning a result.');
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function showLiveOutput(key, events) {
  const demo = demos[key];
  const output = element('section', null, 'flow');
  output.append(element('h2', demo.output, 'label'));
  const steps = element('ol', null, demo.source ? 'flow-steps with-source' : 'flow-steps');
  events.forEach(({message, detail, elapsed}, index) => {
    const row = element('li', null, pending === key && index === events.length - 1 ? 'current' : null);
    row.append(element('span', `+${(elapsed / 1000).toFixed(2)} s`, 'flow-time'));
    if (demo.source) row.append(element('span', demo.source(message), 'flow-source'));
    const text = element('div', null, 'flow-text');
    text.append(element('p', message));
    if (detail) text.append(element('code', detail));
    row.append(text);
    steps.append(row);
  });
  output.append(steps);
  return output;
}

function showJobs(data) {
  const nodes = [metrics(
    ['Cache miss', data && millis(data.miss_ms), 'Summary stored in Redis'],
    ['Cache hit', data && millis(data.hit_ms), 'Summary read from Redis'],
  )];
  if (!data) return nodes;
  nodes.push(
    facts([
      ['Task', `#${data.task_id}`],
      ['Assignment', millis(data.assign_ms)],
      ['Cache version', `${data.cache_version_before} → ${data.cache_version_after}`],
      ['Assigned tasks', `${data.assigned_before} → ${data.assigned_after}`],
      ['Notification', data.notification_status],
    ]),
    link('Open Flower', data.flower_url),
    evidence('View assignment and cache details', JSON.stringify(data, null, 2)),
  );
  return nodes;
}

function showTrace(data) {
  const chain = element('ol', null, 'chain');
  for (const [label, value] of [
    ['Request · TaskFlow API', data?.request_id],
    ['Log · Loki', data?.log.message],
    ['Trace · Tempo', data?.trace_id],
  ]) {
    const step = element('li');
    step.append(element('span', label, 'label'), element('code', value ?? '—'));
    chain.append(step);
  }
  if (!data) return [chain];
  const fields = Object.entries(data.log)
    .filter(([, value]) => value === null || typeof value !== 'object')
    .map(([name, value]) => [name, String(value)]);
  return [
    chain,
    link('Open trace in Grafana', data.grafana_url),
    element('h3', 'Request log', 'label'),
    facts(fields, 'facts log'),
    evidence('View raw log', JSON.stringify(data.log, null, 2)),
  ];
}

function showRelease(data) {
  const nodes = [metrics(
    ['Running version', data?.version, data?.environment],
    ['Build revision', data?.revision.slice(0, 12), data?.revision, 'mono'],
  )];
  if (!data) return nodes;
  // The result only carries the combined verdict, so the envelope is known only when both statuses match.
  const statusesMatch = data.projects_status === 200 && data.invalid_status === 422;
  nodes.push(
    element('h3', 'API checks', 'label'),
    checklist([
      ['Project list returns 200', `HTTP ${data.projects_status}`, data.projects_status === 200],
      ['Invalid page returns 422', `HTTP ${data.invalid_status}`, data.invalid_status === 422],
      ['Error envelope has code, message, details', '', statusesMatch ? data.passed : null],
    ]),
    verdict(data.passed, 'All API checks passed', 'API checks failed'),
  );
  return nodes;
}

const loadedNote = ({tasks, projects, assignees}) =>
  `${tasks} for tasks · ${projects} for projects · ${assignees} for assignees`;

function showQueries(data) {
  const nodes = [metrics(
    ['Lazy loading', data && `${data.lazy.count} queries`, data && loadedNote(data.lazy.loaded)],
    ['selectinload()', data && `${data.eager.count} queries`, data && loadedNote(data.eager.loaded)],
  )];
  if (!data) return nodes;
  const [small, large] = data.endpoint;
  const sql = ({statements}) => statements.map(({sql, times}) => `${times}× ${sql}`).join('\n\n');
  nodes.push(
    facts([['Fixture', `${data.tasks} tasks · ${data.projects} projects · ${data.assignees} assignees`]]),
    verdict(
      data.eager.count < data.lazy.count,
      `${ratio.format(data.lazy.count / data.eager.count)}× fewer queries`,
      'No fewer queries',
    ),
    element('h3', 'Real task-list endpoint', 'label'),
    facts([
      ['10 tasks', `${small} queries`],
      [`${data.tasks} tasks`, `${large} queries`],
      ['N+1', small === large ? 'No · the count stays flat' : 'Yes · the count grows with the page'],
    ]),
    evidence('View lazy-loading SQL', sql(data.lazy)),
    evidence('View selectinload() SQL', sql(data.eager)),
  );
  return nodes;
}

function showWebsockets(data) {
  const nodes = [metrics(
    ['Authenticated in', data && millis(data.auth_ms), data && `Workspace ${data.workspace_id} · project #${data.project_id}`],
    ['Open connections', data?.connections.map(count => number.format(count)).join(' → '), data && 'Before · during · after, from /metrics'],
  )];
  if (!data) return nodes;
  nodes.push(
    element('h3', 'Security guards', 'label'),
    checklist(data.checks.map(({name, observed, passed}) => [name, observed, passed])),
    verdict(data.passed, `All ${data.checks.length} guards held`, 'A guard did not hold'),
    link('Open Grafana dashboard', data.grafana_url),
  );
  return nodes;
}

function showLoad(data) {
  const nodes = [metrics(
    ['Throughput', data && `${number.format(Math.round(data.rps))} req/s`, data && `${number.format(data.requests)} requests · ${data.clients} clients · ${data.seconds} s`],
    ['p95 latency', data && tenths(data.p95_ms), data && `Target ≤ ${data.p95_target_ms} ms · p50 ${tenths(data.p50_ms)} · p99 ${tenths(data.p99_ms)}`],
  )];
  if (!data) return nodes;
  const p95Met = data.p95_ms <= data.p95_target_ms;
  const errorsMet = data.error_rate <= data.error_target;
  nodes.push(
    element('h3', 'Targets', 'label'),
    checklist([
      [`p95 ≤ ${data.p95_target_ms} ms`, tenths(data.p95_ms), p95Met],
      [`Errors ≤ ${percent(data.error_target)}`, `${data.errors} · ${percent(data.error_rate)}`, errorsMet],
      ['API counted every response', `${number.format(data.server_counted)} of ${number.format(data.requests)}`, data.server_counted >= data.requests],
    ]),
    facts([
      ['Prometheus p95', data.prometheus_p95_ms == null ? 'Not scraped yet' : tenths(data.prometheus_p95_ms)],
      ['4xx responses', number.format(data.client_errors)],
    ]),
    verdict(p95Met && errorsMet, 'Targets met', 'Target missed'),
    link('Open Grafana dashboard', data.grafana_url),
  );
  return nodes;
}

function currentDemo() {
  const key = location.hash.slice(1);
  return Object.hasOwn(demos, key) ? key : 'database';
}

function update() {
  const key = currentDemo();
  const demo = demos[key];
  session.textContent = demo.session;
  title.textContent = demo.title;
  description.textContent = demo.description;
  run.textContent = pending === key ? 'Running…' : demo.action;
  run.disabled = Boolean(pending);
  nav.forEach(link => {
    if (link.hash === `#${key}`) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });

  results.replaceChildren();
  const error = errors.get(key);
  status.classList.toggle('error', Boolean(error));
  const progress = pending === 'database' ? databaseProgress.message
    : liveOutput.get(pending)?.at(-1)?.message;
  status.textContent = error ?? (
    pending ? progress ?? demos[pending].progress : completed.has(key) ? 'Live run complete.' : ''
  );
  if (key === 'database' && databaseProgress) showDatabase(databaseProgress, completed.get(key));
  else if (key !== 'database' && (liveOutput.get(key)?.length || completed.has(key))) {
    const layout = element('div', null, 'live-layout');
    layout.append(showLiveOutput(key, liveOutput.get(key) ?? []));
    if (pending === key || completed.has(key)) {
      const summary = element('section', null, 'summary');
      summary.append(element('h2', demo.result, 'label'), ...demo.render(completed.get(key)));
      layout.append(summary);
    }
    results.append(layout);
  }
}

run.addEventListener('click', async () => {
  if (pending) return;
  const key = currentDemo();
  pending = key;
  started = performance.now();
  if (key === 'jobs') assignmentRequestId = undefined;
  if (key === 'database') databaseProgress = {before: {messages: []}, after: {messages: []}};
  else liveOutput.set(key, []);
  errors.delete(key);
  completed.delete(key);
  update();

  try {
    const query = new URLSearchParams({live: 'true'});
    if (key === 'traces' && assignmentRequestId) query.set('request_id', assignmentRequestId);
    const response = await fetch(`/demo/${key}?${query}`, {
      method: 'POST',
      headers: {'X-TaskFlow-Showcase': '1'},
    });
    if (response.ok && response.headers.get('content-type')?.includes('application/x-ndjson')) {
      const data = await readDemoStream(response, key);
      completed.set(key, data);
      if (key === 'jobs') assignmentRequestId = data.request_id;
      return;
    }
    const isJson = response.headers.get('content-type')?.includes('application/json');
    const data = isJson ? await response.json() : null;
    if (!response.ok || !data) {
      const message = typeof data?.detail === 'string' ? data.detail : 'The local demo failed.';
      throw new Error(message);
    }
    throw new Error('The server did not return live output. Refresh and try again.');
  } catch (error) {
    const message = error instanceof Error ? error.message : 'The live run failed.';
    if (key === 'traces' && assignmentRequestId) {
      assignmentRequestId = undefined;
      errors.set(key, `${message} Try again to trace a new project-list request.`);
    } else {
      errors.set(key, message);
    }
  } finally {
    pending = undefined;
    update();
  }
});

window.addEventListener('hashchange', update);
update();
