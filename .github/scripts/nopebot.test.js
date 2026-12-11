// Tests for nopebot.js. Run with: node --test .github/scripts/
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const nopebot = require('./nopebot.js');

const OWNER = 'team';
const REPO = 'app';
const FULL = `${OWNER}/${REPO}`;
const SHA = 'abcdef1234567890abcdef1234567890abcdef12';
const RUN_URL = 'https://github.com/team/app/actions/runs/42';

const WORKFLOWS = {
  quality: {
    name: 'Session quality gate',
    path: '.github/workflows/session-quality.yml',
    workflow_id: 1,
  },
  title: { name: 'PR title', path: '.github/workflows/pr-title.yml', workflow_id: 2 },
  body: { name: 'PR description', path: '.github/workflows/pr-body.yml', workflow_id: 3 },
};

function makeRun(overrides = {}) {
  return {
    ...WORKFLOWS.quality,
    event: 'pull_request',
    conclusion: 'failure',
    head_sha: SHA,
    head_branch: 'feature/x',
    html_url: RUN_URL,
    head_repository: { full_name: FULL },
    pull_requests: [{ number: 7, head: { sha: SHA }, base: { repo: { name: REPO } } }],
    ...overrides,
  };
}

function makePr(overrides = {}) {
  return {
    number: 7,
    state: 'open',
    head: { sha: SHA, repo: { full_name: FULL } },
    base: { repo: { full_name: FULL } },
    ...overrides,
  };
}

/** Octokit-like mock that records every call. */
function makeGithub({ prs = { 7: makePr() }, associated = [], comments = [] } = {}) {
  const calls = [];
  const record = (name, fn) => async (args) => {
    calls.push({ name, args });
    return fn(args);
  };
  const github = {
    calls,
    rest: {
      pulls: {
        get: record('pulls.get', ({ pull_number }) => {
          if (!prs[pull_number]) throw Object.assign(new Error('Not Found'), { status: 404 });
          return { data: prs[pull_number] };
        }),
      },
      repos: {
        listPullRequestsAssociatedWithCommit: record(
          'repos.listPullRequestsAssociatedWithCommit',
          () => ({ data: associated }),
        ),
      },
      issues: {
        listComments: record('issues.listComments', () => ({ data: comments })),
        createComment: record('issues.createComment', () => ({ data: { id: 999 } })),
        updateComment: record('issues.updateComment', () => ({ data: {} })),
      },
    },
    paginate: async (method, args) => {
      calls.push({ name: 'paginate', args });
      const { data } = await method(args);
      return data;
    },
  };
  return github;
}

function makeCore() {
  const logs = { info: [], warning: [] };
  return {
    logs,
    info: (m) => logs.info.push(m),
    warning: (m) => logs.warning.push(m),
  };
}

function jsonResponse(body, { status = 200, type = 'application/json; charset=utf-8' } = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (h) => (h.toLowerCase() === 'content-type' ? type : null) },
    text: async () => (typeof body === 'string' ? body : JSON.stringify(body)),
  };
}

function okFetch(reason = 'I would rather reorganise my sock drawer.') {
  const fetch = async (url, opts) => {
    fetch.calls.push({ url, opts });
    return jsonResponse({ reason });
  };
  fetch.calls = [];
  return fetch;
}

function makeContext(run) {
  return { repo: { owner: OWNER, repo: REPO }, payload: { workflow_run: run } };
}

async function runBot({
  run = makeRun(),
  github = makeGithub(),
  fetch = okFetch(),
  core = makeCore(),
} = {}) {
  await nopebot({ github, context: makeContext(run), core, fetch, random: () => 0 });
  const names = github.calls.map((c) => c.name);
  const created = github.calls.filter((c) => c.name === 'issues.createComment');
  const updated = github.calls.filter((c) => c.name === 'issues.updateComment');
  return { github, core, fetch, names, created, updated };
}

