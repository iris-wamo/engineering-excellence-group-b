// NopeBot: when a PR check fails, leave a friendly comment on the PR with the failed run, a
// hint, and a rejection reason from No-as-a-Service (https://naas.isalman.dev/no).
//
// Called from .github/workflows/nopebot.yml through actions/github-script. Plain CommonJS with
// no dependencies; the helpers are exported so nopebot.test.js can test them with mocks.
'use strict';

const NAAS_URL = 'https://naas.isalman.dev/no';
const FETCH_TIMEOUT_MS = 5000;
const MAX_REASON_LENGTH = 300;
const BOT_LOGIN = 'github-actions[bot]';

const FALLBACK_REASONS = [
  'My horoscope said to avoid green checkmarks today.',
  'The CI hamster is on its lunch break.',
  'I asked the rubber duck. The duck said no.',
  'Not today. Possibly not tomorrow either, but let us stay optimistic.',
  'The stars are not aligned, and neither are the checks.',
];

// One hint per watched workflow, keyed by the workflow file name.
const HINTS = {
  'session-quality.yml':
    'Lint, type check, migrations or tests tripped over something. The run logs know exactly ' +
    'which one.',
  'pr-title.yml':
    'The title must be a conventional commit, e.g. `feat(session-06): add x`: type ' +
    '`feat|fix|docs|refactor|test|chore|ci|perf|build`, optional scope, and a description ' +
    'that starts with a lowercase letter.',
  'pr-body.yml':
    'The description needs `## Summary`, `## Why`, `## Assumptions Taken (if any)` (optional) ' +
    'and `## Test plan` sections, and the test plan may only contain checked `- [x]` items.',
};
const DEFAULT_HINT = 'The run logs have the details.';

/** Pick a fallback reason; `random` is injectable for tests. */
function pickFallbackReason(random = Math.random) {
  return FALLBACK_REASONS[Math.floor(random() * FALLBACK_REASONS.length) % FALLBACK_REASONS.length];
}

/**
 * Make untrusted text safe to put on one line of a markdown quote: one line only, capped in
 * length, markdown and HTML characters escaped, and no @mentions.
 * Returns '' when nothing printable is left.
 */
