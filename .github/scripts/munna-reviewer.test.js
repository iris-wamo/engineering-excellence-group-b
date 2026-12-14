// Tests for munna-reviewer.js. Run with: node --test .github/scripts/
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const munna = require('./munna-reviewer.js');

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

function makeContext(run) {
  return { repo: { owner: OWNER, repo: REPO }, payload: { workflow_run: run } };
}

const ACTIONS = 'github-actions[bot]';
const PREFIX = ''; // the comment starts straight with the line

/** A Munna comment as GitHub would return it. */
function munnaComment({ id, workflow = WORKFLOWS.quality, line, login = ACTIONS }) {
  const body = munna.buildComment({ run: makeRun(workflow), line, laughs: '😂🤣' });
  return { id, user: { login }, body };
}

async function runBot({
  run = makeRun(),
  github = makeGithub(),
  core = makeCore(),
  random = () => 0,
  appSlug = '',
} = {}) {
  await munna({ github, context: makeContext(run), core, random, appSlug });
  const names = github.calls.map((c) => c.name);
  const created = github.calls.filter((c) => c.name === 'issues.createComment');
  const updated = github.calls.filter((c) => c.name === 'issues.updateComment');
  return { github, core, names, created, updated };
}

/** The Roman Urdu line a posted body says. */
const lineIn = (body) => munna.lineOf(body);

// 1-3: each watched workflow gets its own one-line comment.
for (const key of ['quality', 'title', 'body']) {
  test(`failed "${WORKFLOWS[key].name}" PR run posts a one-line Munna comment`, async () => {
    const run = makeRun(WORKFLOWS[key]);
    const { created, updated } = await runBot({ run });
    assert.equal(created.length, 1);
    assert.equal(updated.length, 0);
    const { issue_number: issueNumber, body } = created[0].args;
    assert.equal(issueNumber, 7);
    const [marker, text, ...rest] = body.split('\n');
    assert.equal(marker, munna.commentMarker(run));
    assert.ok(marker.includes(WORKFLOWS[key].path));
    assert.ok(text.startsWith(lineIn(body)));
    assert.doesNotMatch(text, /Munna Reviewer|🤖/);
    assert.ok(munna.LINES.includes(lineIn(body)));
    assert.deepEqual(rest, [], 'the visible comment is exactly one line');
  });
}

// 4: nothing to do for success, cancelled, skipped, push, or a non-workflow_run event.
for (const overrides of [
  { conclusion: 'success' },
  { conclusion: 'cancelled' },
  { conclusion: 'skipped' },
  { event: 'push' },
  { event: 'push', head_branch: 'main', pull_requests: [] },
]) {
  test(`does nothing for ${JSON.stringify(overrides)}`, async () => {
    const { names } = await runBot({ run: makeRun(overrides) });
    assert.deepEqual(names, []);
  });
}

test('does nothing without a workflow_run payload', async () => {
  const github = makeGithub();
  const context = { repo: { owner: OWNER, repo: REPO }, payload: {} };
  await munna({ github, context, core: makeCore() });
  assert.deepEqual(github.calls, []);
});

// 5: finding the PR.
test('empty pull_requests falls back to the commit lookup', async () => {
  const github = makeGithub({
    associated: [
      { number: 3, state: 'closed', head: { sha: SHA }, base: { repo: { full_name: FULL } } },
      { number: 7, state: 'open', head: { sha: SHA }, base: { repo: { full_name: FULL } } },
    ],
  });
  const { names, created } = await runBot({ run: makeRun({ pull_requests: [] }), github });
  assert.ok(names.includes('repos.listPullRequestsAssociatedWithCommit'));
  assert.equal(created.length, 1);
  assert.equal(created[0].args.issue_number, 7);
});

test('no associated PR: no comment', async () => {
  const github = makeGithub({ associated: [] });
  const { created, updated } = await runBot({ run: makeRun({ pull_requests: [] }), github });
  assert.equal(created.length + updated.length, 0);
});

