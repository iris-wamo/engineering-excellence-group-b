// Munna Reviewer: when a PR check fails, leave a one-line Roman Urdu comment on the PR, picked at
// random and never one already used on that PR (until all lines have been used).
//
// Called from .github/workflows/munna-reviewer.yml through actions/github-script. Plain CommonJS
// with no dependencies; the helpers are exported so munna-reviewer.test.js can test them.
'use strict';

const BOT_NAME = 'Munna Reviewer';
// Who posts: the Munna Reviewer GitHub App when the workflow minted its token, else the Actions
// bot.
const ACTIONS_LOGIN = 'github-actions[bot]';
// Comments posted before this prefix was dropped still start with it; lineOf strips it so their
// lines keep counting as used.
const LEGACY_PREFIX = `🤖 **${BOT_NAME}:** `;

const LINES = [
  // Short one-liners
  'Bhai scene on nahi, checks gone hain. 😭',
  'Pipeline ro rahi hai.',
  'Kya kar rahe ho ustad?',
  'Green tick kidhar hai janaab?',
  'Code mein masla hai, confidence mein nahi.',
  'Merge ka khwab filhal khwab hi rehne do.',
  'Bas kar paglay, rulaye ga kya?',
  'Tests ne haath jor diye hain.',
  'Bhai thora sa aur soch lete.',
  'Ye zulm hai CI ke saath.',
  // Savage but friendly
  'O bhai, ye code hai ya dushmani?',
  'Checks fail ho gaye, izzat bhi saath le gaye.',
  'Bhai merge karna tha, career khatam nahi.',
  'Kya soch ke code likha tha ustad?',
  'CI/CD ne bhi keh diya: mujhse nahi hoga.',
  'Ye PR dekh kar tests ne resign kar diya.',
  'Bhai pehle code ko samjha lo, phir merge karna.',
  'Production ko bachane ke liye checks fail kar diye gaye hain.',
  'Itna confidence aur itne failed checks. Wah!',
  'Code ko thori si tawajjo aur de do, bhai.',
  // Full desi mode
  'Amma kehti thi beta engineer banega, ye nahi bataya tha. 😭',
  'Bhai ye kya kar diya, ghar walon ko kya jawab doge?',
  'Allah reham, pipeline shaheed ho gayi.',
  'Ustaad, keyboard theek chal raha hai na?',
  'Code mein barkat nahi lag rahi.',
  'Nazar lag gayi hai is PR ko.',
  'Bhai debugger bulao, molvi nahi.',
  'Ye PR hai ya mushkil waqt ki nishani?',
  'Chalo koi nahi, galti insaan se hi hoti hai. Lekin itni?',
  'Tests pass karwa lo, phir mithai baantna.',
  // Sarcastic CI/CD bot
  'Main sirf bot hoon, lekin mujhe bhi dukh hua.',
  'Expected: Green checks. Reality: National tragedy.',
  'Merge button ko abhi chutti de do.',
  'Congratulations! Aap ne naye bugs introduce kar diye.',
  'Pipeline ne aapki creativity reject kar di.',
  'Code review se pehle code ko review kar lo.',
  'Tests pass karwana optional nahi tha bhai.',
  'Ye code local pe chal raha tha ya imagination mein?',
  'Green tick ka sapna, red cross ki haqeeqat.',
  'PR bhejne se pehle Bismillah parh liya karo.',
  // Extra random comments
  'Bhai CI ko personal dushmani kyun bana rahe ho?',
  'Ek aur failed check, ek aur chai ka cup. ☕',
  'Pipeline ka mood off kar diya.',
  'Ye commit thora zyada hi adventurous tha.',
  'Tests ko bhi break chahiye, lekin tumne unhein trauma de diya.',
  'Merge se pehle zara apne code se sulah kar lo.',
  'Red checks dekh kar dil garden garden nahi, barbaad ho gaya.',
  'Bhai code push kiya tha ya surprise attack?',
  'Is PR ko green signal ki sakht zaroorat hai.',
  'Koi baat nahi, retry karo. Shayad is dafa qismat saath de.',
];

// 1 to 3 of these go at the end of every comment, picked at random.
const LAUGHS = ['😂', '🤣', '😆', '😹', '😅', '😁', '😄', '😝', '🙈', '💀'];
const MAX_LAUGHS = 3;

/** Workflow file path without any "@ref" suffix, e.g. ".github/workflows/pr-title.yml". */
function workflowPath(run) {
  return String(run.path || '').split('@')[0];
}

/** Hidden marker that identifies Munna's comment for one (PR, workflow) pair. */
function commentMarker(run) {
  const id = workflowPath(run) || String(run.workflow_id || 'unknown');
  return `<!-- munna-reviewer:${id.replace(/[^A-Za-z0-9._/-]/g, '')} -->`;
}

/** Munna's comments on the PR: by one of `logins` and carrying a Munna marker. */
function isMunnaComment(c, logins) {
  return Boolean(c && c.user && logins.includes(c.user.login)) &&
    (c.body || '').includes('<!-- munna-reviewer:');
}

/** The login this run posts as: "<app-slug>[bot]" when an App token is used. */
function botLogin(appSlug) {
  return /^[a-z0-9-]+$/.test(appSlug || '') ? `${appSlug}[bot]` : ACTIONS_LOGIN;
}

