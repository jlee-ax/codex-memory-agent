'use strict';

// Evidence validator only. This module cannot mint tokens or merge PRs.
const fs = require('node:fs');

const REPO = 'jlee-ax/codex-memory-agent';
const REPO_ID = 1428589405;
const OWNER_ID = 298689536;
const ROOT = '/repos/' + REPO;
const CI_ID = 391887160;
const CI_PATH = '.github/workflows/ci.yml';
// Audited CI definition. A deliberate CI change requires separate review.
const CI_BLOB = '39f66c13d109d2d295af7494de9109f8737752f2';
const TTL_MS = 15 * 60 * 1000;
const SHA = /^[a-f0-9]{40}$/;
const JOBS = ['test (3.12)', 'test (3.13)', 'test (3.14)'];
const STEPS = [
  "Run python -m pip install -e '.[dev]'",
  'Run python -m ruff check .',
  'Run python -m pytest -q',
  'Run python -m build',
];
const NOT_MERGED = 'VALIDATED_BUT_NOT_MERGED';
const VALIDATOR_ID = 466416918;
const VALIDATOR_PATH = '.github/workflows/grace-approval-validator-tests.yml';
const VALIDATOR_BLOB = '6b49a4bc3cbf8e5054007ba0518f56f45d415786';
const VALIDATOR_JOBS = ['test-validator'];
const VALIDATOR_STEPS = ['Run node --version && node --test .github/scripts/grace-approval-gate.test.cjs'];

class GateError extends Error {}
function requireEvidence(condition, code) {
  if (!condition) throw new GateError(code);
}

function parseCommand(body, verb = 'validate') {
  requireEvidence(verb === 'validate' || verb === 'merge', 'VERB_INVALID');
  const m = typeof body === 'string' && body.match(
    /^\/grace-maintainer (validate|merge) repo=jlee-ax\/codex-memory-agent pr=([1-9][0-9]{0,9}) head=([a-f0-9]{40}) base=([a-f0-9]{40}) method=squash$/,
  );
  requireEvidence(m && m[0] === body && m[1] === verb, 'COMMAND_INVALID');
  return { pr: Number(m[2]), head: m[3], base: m[4], method: 'squash' };
}

function fresh(comment, now) {
  const stamp = Date.parse(comment.created_at);
  requireEvidence(Number.isFinite(stamp) && stamp <= now && now - stamp <= TTL_MS,
    'COMMENT_EXPIRED_OR_INVALID_TIME');
  requireEvidence(comment.created_at === comment.updated_at, 'COMMENT_EDITED');
}
function checkComment(comment, original, cmd, now) {
  requireEvidence(comment?.id === original.id && Number.isSafeInteger(comment.id)
    && comment.id > 0 && comment.user?.id === OWNER_ID && comment.user.login === 'jlee-ax'
    && comment.author_association === 'OWNER'
    && comment.issue_url === 'https://api.github.com' + ROOT + '/issues/' + cmd.pr,
  'COMMENT_IDENTITY_MISMATCH');
  requireEvidence(comment.body === original.body && comment.created_at === original.created_at
    && comment.updated_at === original.updated_at, 'COMMENT_CHANGED');
  fresh(comment, now);
}

function checkEvent(env, event, now, verb) {
  requireEvidence(env.GITHUB_EVENT_NAME === 'issue_comment' && event?.action === 'created'
    && env.GITHUB_RUN_ATTEMPT === '1', 'EVENT_INVALID_OR_RERUN');
  requireEvidence(env.GITHUB_REPOSITORY === REPO && env.GITHUB_REPOSITORY_ID === String(REPO_ID)
    && event.repository?.id === REPO_ID && event.repository?.full_name === REPO
    && event.repository.owner?.id === OWNER_ID && event.repository.default_branch === 'main'
    && env.GITHUB_REF === 'refs/heads/main', 'REPOSITORY_MISMATCH');
  requireEvidence(env.GITHUB_ACTOR_ID === String(OWNER_ID) && event.sender?.id === OWNER_ID
    && event.sender.login === 'jlee-ax' && env.GITHUB_ACTOR === 'jlee-ax', 'NOT_OWNER');
  requireEvidence(event.issue?.pull_request && event.issue?.state === 'open', 'NOT_OPEN_PR_EVENT');
  const cmd = parseCommand(event.comment?.body, verb);
  requireEvidence(event.issue.number === cmd.pr && SHA.test(env.GITHUB_SHA)
    && env.GITHUB_SHA === cmd.base && cmd.head !== cmd.base, 'APPROVAL_TUPLE_MISMATCH');
  checkComment(event.comment, event.comment, cmd, now);
  return cmd;
}