test('stale failure (PR moved on) and closed PR: no comment', async () => {
  const moved = makePr({ head: { sha: 'f'.repeat(40), repo: { full_name: FULL } } });
  for (const pr of [moved, makePr({ state: 'closed' })]) {
    const { created, updated } = await runBot({ github: makeGithub({ prs: { 7: pr } }) });
    assert.equal(created.length + updated.length, 0);
  }
});

// 6: forks.
test('fork runs are ignored before any API call', async () => {
  const run = makeRun({ head_repository: { full_name: 'someone/app' } });
  const { names } = await runBot({ run });
  assert.deepEqual(names, []);
});

test('a PR whose head repo is a fork gets no comment', async () => {
  const pr = makePr({ head: { sha: SHA, repo: { full_name: 'someone/app' } } });
  const { created, updated } = await runBot({ github: makeGithub({ prs: { 7: pr } }) });
  assert.equal(created.length + updated.length, 0);
});

// 7: no duplicates.
test('a second failure of the same check updates its comment with a different line', async () => {
  const first = munna.LINES[0];
  const github = makeGithub({ comments: [munnaComment({ id: 55, line: first })] });
  const { created, updated } = await runBot({ github });
  assert.equal(created.length, 0);
  assert.equal(updated.length, 1);
  assert.equal(updated[0].args.comment_id, 55);
  assert.notEqual(lineIn(updated[0].args.body), first);
});

test("another check's Munna comment is left alone, and its line is not reused", async () => {
  const other = munna.LINES[0];
  const github = makeGithub({
    comments: [munnaComment({ id: 60, workflow: WORKFLOWS.title, line: other })],
  });
  const { created, updated } = await runBot({ github });
  assert.equal(updated.length, 0);
  assert.equal(created.length, 1);
  assert.notEqual(lineIn(created[0].args.body), other);
});

test('a comment by someone else carrying the marker is not treated as Munna', async () => {
  const fake = { ...munnaComment({ id: 61, line: munna.LINES[0] }), user: { login: 'mallory' } };
  const { created, updated } = await runBot({ github: makeGithub({ comments: [fake] }) });
  assert.equal(updated.length, 0);
  assert.equal(created.length, 1);
  // ...and its line does not count as used either.
  assert.equal(lineIn(created[0].args.body), munna.LINES[0]);
});

// 8: never repeat a line on the same PR.
test('pickLine skips every line already used on the PR', () => {
  const used = new Set(munna.LINES.slice(0, -1));
  for (const r of [0, 0.5, 0.999]) {
    assert.equal(munna.pickLine({ used, random: () => r }), munna.LINES.at(-1));
  }
});

test('when all lines are used, it still changes the line of the comment it replaces', () => {
  const used = new Set(munna.LINES);
  for (const r of [0, 0.25, 0.5, 0.999]) {
    const line = munna.pickLine({ used, current: munna.LINES[0], random: () => r });
    assert.ok(munna.LINES.includes(line));
    assert.notEqual(line, munna.LINES[0]);
  }
});

test('the line list is non-empty, unique, and single-line', () => {
  assert.ok(munna.LINES.length >= 50);
  assert.equal(new Set(munna.LINES).size, munna.LINES.length);
  for (const l of munna.LINES) assert.doesNotMatch(l, /\n|<|@/);
});

// 9: identity (GitHub App or github-actions[bot]).
test('botLogin: App slug when valid, else github-actions[bot]', () => {
  assert.equal(munna.botLogin('munna-reviewer'), 'munna-reviewer[bot]');
  assert.equal(munna.botLogin(''), ACTIONS);
  assert.equal(munna.botLogin(undefined), ACTIONS);
  assert.equal(munna.botLogin('Evil Slug'), ACTIONS);
});