/**
 * Which of LINES a Munna comment says (ignoring the laughing emojis after it), or '' if none.
 * The longest match wins, so a line that starts with another line is still told apart.
 */
function lineOf(body) {
  const lines = (body || '').split('\n');
  const at = lines.findIndex((l) => l.startsWith('<!-- munna-reviewer:'));
  if (at === -1 || at + 1 >= lines.length) return '';
  let text = lines[at + 1].trim();
  if (text.startsWith(LEGACY_PREFIX)) text = text.slice(LEGACY_PREFIX.length).trim();
  const matches = LINES.filter((l) => text === l || text.startsWith(`${l} `));
  return matches.reduce((a, b) => (b.length > a.length ? b : a), '');
}

/** 1 to MAX_LAUGHS random laughing emojis, e.g. "🤣😹". `random` is injectable for tests. */
function pickLaughs(random = Math.random) {
  const at = (r, n) => Math.floor(r * n) % n;
  const count = 1 + at(random(), MAX_LAUGHS);
  return Array.from({ length: count }, () => LAUGHS[at(random(), LAUGHS.length)]).join('');
}

/**
 * A random line not yet used in any of Munna's comments on this PR. Once all are used, any line
 * except the one the comment being replaced already says. `random` is injectable for tests.
 */
function pickLine({ used = new Set(), current = '', random = Math.random } = {}) {
  let pool = LINES.filter((l) => !used.has(l));
  if (pool.length === 0) pool = LINES.filter((l) => l !== current);
  if (pool.length === 0) pool = LINES;
  return pool[Math.floor(random() * pool.length) % pool.length];
}

/** The whole comment: the hidden marker, then the line, ending in the laughing emojis. */
function buildComment({ run, line, laughs = '' }) {
  return `${commentMarker(run)}\n${line}${laughs ? ` ${laughs}` : ''}`;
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
    core.info('Munna Reviewer: workflow_run.pull_requests is empty; looking the PR up by commit.');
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
    core.info(`Munna Reviewer: no open PR in ${fullName} has head ${run.head_sha}; nothing to do.`);
    return null;
  }
  for (const number of [...new Set(numbers)]) {
    const { data: pr } = await github.rest.pulls.get({ owner, repo, pull_number: number });
    const why = rejectPullRequest(pr, run, fullName);
    if (!why) return pr;
    core.info(`Munna Reviewer: skipping PR #${number}: it ${why}.`);
  }
  return null;
}

/**
 * Pick a fresh line and update Munna's comment for this workflow on the PR, or create one.
 * Returns { action: 'created' | 'updated', line }.
 */
async function upsertComment({ github, context, core, issueNumber, run, random, login }) {
  const { owner, repo } = context.repo;
  const comments = await github.paginate(github.rest.issues.listComments, {
    owner,
    repo,
    issue_number: issueNumber,
    per_page: 100,
  });
  // Lines used by Munna under either identity count; only our own comment can be edited.
  const mine = comments.filter((c) => isMunnaComment(c, [login, ACTIONS_LOGIN]));
  const marker = commentMarker(run);
  const existing = mine.find((c) => c.user.login === login && c.body.includes(marker));
  const used = new Set(mine.map((c) => lineOf(c.body)).filter(Boolean));
  const line = pickLine({ used, current: existing ? lineOf(existing.body) : '', random });
  const body = buildComment({ run, line, laughs: pickLaughs(random) });
  if (existing) {
    await github.rest.issues.updateComment({ owner, repo, comment_id: existing.id, body });
    core.info(`Munna Reviewer: updated comment ${existing.id} on PR #${issueNumber}.`);
    return { action: 'updated', line };
  }
  await github.rest.issues.createComment({ owner, repo, issue_number: issueNumber, body });
  core.info(`Munna Reviewer: commented on PR #${issueNumber}.`);
  return { action: 'created', line };
}

/** Entry point for actions/github-script. */
async function munnaReviewer({
  github,
  context,
  core,
  random,
  appSlug = process.env.MUNNA_APP_SLUG,
}) {
  const run = context.payload && context.payload.workflow_run;
  if (!run) {
    core.info('Munna Reviewer: not a workflow_run event; nothing to do.');
    return;
  }
  if (run.event !== 'pull_request' || run.conclusion !== 'failure') {
    core.info(`Munna Reviewer: ${run.event} run concluded ${run.conclusion}; nothing to do.`);
    return;
  }
  const fullName = repoFullName(context);
  if (!run.head_repository || run.head_repository.full_name !== fullName) {
    core.info('Munna Reviewer: the run comes from a fork; forks are ignored.');
    return;
  }
  const pr = await findPullRequest({ github, context, core, run });
  if (!pr) return;
  const login = botLogin(appSlug);
  core.info(`Munna Reviewer: posting as ${login}.`);
  await upsertComment({ github, context, core, issueNumber: pr.number, run, random, login });
}

module.exports = munnaReviewer;
Object.assign(module.exports, {
  BOT_NAME,
  LEGACY_PREFIX,
  LAUGHS,
  LINES,
  MAX_LAUGHS,
  buildComment,
  botLogin,
  commentMarker,
  findPullRequest,
  isMunnaComment,
  lineOf,
  pickLaughs,
  pickLine,
  rejectPullRequest,
  upsertComment,
});