function checkPR(pr, cmd) {
  requireEvidence(pr?.number === cmd.pr && Number.isSafeInteger(pr.id) && pr.id > 0 && pr.state === 'open' && pr.draft === false
    && pr.merged === false && pr.base?.ref === 'main'
    && pr.base.repo?.id === REPO_ID && pr.head?.repo?.id === REPO_ID
    && typeof pr.head.ref === 'string' && pr.head.ref.length > 0
    && pr.head.ref !== 'main' && pr.head.sha === cmd.head && pr.base.sha === cmd.base,
  'PR_STATE_OR_SHA_MISMATCH');
}
function checkBranch(branch, sha, name) {
  requireEvidence(branch?.name === name && branch.commit?.sha === sha, 'BRANCH_SHA_MISMATCH');
}

function checkChanges(comparison, pr, cmd) {
  // Immutable SHA comparison, not the mutable PR-number files endpoint.
  requireEvidence(comparison?.base_commit?.sha === cmd.base
    && comparison.merge_base_commit?.sha === cmd.base && comparison.status === 'ahead'
    && comparison.ahead_by === 1 && comparison.behind_by === 0
    && comparison.total_commits === 1 && Array.isArray(comparison.commits)
    && comparison.commits.length === 1 && comparison.commits[0].sha === cmd.head,
  'COMPARISON_TUPLE_MISMATCH');
  const files = comparison.files;
  requireEvidence(Array.isArray(files) && Number.isSafeInteger(pr.changed_files)
    && pr.changed_files > 0 && pr.changed_files <= 100
    && files.length === pr.changed_files, 'CHANGED_FILES_INCOMPLETE');
  // Conservative boundary: no workflow/controller/config changes in routine gate.
  const blocked = path => typeof path !== 'string' || !path
    || path === '.github' || path.startsWith('.github/')
    || path === 'docs/grace-maintainer-gate.md';
  for (const file of files) {
    requireEvidence(!blocked(file.filename)
      && (file.status !== 'renamed' || (typeof file.previous_filename === 'string'
      && !blocked(file.previous_filename)))
      && (file.previous_filename === undefined || !blocked(file.previous_filename)),
    'PROTECTED_PATH_CHANGED');
  }
}

function checkCIRun(result, cmd, pr, workflowId = CI_ID, workflowPath = CI_PATH) {
  requireEvidence(Array.isArray(result?.workflow_runs) && Number.isSafeInteger(result.total_count)
    && result.total_count === result.workflow_runs.length && result.total_count <= 100,
  'CI_LIST_INCOMPLETE');
  const runs = result.workflow_runs.filter(r => r.workflow_id === workflowId);
  requireEvidence(runs.length > 0 && runs.every(r => Number.isSafeInteger(r.id)
    && Number.isSafeInteger(r.run_number)), 'CI_MISSING');
  runs.sort((a, b) => b.run_number - a.run_number);
  requireEvidence(runs.length === 1 || runs[0].run_number > runs[1].run_number,
    'CI_RUN_AMBIGUOUS');
  const run = runs[0];
  requireEvidence(run.repository?.id === REPO_ID && run.head_repository?.id === REPO_ID
    && run.path === workflowPath && run.head_sha === cmd.head && run.event === 'pull_request'
    && run.status === 'completed' && run.conclusion === 'success'
    && Number.isSafeInteger(run.run_attempt) && run.run_attempt > 0,
  'CI_LATEST_NOT_SUCCESSFUL');
  requireEvidence(Array.isArray(run.pull_requests) && run.pull_requests.length === 1,
    'CI_PR_AMBIGUOUS');
  const tuple = run.pull_requests[0];
  requireEvidence(tuple.number === cmd.pr && tuple.id === pr.id
    && tuple.head?.repo?.id === REPO_ID && tuple.base?.repo?.id === REPO_ID
    && tuple.head.sha === cmd.head && tuple.base.sha === cmd.base
    && tuple.head.ref === pr.head.ref && tuple.base.ref === 'main', 'CI_TUPLE_MISMATCH');
  return run;
}