test('as the App, it edits only its own comment but counts both identities\' lines', async () => {
  const old = munnaComment({ id: 70, line: munna.LINES[0] }); // github-actions[bot], same check
  const mine = munnaComment({
    id: 71,
    workflow: WORKFLOWS.title,
    line: munna.LINES[1],
    login: 'munna-reviewer[bot]',
  });
  const github = makeGithub({ comments: [old, mine] });
  const { created, updated } = await runBot({ github, appSlug: 'munna-reviewer' });
  // The old Actions-bot comment for this check can't be edited by the App: a new one is posted.
  assert.equal(updated.length, 0);
  assert.equal(created.length, 1);
  const line = lineIn(created[0].args.body);
  assert.notEqual(line, munna.LINES[0]);
  assert.notEqual(line, munna.LINES[1]);
});

test('as the App, a second failure updates the App comment', async () => {
  const mine = munnaComment({ id: 72, line: munna.LINES[3], login: 'munna-reviewer[bot]' });
  const { created, updated } = await runBot({
    github: makeGithub({ comments: [mine] }),
    appSlug: 'munna-reviewer',
  });
  assert.equal(created.length, 0);
  assert.equal(updated[0].args.comment_id, 72);
});

test('buildComment and lineOf round-trip, and the marker is the only HTML', () => {
  const run = makeRun(WORKFLOWS.body);
  const body = munna.buildComment({ run, line: munna.LINES[5] });
  assert.equal(munna.lineOf(body), munna.LINES[5]);
  assert.equal(body.match(/<!--/g).length, 1);
  assert.equal(munna.lineOf('no prefix here'), '');
});

// 10: laughing emojis at the end of every comment.
const LAUGH_RUN = new RegExp(`^(?:${munna.LAUGHS.join('|')}){1,${munna.MAX_LAUGHS}}$`, 'u');

test('every posted comment ends with 1 to 3 laughing emojis after the line', async () => {
  for (const r of [0, 0.3, 0.6, 0.999]) {
    const { created } = await runBot({ random: () => r });
    const text = created[0].args.body.split('\n')[1];
    const line = munna.lineOf(created[0].args.body);
    assert.ok(text.startsWith(`${PREFIX}${line} `));
    assert.match(text.slice(`${PREFIX}${line} `.length), LAUGH_RUN);
  }
});

test('pickLaughs returns between 1 and MAX_LAUGHS laughing emojis', () => {
  const seen = new Set();
  for (let i = 0; i < 200; i++) {
    const laughs = munna.pickLaughs();
    assert.match(laughs, LAUGH_RUN);
    seen.add(Array.from(laughs).length);
  }
  assert.deepEqual([...seen].sort(), [1, 2, 3]);
});

test('lineOf ignores the emojis, including after a line that ends in its own emoji', () => {
  const run = makeRun();
  for (const line of [munna.LINES[0], munna.LINES[1], munna.LINES.at(-1)]) {
    assert.equal(munna.lineOf(munna.buildComment({ run, line, laughs: '🤣😹💀' })), line);
  }
});

// 11: no "🤖 Munna Reviewer:" prefix, but comments that still have it are understood.
test('the comment has no robot or name prefix, only the line and the laughs', () => {
  const body = munna.buildComment({ run: makeRun(), line: munna.LINES[1], laughs: '🤣' });
  assert.equal(body.split('\n')[1], `${munna.LINES[1]} 🤣`);
});

test('lines in old prefixed comments still count as used', async () => {
  const run = makeRun();
  const old = {
    id: 80,
    user: { login: ACTIONS },
    body: [
      munna.commentMarker(makeRun(WORKFLOWS.title)),
      `${munna.LEGACY_PREFIX}${munna.LINES[0]} 😂`,
    ].join('\n'),
  };
  assert.equal(munna.lineOf(old.body), munna.LINES[0]);
  const { created } = await runBot({ run, github: makeGithub({ comments: [old] }) });
  assert.notEqual(lineIn(created[0].args.body), munna.LINES[0]);
});