function sanitizeReason(raw) {
  if (typeof raw !== 'string') return '';
  let text = raw
    // Control characters and line/paragraph separators become spaces, so the text cannot
    // leave the quote by starting a new line.
    .replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g, ' ')
    // Zero-width and bidi control characters could hide or reorder text.
    .replace(/[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  const chars = Array.from(text);
  if (chars.length > MAX_REASON_LENGTH) {
    text = chars.slice(0, MAX_REASON_LENGTH - 1).join('').trimEnd() + '…';
  }
  return (
    text
      // HTML: entities, so no tags and no <!-- comments -->.
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      // Markdown: backslash-escape everything that could format, link or break out.
      .replace(/[\\`*_{}[\]()#+\-.!|~:]/g, '\\$&')
      // Mentions: a zero-width joiner after @ stops @user / @org/team pings.
      .replace(/@/g, '@\u200d')
      // Autolinks, which backslashes don't stop: #123 and GH-123 would link (and cross-reference)
      // an issue, and bare URLs would become links. A zero-width joiner breaks each pattern.
      .replace(/#/g, '#\u200d')
      .replace(/\b(GH)\\-/gi, '$1\\-\u200d')
      .replace(/\b(https?|ftp)\\:\/\//gi, '$1\\:\u200d//')
      .replace(/\bwww\\\./gi, 'www\u200d\\.')
  );
}

/** Fetch a reason from No-as-a-Service; on any problem, warn and return a fallback. */
async function fetchReason({ fetch, core, random } = {}) {
  try {
    if (typeof fetch !== 'function') throw new Error('fetch is not available');
    const res = await fetch(NAAS_URL, {
      headers: { accept: 'application/json' },
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    });
    if (!res || !res.ok) throw new Error(`HTTP ${res ? res.status : 'no response'}`);
    const type = (res.headers && res.headers.get && res.headers.get('content-type')) || '';
    if (!/\bjson\b/i.test(type)) throw new Error(`unexpected content type "${type}"`);
    const data = JSON.parse(await res.text());
    const reason = sanitizeReason(data && data.reason);
    if (!reason) throw new Error('response has no usable "reason"');
    return reason;
  } catch (err) {
    core.warning(`NopeBot: No-as-a-Service unavailable (${err && err.message}); using a fallback.`);
    return sanitizeReason(pickFallbackReason(random));
  }
}

/** Workflow file path without any "@ref" suffix, e.g. ".github/workflows/pr-title.yml". */
function workflowPath(run) {
  return String(run.path || '').split('@')[0];
}

/** Hidden marker that identifies NopeBot's comment for one (PR, workflow) pair. */
function commentMarker(run) {
  const id = workflowPath(run) || String(run.workflow_id || 'unknown');
  return `<!-- nopebot:${id.replace(/[^A-Za-z0-9._/-]/g, '')} -->`;
}

function hintFor(run) {
  const file = workflowPath(run).split('/').pop();
  return HINTS[file] || DEFAULT_HINT;
}

/** Build the comment body. `reason` must already be sanitised. */
function buildComment({ run, reason }) {
  const name = sanitizeReason(run.name || 'A check');
  const sha = String(run.head_sha || '').slice(0, 7);
  const url = /^https:\/\/github\.com\//.test(run.html_url || '') ? run.html_url : '';
  const runLink = url ? `[the failed run](${url})` : 'the failed run';
  return [
    commentMarker(run),
    `### 🙅 NopeBot says no`,
    '',
    `**${name}** failed on commit \`${sha}\`. See ${runLink}.`,
    '',
    'NopeBot asked the universe why, and the universe replied:',
    '',
    `> ${reason}`,
    '',
    `💡 **Hint:** ${hintFor(run)}`,
    '',
    'Fix it, push again, and NopeBot will happily find something else to say no to.',
    '',
    '<sub>NopeBot only comments; it never blocks a merge. Reasons courtesy of ' +
      'No-as-a-Service.</sub>',
  ].join('\n');
}

function repoFullName(context) {
  return `${context.repo.owner}/${context.repo.repo}`;
}

/** Why `pr` may not get a comment, or null if it qualifies. */
function rejectPullRequest(pr, run, repo) {
  if (!pr) return 'not found';
  if (pr.state !== 'open') return `is ${pr.state}`;
  if (!pr.head || !pr.head.repo || pr.head.repo.full_name !== repo) return 'is from a fork';
  if (!pr.base || !pr.base.repo || pr.base.repo.full_name !== repo) return 'targets another repo';
  if (pr.head.sha !== run.head_sha) {
    return `has moved on to ${String(pr.head.sha).slice(0, 7)}, so this failure is stale`;
  }
  return null;
}

/**
 * Find the open, same-repo PR whose head is the failed commit. Candidates come from
 * workflow_run.pull_requests, or (when that is empty) from the commit's associated PRs.
 * Each candidate is re-read with pulls.get before it is trusted. Returns the PR or null.
 */
async function findPullRequest({ github, context, core, run }) {
  const { owner, repo } = context.repo;
  const fullName = repoFullName(context);
  let numbers = (run.pull_requests || []).map((p) => p && p.number).filter(Number.isInteger);
  if (numbers.length === 0) {
    core.info('NopeBot: workflow_run.pull_requests is empty; looking the PR up by commit.');
    const { data } = await github.rest.repos.listPullRequestsAssociatedWithCommit({
      owner,
      repo,
      commit_sha: run.head_sha,
      per_page: 100,
    });
    numbers = (data || [])
      .filter(
        (p) =>
          p.state === 'open' &&
          p.head &&
          p.head.sha === run.head_sha &&
          p.base &&
          p.base.repo &&
          p.base.repo.full_name === fullName,
      )
      .map((p) => p.number);
  }
  if (numbers.length === 0) {
    core.info(`NopeBot: no open PR in ${fullName} has head ${run.head_sha}; nothing to do.`);
    return null;
  }
  for (const number of [...new Set(numbers)]) {
    const { data: pr } = await github.rest.pulls.get({ owner, repo, pull_number: number });
    const why = rejectPullRequest(pr, run, fullName);
    if (!why) return pr;
    core.info(`NopeBot: skipping PR #${number}: it ${why}.`);
  }
  return null;
}

/** Update NopeBot's existing comment for this workflow on the PR, or create one. */
async function upsertComment({ github, context, core, issueNumber, marker, body }) {
  const { owner, repo } = context.repo;
  const comments = await github.paginate(github.rest.issues.listComments, {
    owner,
    repo,
    issue_number: issueNumber,
    per_page: 100,
  });
  const existing = comments.find(
    (c) => c.user && c.user.login === BOT_LOGIN && (c.body || '').includes(marker),
  );
  if (existing) {
    await github.rest.issues.updateComment({ owner, repo, comment_id: existing.id, body });
    core.info(`NopeBot: updated comment ${existing.id} on PR #${issueNumber}.`);
    return 'updated';
  }
  await github.rest.issues.createComment({ owner, repo, issue_number: issueNumber, body });
  core.info(`NopeBot: commented on PR #${issueNumber}.`);
  return 'created';
}

/** Entry point for actions/github-script. Never throws because the reason API is down. */
async function nopebot({ github, context, core, fetch = globalThis.fetch, random }) {
  const run = context.payload && context.payload.workflow_run;
  if (!run) {
    core.info('NopeBot: not a workflow_run event; nothing to do.');
    return;
  }
  if (run.event !== 'pull_request' || run.conclusion !== 'failure') {
    core.info(`NopeBot: ${run.event} run concluded ${run.conclusion}; nothing to do.`);
    return;
  }
  const fullName = repoFullName(context);
  if (!run.head_repository || run.head_repository.full_name !== fullName) {
    core.info('NopeBot: the run comes from a fork; forks are ignored.');
    return;
  }
  const pr = await findPullRequest({ github, context, core, run });
  if (!pr) return;
  const reason = await fetchReason({ fetch, core, random });
  const body = buildComment({ run, reason });
  await upsertComment({
    github,
    context,
    core,
    issueNumber: pr.number,
    marker: commentMarker(run),
    body,
  });
}

module.exports = nopebot;
Object.assign(module.exports, {
  FALLBACK_REASONS,
  HINTS,
  MAX_REASON_LENGTH,
  NAAS_URL,
  buildComment,
  commentMarker,
  fetchReason,
  findPullRequest,
  pickFallbackReason,
  rejectPullRequest,
  sanitizeReason,
  upsertComment,
});