// 1-3: one comment per failed workflow, with its name, reason, run link, sha and hint.
for (const [key, hint] of [
  ['quality', /Lint, type check, migrations or tests/],
  [
    'title',
    /conventional commit.*feat\(session-06\): add x.*feat\|fix\|docs\|refactor\|test\|chore\|ci\|perf\|build.*lowercase/s,
  ],
  ['body', /## Summary.*## Why.*## Assumptions Taken \(if any\).*## Test plan.*- \[x\]/s],
]) {
  test(`failed "${WORKFLOWS[key].name}" PR run creates a comment`, async () => {
    const { created, updated, fetch } = await runBot({ run: makeRun(WORKFLOWS[key]) });
    assert.equal(created.length, 1);
    assert.equal(updated.length, 0);
    assert.equal(fetch.calls.length, 1);
    assert.equal(fetch.calls[0].url, 'https://naas.isalman.dev/no');
    assert.ok(fetch.calls[0].opts.signal, 'fetch uses an abort signal');
    const { issue_number, body } = created[0].args;
    assert.equal(issue_number, 7);
    assert.ok(body.startsWith(`<!-- nopebot:${WORKFLOWS[key].path} -->`));
    assert.ok(body.includes(`**${nopebot.sanitizeReason(WORKFLOWS[key].name)}** failed`));
    assert.ok(body.includes(`(${RUN_URL})`));
    assert.ok(body.includes('`abcdef1`'));
    assert.ok(body.includes('> I would rather reorganise my sock drawer\\.'));
    assert.match(body, hint);
    assert.match(body, /never blocks a merge/);
  });
}

// 4: nothing but failed pull_request runs triggers anything.
for (const overrides of [
  { conclusion: 'success' },
  { conclusion: 'cancelled' },
  { conclusion: 'skipped' },
  { event: 'push' },
  { event: 'push', head_branch: 'main', pull_requests: [] },
]) {
  test(`ignores ${JSON.stringify(overrides)}`, async () => {
    const { names, fetch } = await runBot({ run: makeRun(overrides) });
    assert.deepEqual(names, []);
    assert.equal(fetch.calls.length, 0);
  });
}

test('missing workflow_run payload does nothing', async () => {
  const github = makeGithub();
  const fetch = okFetch();
  const context = { repo: { owner: OWNER, repo: REPO }, payload: {} };
  await nopebot({ github, context, core: makeCore(), fetch });
  assert.deepEqual(github.calls, []);
  assert.equal(fetch.calls.length, 0);
});

// 5: PR lookup.
test('empty pull_requests falls back to the commit lookup', async () => {
  const github = makeGithub({
    prs: { 8: makePr({ number: 8 }) },
    associated: [
      makePr({ number: 5, state: 'closed' }),
      makePr({ number: 6, head: { sha: 'other', repo: { full_name: FULL } } }),
      makePr({ number: 9, base: { repo: { full_name: 'someone/else' } } }),
      makePr({ number: 8 }),
    ],
  });
  const { names, created } = await runBot({ run: makeRun({ pull_requests: [] }), github });
  assert.ok(names.includes('repos.listPullRequestsAssociatedWithCommit'));
  const gets = github.calls.filter((c) => c.name === 'pulls.get').map((c) => c.args.pull_number);
  assert.deepEqual(gets, [8]);
  assert.equal(created.length, 1);
  assert.equal(created[0].args.issue_number, 8);
});

test('no PR at all: no comment, no error', async () => {
  const github = makeGithub({ associated: [] });
  const run = makeRun({ pull_requests: [] });
  const { created, updated, fetch, core } = await runBot({ run, github });
  assert.equal(created.length + updated.length, 0);
  assert.equal(fetch.calls.length, 0);
  assert.ok(core.logs.info.some((m) => /no open PR/.test(m)));
});

test('stale head sha (PR moved on): no comment', async () => {
  const stale = makePr({ head: { sha: 'newer000', repo: { full_name: FULL } } });
  const github = makeGithub({ prs: { 7: stale } });
  const { created, updated, core } = await runBot({ github });
  assert.equal(created.length + updated.length, 0);
  assert.ok(core.logs.info.some((m) => /stale/.test(m)));
});

test('closed PR: no comment', async () => {
  const github = makeGithub({ prs: { 7: makePr({ state: 'closed' }) } });
  const { created, updated } = await runBot({ github });
  assert.equal(created.length + updated.length, 0);
});

// 6: forks.
test('fork run (head_repository mismatch) is ignored before any API call', async () => {
  const run = makeRun({ head_repository: { full_name: 'evil/app' } });
  const { names, fetch } = await runBot({ run });
  assert.deepEqual(names, []);
  assert.equal(fetch.calls.length, 0);
});

test("PR whose head.repo is a fork is ignored", async () => {
  const fork = makePr({ head: { sha: SHA, repo: { full_name: 'evil/app' } } });
  const github = makeGithub({ prs: { 7: fork } });
  const { created, updated, core } = await runBot({ github });
  assert.equal(created.length + updated.length, 0);
  assert.ok(core.logs.info.some((m) => /fork/.test(m)));
});

test('PR with a deleted head repo is treated as a fork', async () => {
  const github = makeGithub({ prs: { 7: makePr({ head: { sha: SHA, repo: null } }) } });
  const { created } = await runBot({ github });
  assert.equal(created.length, 0);
});

// 7: API failures fall back and still post.
const failingFetches = {
  'fetch throws': async () => {
    throw new TypeError('fetch failed');
  },
  timeout: async () => {
    throw new DOMException('The operation was aborted due to timeout', 'TimeoutError');
  },
  'non-2xx': async () => jsonResponse({ reason: 'nope' }, { status: 503 }),
  'invalid JSON': async () => jsonResponse('{not json'),
  'not JSON content type': async () => jsonResponse('<html>hi</html>', { type: 'text/html' }),
  'missing reason': async () => jsonResponse({ message: 'hi' }),
  'empty reason': async () => jsonResponse({ reason: '   ' }),
  'non-string reason': async () => jsonResponse({ reason: 42 }),
  'null body': async () => jsonResponse('null'),
};
for (const [label, fetch] of Object.entries(failingFetches)) {
  test(`API failure (${label}) uses a fallback reason and still posts`, async () => {
    const { created, core } = await runBot({ fetch });
    assert.equal(created.length, 1);
    const fallback = nopebot.sanitizeReason(nopebot.FALLBACK_REASONS[0]);
    assert.ok(created[0].args.body.includes(`> ${fallback}`));
    assert.equal(core.logs.warning.length, 1);
  });
}

test('fetchReason passes a timeout signal', async () => {
  let signal;
  await nopebot.fetchReason({
    fetch: async (_url, opts) => {
      signal = opts.signal;
      return jsonResponse({ reason: 'no' });
    },
    core: makeCore(),
  });
  assert.ok(signal instanceof AbortSignal);
  assert.equal(signal.aborted, false);
});

// 8: no duplicate comments.
test('second run updates the existing NopeBot comment', async () => {
  const marker = nopebot.commentMarker(makeRun());
  const github = makeGithub({
    comments: [
      { id: 1, user: { login: 'someone' }, body: 'lgtm' },
      { id: 2, user: { login: 'github-actions[bot]' }, body: `${marker}\nold` },
    ],
  });
  const { created, updated, names } = await runBot({ github });
  assert.ok(names.includes('paginate'));
  assert.equal(created.length, 0);
  assert.equal(updated.length, 1);
  assert.equal(updated[0].args.comment_id, 2);
  assert.ok(updated[0].args.body.startsWith(marker));
});

test("another user's comment containing the marker is not ours", async () => {
  const marker = nopebot.commentMarker(makeRun());
  const github = makeGithub({
    comments: [{ id: 3, user: { login: 'mallory' }, body: `${marker} gotcha` }],
  });
  const { created, updated } = await runBot({ github });
  assert.equal(updated.length, 0);
  assert.equal(created.length, 1);
});

test("another workflow's NopeBot comment is left alone", async () => {
  const otherMarker = nopebot.commentMarker(makeRun(WORKFLOWS.title));
  const github = makeGithub({
    comments: [{ id: 4, user: { login: 'github-actions[bot]' }, body: `${otherMarker}\nold` }],
  });
  const { created, updated } = await runBot({ github });
  assert.equal(updated.length, 0);
  assert.equal(created.length, 1);
});

test('markers differ per workflow', () => {
  const markers = Object.values(WORKFLOWS).map((w) => nopebot.commentMarker(makeRun(w)));
  assert.equal(new Set(markers).size, 3);
  const withRef = makeRun({ path: '.github/workflows/pr-title.yml@refs/heads/main' });
  assert.equal(nopebot.commentMarker(withRef), '<!-- nopebot:.github/workflows/pr-title.yml -->');
});

// 9: hostile reasons.
test('malicious reason is neutralised', async () => {
  const evil =
    '@everyone hi @org/team\n\n# Heading\n<!-- hidden --> <img src=x onerror=alert(1)>' +
    ' [click](https://evil.example) ![img](x) `code` **bold** <details>' +
    '\r\n> quote\u2028- item\u200b';
  const { created } = await runBot({ fetch: okFetch(evil) });
  const body = created[0].args.body;
  const quoteLine = body.split('\n').find((l) => l.startsWith('> '));
  const reason = quoteLine.slice(2);
  // The whole reason stays on the single quote line.
  assert.ok(reason.includes('Heading') && reason.includes('item'));
  assert.equal(body.split('\n').filter((l) => l.includes('Heading')).length, 1);
  // No pings.
  assert.doesNotMatch(reason, /@[A-Za-z]/);
  assert.ok(reason.includes('@\u200deveryone'));
  // No raw HTML or comments: the only HTML comment in the body is our marker.
  assert.doesNotMatch(reason, /[<>]/);
  assert.equal(body.match(/<!--/g).length, 1);
  // No live markdown: links, images, code and emphasis are escaped.
  assert.doesNotMatch(reason, /(^|[^\\])[`*[\]()!#]/);
  assert.ok(reason.includes('\\[click\\]\\(https\\:'));
  // Zero-width characters from the input are gone (only the ZWJs we insert remain).
  assert.doesNotMatch(
    reason.replace(/(@|#|GH\\-|\\:|www)\u200d/gi, '$1'),
    /[\u200b-\u200f]/,
  );
});

test('issue references and bare URLs are not autolinked', () => {
  const out = nopebot.sanitizeReason('See #1, gh-2, https://evil.example and www.evil.example');
  // GitHub autolinks these even when backslash-escaped, so each must be broken by a ZWJ.
  assert.doesNotMatch(out, /#\d/);
  assert.ok(out.includes('#\u200d1'));
  assert.doesNotMatch(out, /\bgh\\?-\d/i);
  assert.doesNotMatch(out, /https?\\?:\/\//);
  assert.ok(out.includes('https\\:\u200d//'));
  assert.doesNotMatch(out, /www\\?\./);
});

test('sanitizeReason caps the length', () => {
  const out = nopebot.sanitizeReason('a'.repeat(1000));
  assert.equal(Array.from(out).length, nopebot.MAX_REASON_LENGTH);
  assert.ok(out.endsWith('…'));
  assert.equal(nopebot.sanitizeReason(''), '');
  assert.equal(nopebot.sanitizeReason(undefined), '');
});

test('buildComment drops a non-GitHub run URL', () => {
  const run = makeRun({ html_url: 'javascript:alert(1)' });
  const body = nopebot.buildComment({ run, reason: 'no' });
  assert.doesNotMatch(body, /javascript/);
});