function checkCIJobs(result, run, cmd, jobNames = JOBS, steps = STEPS) {
  const selected = [];
  requireEvidence(Array.isArray(result?.jobs) && result.total_count === jobNames.length
    && result.jobs.length === jobNames.length, 'CI_MATRIX_INCOMPLETE');
  for (const name of jobNames) {
    const matches = result.jobs.filter(job => job.name === name);
    requireEvidence(matches.length === 1, 'CI_MATRIX_AMBIGUOUS');
    const job = matches[0];
    requireEvidence(job.head_sha === cmd.head && job.run_id === run.id
      && job.run_attempt === run.run_attempt && job.status === 'completed'
      && job.conclusion === 'success' && Array.isArray(job.steps), 'CI_JOB_NOT_SUCCESSFUL');
    selected.push(job);
    for (const stepName of steps) {
      const matches = job.steps.filter(step => step.name === stepName);
      requireEvidence(matches.length === 1 && matches[0].status === 'completed'
        && matches[0].conclusion === 'success', 'CI_REQUIRED_STEP_NOT_SUCCESSFUL');
    }
  }
  return selected;
}

async function validate({ env, event, get, now = Date.now, verb = 'validate' }) {
  const cmd = checkEvent(env, event, now(), verb);
  const merge = verb === 'merge';
  const mergeChecks = merge ? require('./grace-merge-gate.cjs') : null;
  const read = path => get(ROOT + path);
  const commentPath = '/issues/comments/' + event.comment.id;
  const prPath = '/pulls/' + cmd.pr;
  const readComment = async () => checkComment(await read(commentPath), event.comment, cmd, now());
  await readComment();
  const pr = await read(prPath);
  checkPR(pr, cmd);
  let candidate, creationReceipt;
  if (merge) {
    mergeChecks.checkBotPR(pr);
    candidate = mergeChecks.parseCandidateBody(pr.body, cmd);
  }
  await checkBranch(await read('/branches/main'), cmd.base, 'main');
  const commit = await read('/git/commits/' + cmd.head);
  requireEvidence(commit.sha === cmd.head && Array.isArray(commit.parents)
    && commit.parents.length === 1 && commit.parents[0].sha === cmd.base,
  'HEAD_NOT_SINGLE_COMMIT_ON_BASE');
  const comparison = await read('/compare/' + cmd.base + '...' + cmd.head + '?per_page=100&page=1');
  checkChanges(comparison, pr, cmd);
  if (merge) {
    mergeChecks.checkSafeFiles(comparison.files);
    requireEvidence(commit.tree?.sha === candidate.tree, 'HEAD_CANDIDATE_TREE_MISMATCH');
    mergeChecks.checkBotAuthor(await read('/commits/' + cmd.head), cmd, candidate);
    await mergeChecks.verifyCandidateTreeProof(get, cmd, candidate, comparison.files);
    creationReceipt = await mergeChecks.readCreationReceipt(read, pr, cmd, candidate, event.comment);
    await mergeChecks.checkRules(read);
  }
  for (const sha of [cmd.base, cmd.head]) {
    const ci = await read('/contents/' + CI_PATH + '?ref=' + sha);
    requireEvidence(ci?.type === 'file' && ci.sha === CI_BLOB, 'CI_DEFINITION_CHANGED');
    if (merge) {
      const validator = await read('/contents/' + VALIDATOR_PATH + '?ref=' + sha);
      requireEvidence(validator?.type === 'file' && validator.sha === VALIDATOR_BLOB,
        'VALIDATOR_DEFINITION_CHANGED');
    }
  }
  const runsPath = '/actions/runs?event=pull_request&head_sha=' + cmd.head + '&per_page=100';
  const runs = await read(runsPath);
  const run = checkCIRun(runs, cmd, pr);
  const getJobs = (r, names, steps) => read('/actions/runs/' + r.id + '/attempts/' + r.run_attempt
    + '/jobs?per_page=100').then(result => checkCIJobs(result, r, cmd, names, steps));
  const jobs = await getJobs(run, JOBS, STEPS);
  let validatorRun, checkedJobs;
  if (merge) {
    validatorRun = checkCIRun(runs, cmd, pr, VALIDATOR_ID, VALIDATOR_PATH);
    const validatorJobs = await getJobs(validatorRun, VALIDATOR_JOBS, VALIDATOR_STEPS);
    checkedJobs = [{ run, jobs }, { run: validatorRun, jobs: validatorJobs }];
    await mergeChecks.checkAuthenticChecks(read, cmd, checkedJobs);
  }
  // Re-read all mutable evidence. This is still NOT an atomic merge authorization.
  const lastRuns = await read(runsPath);
  const lastRun = checkCIRun(lastRuns, cmd, pr);
  requireEvidence(lastRun.id === run.id && lastRun.run_attempt === run.run_attempt,
    'CI_CHANGED_DURING_VALIDATION');
  if (merge) {
    const lastValidator = checkCIRun(lastRuns, cmd, pr, VALIDATOR_ID, VALIDATOR_PATH);
    requireEvidence(lastValidator.id === validatorRun.id && lastValidator.run_attempt === validatorRun.run_attempt,
      'VALIDATOR_CHANGED_DURING_VALIDATION');
    await mergeChecks.checkAuthenticChecks(read, cmd, checkedJobs);
    await mergeChecks.checkRules(read);
  }
  const lastPR = await read(prPath);
  checkPR(lastPR, cmd);
  if (merge) {
    mergeChecks.checkBotPR(lastPR);
    requireEvidence(lastPR.body === pr.body, 'PR_CANDIDATE_BODY_CHANGED');
    const lastReceipt = await mergeChecks.readCreationReceipt(read, lastPR, cmd, candidate, event.comment);
    requireEvidence(lastReceipt.id === creationReceipt.id && lastReceipt.body === creationReceipt.body
      && lastReceipt.created_at === creationReceipt.created_at
      && lastReceipt.updated_at === creationReceipt.updated_at, 'CREATION_RECEIPT_CHANGED');
  }
  requireEvidence(lastPR.id === pr.id && lastPR.head.ref === pr.head.ref, 'PR_CHANGED');
  await checkBranch(await read('/branches/main'), cmd.base, 'main');
  await readComment();
  return { result: NOT_MERGED, repo: REPO, pr: cmd.pr, head: cmd.head, base: cmd.base,
    method: cmd.method, ciRunId: run.id, ciRunAttempt: run.run_attempt,
    jobs: merge ? [...JOBS, ...VALIDATOR_JOBS] : JOBS, mergeEnabled: false,
    ...(merge ? { validatorRunId: validatorRun.id, validatorRunAttempt: validatorRun.run_attempt,
      candidateBranch: pr.head.ref, commentId: event.comment.id,
      tree: candidate.tree, manifest: candidate.manifest, creationReceiptId: creationReceipt.id } : {}) };
}

function makeGithubGet(token, request = fetch) {
  requireEvidence(typeof token === 'string' && token.length > 0, 'READ_TOKEN_MISSING');
  return async path => {
    const immutableCompare = typeof path === 'string'
      && /^\/repos\/jlee-ax\/codex-memory-agent\/compare\/[a-f0-9]{40}\.\.\.[a-f0-9]{40}\?per_page=100&page=1$/.test(path)
      && !/[\r\n]/.test(path);
    requireEvidence(typeof path === 'string' && path.startsWith(ROOT + '/')
      && (!path.includes('..') || immutableCompare) && !/[\\\r\n#]/.test(path), 'API_PATH_INVALID');
    const response = await request('https://api.github.com' + path, {
      method: 'GET',
      redirect: 'error',
      headers: {
        Authorization: 'Bearer ' + token,
        Accept: 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
      },
      signal: AbortSignal.timeout(15000),
    });
    requireEvidence(response.ok, 'API_READ_FAILED');
    return response.json();
  };
}

async function main() {
  try {
    const event = JSON.parse(fs.readFileSync(process.env.GITHUB_EVENT_PATH, 'utf8'));
    const result = await validate({ env: process.env, event, get: makeGithubGet(process.env.GH_TOKEN) });
    console.log(JSON.stringify(result));
  } catch (error) {
    // Never emit API body, credentials, comment text, or attacker-controlled stack.
    console.error(error instanceof GateError ? error.message : 'VALIDATION_FAILED');
    process.exitCode = 1;
  }
}

module.exports = { validate, parseCommand, makeGithubGet, GateError, requireEvidence, NOT_MERGED,
  constants: { ROOT, REPO_ID, OWNER_ID, CI_ID, CI_PATH, CI_BLOB, JOBS, STEPS, TTL_MS, VALIDATOR_ID, VALIDATOR_PATH, VALIDATOR_BLOB, VALIDATOR_JOBS, VALIDATOR_STEPS } };
if (require.main === module) main();
