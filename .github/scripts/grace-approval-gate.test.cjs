'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { validate, parseCommand, makeGithubGet, constants: C, NOT_MERGED } =
  require('./grace-approval-gate.cjs');

const H = 'a'.repeat(40), B = 'b'.repeat(40), X = 'c'.repeat(40);
const NOW = Date.parse('2026-12-24T00:10:00Z');
const BODY = '/grace-maintainer validate repo=jlee-ax/codex-memory-agent pr=7 head='
  + H + ' base=' + B + ' method=squash';
const stamp = '2026-12-24T00:00:00Z';
function fixture() {
  const owner = { id: C.OWNER_ID, login: 'jlee-ax' };
  const env = { GITHUB_EVENT_NAME: 'issue_comment', GITHUB_RUN_ATTEMPT: '1',
    GITHUB_REPOSITORY: 'jlee-ax/codex-memory-agent', GITHUB_REPOSITORY_ID: String(C.REPO_ID),
    GITHUB_REF: 'refs/heads/main', GITHUB_ACTOR_ID: String(C.OWNER_ID),
    GITHUB_ACTOR: 'jlee-ax', GITHUB_SHA: B };
  const repo = { id: C.REPO_ID, full_name: env.GITHUB_REPOSITORY, owner, default_branch: 'main' };
  const comment = { id: 42, created_at: stamp, updated_at: stamp, body: BODY,
    user: owner, author_association: 'OWNER',
    issue_url: 'https://api.github.com' + C.ROOT + '/issues/7' };
  const event = { action: 'created', sender: { ...owner }, repository: repo, comment,
    issue: { number: 7, state: 'open', pull_request: { url: 'ignored' } } };
  const head = { ref: 'fix/actual-bug', sha: H, repo: { id: C.REPO_ID } };
  const base = { ref: 'main', sha: B, repo: { id: C.REPO_ID } };
  const pr = { id: 77, number: 7, state: 'open', draft: false, merged: false,
    head, base, changed_files: 2 };
  const run = { id: 100, workflow_id: C.CI_ID, run_number: 10, run_attempt: 1,
    repository: { id: C.REPO_ID }, head_repository: { id: C.REPO_ID }, path: C.CI_PATH,
    head_sha: H, event: 'pull_request', status: 'completed', conclusion: 'success',
    pull_requests: [{ number: 7, id: 77, head, base }] };
  const jobs = C.JOBS.map(name => ({ name, head_sha: H, run_id: run.id, run_attempt: 1,
    status: 'completed', conclusion: 'success',
    steps: C.STEPS.map(name => ({ name, status: 'completed', conclusion: 'success' })) }));
  const f = {
    env, event, pr: structuredClone(pr), comment: structuredClone(comment),
    branch: { name: 'main', commit: { sha: B } },
    commit: { sha: H, parents: [{ sha: B }] },
    files: [{ filename: 'src/actual.py', status: 'modified' },
      { filename: 'tests/test_actual.py', status: 'added' }],
    comparison: { base_commit: { sha: B }, merge_base_commit: { sha: B },
      status: 'ahead', ahead_by: 1, behind_by: 0, total_commits: 1, commits: [{ sha: H }] },
    ciBase: { type: 'file', sha: C.CI_BLOB },
    ciHead: { type: 'file', sha: C.CI_BLOB },
    runs: { total_count: 1, workflow_runs: [structuredClone(run)] },
    jobs: { total_count: jobs.length, jobs }, calls: [], clock: NOW,
  };
  f.get = async path => {
    f.calls.push(path);
    const p = path.slice(C.ROOT.length);
    assert.ok(path.startsWith(C.ROOT + '/'));
    switch (p) {
      case '/issues/comments/42': return structuredClone(f.comment);
      case '/pulls/7': return structuredClone(f.pr);
      case '/branches/main': return structuredClone(f.branch);
      case '/git/commits/' + H: return structuredClone(f.commit);
      case '/compare/' + B + '...' + H + '?per_page=100&page=1':
        return structuredClone({ ...f.comparison, files: f.files });
      case '/contents/' + C.CI_PATH + '?ref=' + B: return structuredClone(f.ciBase);
      case '/contents/' + C.CI_PATH + '?ref=' + H: return structuredClone(f.ciHead);
      case '/actions/runs?event=pull_request&head_sha=' + H + '&per_page=100':
        return structuredClone(f.runs);
      case '/actions/runs/100/attempts/1/jobs?per_page=100': return structuredClone(f.jobs);
      default: throw Error('unexpected API read');
    }
  };
  return f;
}
const run = f => validate({ env: f.env, event: f.event, get: f.get, now: () => f.clock });

test('accepts only exact syntax and returns validation receipt, never merger', async () => {
  assert.deepEqual(parseCommand(BODY), { pr: 7, head: H, base: B, method: 'squash' });
  const f = fixture(), result = await run(f);
  assert.equal(result.result, NOT_MERGED);
  assert.equal(result.mergeEnabled, false);
  assert.deepEqual(result.jobs, C.JOBS);
  assert.equal(f.calls.filter(p => p.endsWith('/issues/comments/42')).length, 2);
  assert.equal(f.calls.filter(p => p.endsWith('/branches/main')).length, 2);
  assert.equal(f.calls.filter(p => p.endsWith('/pulls/7')).length, 2);
  assert.equal(f.calls.length, 13);
  assert.ok(f.calls.includes(C.ROOT + '/compare/' + B + '...' + H + '?per_page=100&page=1'));
  assert.ok(f.calls.every(path => !path.includes('/pulls/7/files')));
});

const invalid = [
  ['edited event', f => f.event.action = 'edited', 'EVENT_INVALID_OR_RERUN'],
  ['rerun', f => f.env.GITHUB_RUN_ATTEMPT = '2', 'EVENT_INVALID_OR_RERUN'],
  ['non-comment trigger', f => f.env.GITHUB_EVENT_NAME = 'push', 'EVENT_INVALID_OR_RERUN'],
  ['wrong repository ID', f => f.env.GITHUB_REPOSITORY_ID = '12', 'REPOSITORY_MISMATCH'],
  ['wrong payload repository name', f => f.event.repository.full_name = 'elsewhere/repo', 'REPOSITORY_MISMATCH'],
  ['wrong owner', f => f.event.repository.owner.id = 9, 'REPOSITORY_MISMATCH'],
  ['wrong ref', f => f.env.GITHUB_REF = 'refs/heads/topic', 'REPOSITORY_MISMATCH'],
  ['secondary account', f => f.env.GITHUB_ACTOR_ID = '39295904', 'NOT_OWNER'],
  ['forged sender ID', f => f.event.sender.id = 9, 'NOT_OWNER'],
  ['not PR', f => delete f.event.issue.pull_request, 'NOT_OPEN_PR_EVENT'],
  ['closed issue event', f => f.event.issue.state = 'closed', 'NOT_OPEN_PR_EVENT'],
  ['extra newline', f => f.event.comment.body += '\n', 'COMMAND_INVALID'],
  ['extra suffix or shell syntax', f => f.event.comment.body += '; env', 'COMMAND_INVALID'],
  ['merge rather than validate', f => f.event.comment.body = BODY.replace('validate', 'merge'), 'COMMAND_INVALID'],
  ['short hash', f => f.event.comment.body = BODY.replace(H, H.slice(1)), 'COMMAND_INVALID'],
  ['uppercase hash', f => f.event.comment.body = BODY.replace(H, H.toUpperCase()), 'COMMAND_INVALID'],
  ['wrong repo name in command', f => f.event.comment.body = BODY.replace('codex-memory-agent', 'elsewhere'), 'COMMAND_INVALID'],
  ['other merge method', f => f.event.comment.body = BODY.replace('squash', 'merge'), 'COMMAND_INVALID'],
  ['wrong issue number', f => f.event.issue.number = 8, 'APPROVAL_TUPLE_MISMATCH'],
  ['stale workflow SHA', f => f.env.GITHUB_SHA = X, 'APPROVAL_TUPLE_MISMATCH'],
  ['wrong issue URL', f => f.event.comment.issue_url += '0', 'COMMENT_IDENTITY_MISMATCH'],
  ['comment not owner-associated', f => f.event.comment.author_association = 'COLLABORATOR', 'COMMENT_IDENTITY_MISMATCH'],
  ['edited original', f => f.event.comment.updated_at = '2026-12-24T00:01:00Z', 'COMMENT_EDITED'],
  ['expired comment', f => f.clock += C.TTL_MS, 'COMMENT_EXPIRED_OR_INVALID_TIME'],
  ['future comment', f => f.clock -= C.TTL_MS, 'COMMENT_EXPIRED_OR_INVALID_TIME'],
  ['deleted comment', f => f.comment = null, 'COMMENT_IDENTITY_MISMATCH'],
  ['current comment body edited', f => f.comment.body += 'x', 'COMMENT_CHANGED'],
  ['current comment timestamp edited', f => f.comment.updated_at = '2026-12-24T00:02:00Z', 'COMMENT_CHANGED'],
  ['draft PR', f => f.pr.draft = true, 'PR_STATE_OR_SHA_MISMATCH'],
  ['merged PR', f => f.pr.merged = true, 'PR_STATE_OR_SHA_MISMATCH'],
  ['closed PR', f => f.pr.state = 'closed', 'PR_STATE_OR_SHA_MISMATCH'],
  ['fork PR', f => f.pr.head.repo.id = 12, 'PR_STATE_OR_SHA_MISMATCH'],
  ['base SHA mismatch', f => f.pr.base.sha = X, 'PR_STATE_OR_SHA_MISMATCH'],
  ['head SHA mismatch', f => f.pr.head.sha = X, 'PR_STATE_OR_SHA_MISMATCH'],
  ['base branch mismatch', f => f.pr.base.ref = 'release', 'PR_STATE_OR_SHA_MISMATCH'],
  ['main concurrently moved', f => f.branch.commit.sha = X, 'BRANCH_SHA_MISMATCH'],
  ['head has multiple parents', f => f.commit.parents.push({ sha: X }), 'HEAD_NOT_SINGLE_COMMIT_ON_BASE'],
  ['head parent mismatch', f => f.commit.parents[0].sha = X, 'HEAD_NOT_SINGLE_COMMIT_ON_BASE'],
  ['wrong comparison base', f => f.comparison.base_commit.sha = X, 'COMPARISON_TUPLE_MISMATCH'],
  ['wrong comparison merge base', f => f.comparison.merge_base_commit.sha = X, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison not ahead', f => f.comparison.status = 'diverged', 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison multiple ahead', f => f.comparison.ahead_by = 2, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison behind', f => f.comparison.behind_by = 1, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison total commits wrong', f => f.comparison.total_commits = 2, 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison commits incomplete', f => f.comparison.commits = [], 'COMPARISON_TUPLE_MISMATCH'],
  ['comparison head wrong', f => f.comparison.commits[0].sha = X, 'COMPARISON_TUPLE_MISMATCH'],
  ['incomplete changed files', f => f.files.pop(), 'CHANGED_FILES_INCOMPLETE'],
  ['workflow file modified', f => f.files[0].filename = '.github/workflows/ci.yml', 'PROTECTED_PATH_CHANGED'],
  ['workflow renamed away', f => Object.assign(f.files[0], { status: 'renamed', previous_filename: '.github/workflows/ci.yml' }), 'PROTECTED_PATH_CHANGED'],
  ['controller docs modified', f => f.files[0].filename = 'docs/grace-maintainer-gate.md', 'PROTECTED_PATH_CHANGED'],
  ['CI blob changed on head', f => f.ciHead.sha = X, 'CI_DEFINITION_CHANGED'],
  ['CI blob changed on base', f => f.ciBase.sha = X, 'CI_DEFINITION_CHANGED'],
  ['CI list truncated', f => f.runs.total_count = 101, 'CI_LIST_INCOMPLETE'],
  ['CI absent', f => f.runs = { total_count: 0, workflow_runs: [] }, 'CI_MISSING'],
  ['wrong CI workflow', f => f.runs.workflow_runs[0].workflow_id = 999, 'CI_MISSING'],
  ['CI pending', f => f.runs.workflow_runs[0].status = 'in_progress', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI neutral', f => f.runs.workflow_runs[0].conclusion = 'neutral', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI skipped', f => f.runs.workflow_runs[0].conclusion = 'skipped', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI wrong repo', f => f.runs.workflow_runs[0].head_repository.id = 99, 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI wrong path', f => f.runs.workflow_runs[0].path = '.github/workflows/evil.yml', 'CI_LATEST_NOT_SUCCESSFUL'],
  ['CI wrong PR tuple', f => f.runs.workflow_runs[0].pull_requests[0].number = 8, 'CI_TUPLE_MISMATCH'],
  ['CI wrong base tuple', f => f.runs.workflow_runs[0].pull_requests[0].base.sha = X, 'CI_TUPLE_MISMATCH'],
  ['CI no PR tuple', f => f.runs.workflow_runs[0].pull_requests = [], 'CI_PR_AMBIGUOUS'],
  ['latest run fails after old success', f => {
    f.runs.workflow_runs.push({ ...f.runs.workflow_runs[0], id: 101, run_number: 11, conclusion: 'failure' });
    f.runs.total_count = 2;
  }, 'CI_LATEST_NOT_SUCCESSFUL'],
  ['matrix missing 3.14', f => f.jobs.jobs.pop(), 'CI_MATRIX_INCOMPLETE'],
  ['matrix duplicate', f => f.jobs.jobs[2].name = f.jobs.jobs[1].name, 'CI_MATRIX_AMBIGUOUS'],
  ['matrix attempt mismatched', f => f.jobs.jobs[0].run_attempt = 2, 'CI_JOB_NOT_SUCCESSFUL'],
  ['matrix job skipped', f => f.jobs.jobs[0].conclusion = 'skipped', 'CI_JOB_NOT_SUCCESSFUL'],
  ['pytest skipped', f => f.jobs.jobs[0].steps[2].conclusion = 'skipped', 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
  ['build missing', f => f.jobs.jobs[0].steps.pop(), 'CI_REQUIRED_STEP_NOT_SUCCESSFUL'],
];
for (const [name, mutate, expected] of invalid) {
  test('reject: ' + name, async () => {
    const f = fixture();
    mutate(f);
    await assert.rejects(run(f), { message: expected });
    assert.ok(f.calls.every(p => p.startsWith(C.ROOT + '/')));
  });
}

for (const [name, suffix, mutate, code] of [
  ['comment edited late', '/issues/comments/42', f => f.comment.body += '!', 'COMMENT_CHANGED'],
  ['base moves late', '/branches/main', f => f.branch.commit.sha = X, 'BRANCH_SHA_MISMATCH'],
  ['PR updated late', '/pulls/7', f => f.pr.head.sha = X, 'PR_STATE_OR_SHA_MISMATCH'],
  ['CI rerun starts late', '/actions/runs?event=pull_request&head_sha=' + H + '&per_page=100',
    f => f.runs.workflow_runs[0].run_attempt++, 'CI_CHANGED_DURING_VALIDATION'],
]) {
  test('last read catches: ' + name, async () => {
    const f = fixture(), get = f.get;
    let reads = 0;
    f.get = async path => {
      if (path.endsWith(suffix) && ++reads === 2) mutate(f);
      return get(path);
    };
    await assert.rejects(run(f), { message: code });
  });
}

test('API adapter only performs GET against fixed HTTPS host with read token; no redirects', async () => {
  const calls = [];
  const get = makeGithubGet('mock-read-token', async (url, options) => {
    calls.push({ url, options });
    return { ok: true, json: async () => ({ result: 'mock' }) };
  });
  assert.deepEqual(await get(C.ROOT + '/pulls/7'), { result: 'mock' });
  assert.equal(calls[0].url, 'https://api.github.com' + C.ROOT + '/pulls/7');
  assert.equal(calls[0].options.method, 'GET');
  assert.equal(calls[0].options.redirect, 'error');
  await assert.rejects(get('/repos/any/other/pulls/7'), { message: 'API_PATH_INVALID' });
  await assert.rejects(get(C.ROOT + '/../../other'), { message: 'API_PATH_INVALID' });
  await assert.rejects(get(C.ROOT + '/compare/' + B + '...' + H + '?per_page=100&page=2'), { message: 'API_PATH_INVALID' });
  await assert.rejects(get(C.ROOT + '/compare/../../other'), { message: 'API_PATH_INVALID' });
  await get(C.ROOT + '/compare/' + B + '...' + H + '?per_page=100&page=1');
  assert.equal(calls.length, 2);
  assert.equal(calls[1].options.method, 'GET');
});
test('API error fails closed instead of printing the response', async () => {
  const get = makeGithubGet('mock-read-token', async () => ({
    ok: false, json: async () => { throw Error('must not read error body'); },
  }));
  await assert.rejects(get(C.ROOT + '/pulls/7'), { message: 'API_READ_FAILED' });
});

// The controller's wiring is part of the security boundary. Exact audited
// snapshots deliberately require a corresponding review if either workflow
// changes. Also parse and exercise the loader using local command stubs only.
const fs = require('node:fs');
const { spawnSync } = require('node:child_process');

test('validator workflow is pinned to the audited read-only owner event and immutable loader', () => {
  const actual = fs.readFileSync('.github/workflows/grace-approval-validator.yml', 'utf8');
  const expected = "name: Grace maintainer evidence validator\non:\n  issue_comment:\n    types: [created]\n\npermissions:\n  contents: read\n  pull-requests: read\n  issues: read\n  actions: read\n\njobs:\n  validate:\n    # Fast reject before allocating a runner. Full parsing happens in the trusted script.\n    if: >-\n      github.repository_id == '1428589405' &&\n      github.event.repository.owner.id == 298689536 &&\n      github.event.sender.id == 298689536 &&\n      github.run_attempt == '1' &&\n      github.event.issue.pull_request &&\n      startsWith(github.event.comment.body, '/grace-maintainer validate ')\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - name: Validate exact PR evidence (never merge)\n        env:\n          GH_TOKEN: ${{ github.token }}\n        shell: bash\n        run: |\n          set -euo pipefail\n          [[ \"$GITHUB_SHA\" =~ ^[a-f0-9]{40}$ ]]\n          [[ \"$GITHUB_REF\" == refs/heads/main ]]\n          [[ \"$GITHUB_REPOSITORY\" == jlee-ax/codex-memory-agent ]]\n          script=$(mktemp --suffix=.cjs)\n          trap 'rm -f -- \"$script\"' EXIT\n          curl --fail --silent --show-error --max-time 30 \\\n            --header \"Authorization: Bearer $GH_TOKEN\" \\\n            --header \"Accept: application/vnd.github.raw+json\" \\\n            --header \"X-GitHub-Api-Version: 2022-11-28\" \\\n            --output \"$script\" \\\n            \"https://api.github.com/repos/jlee-ax/codex-memory-agent/contents/.github/scripts/grace-approval-gate.cjs?ref=$GITHUB_SHA\"\n          # The loader retrieves only the validator at the event's trusted default-branch commit.\n          node \"$script\"\n";
  assert.equal(actual, expected, 'Workflow wiring changed; review the full trust boundary');
});

test('unprivileged tests workflow is pinned to the audited read-only checkout and test command', () => {
  const actual = fs.readFileSync('.github/workflows/grace-approval-validator-tests.yml', 'utf8');
  const expected = "name: Grace maintainer validator tests\non:\n  pull_request:\n  push:\n    branches: [main]\n\npermissions:\n  contents: read\n\njobs:\n  test-validator:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2\n        with:\n          persist-credentials: false\n      - run: node --version && node --test .github/scripts/grace-approval-gate.test.cjs\n";
  assert.equal(actual, expected, 'Test workflow wiring changed; review permissions and checkout');
});

function loaderScript() {
  const workflow = fs.readFileSync('.github/workflows/grace-approval-validator.yml', 'utf8');
  const lines = workflow.split('\n');
  const start = lines.indexOf('        run: |');
  assert.ok(start >= 0);
  const block = [];
  for (const line of lines.slice(start + 1)) {
    if (line.length && !line.startsWith('          ')) break;
    block.push(line.slice(10));
  }
  return block.join('\n');
}

test('immutable loader is syntactically valid bash', () => {
  const result = spawnSync('bash', ['-n'], { input: loaderScript(), encoding: 'utf8' });
  assert.equal(result.status, 0, result.stderr);
});

function exerciseLoader(overrides = {}) {
  // Override curl and node in the same shell, never call the network or run
  // downloaded code. Keep the child environment minimal and credential-free.
  const stub = `
curl() {
  [[ "$#" == 14 ]] || return 91
  [[ "$1 $2 $3 $4 $5" == "--fail --silent --show-error --max-time 30" ]] || return 92
  [[ "$6" == --header && "$7" == "Authorization: Bearer fixture-read-token" ]] || return 93
  [[ "$8" == --header && "$9" == "Accept: application/vnd.github.raw+json" ]] || return 94
  [[ "\${10}" == --header && "\${11}" == "X-GitHub-Api-Version: 2022-11-28" ]] || return 95
  [[ "\${12}" == --output && "\${14}" == "https://api.github.com/repos/jlee-ax/codex-memory-agent/contents/.github/scripts/grace-approval-gate.cjs?ref=$GITHUB_SHA" ]] || return 96
  printf 'mock validator' > "\${13}"
  printf 'GET_IMMUTABLE_LOADER\n'
}
node() {
  [[ "$#" == 1 && "$(cat -- "$1")" == "mock validator" ]] || return 97
  printf 'EXECUTE_TRUSTED_LOADER\n'
}
`;
  return spawnSync('bash', ['--noprofile', '--norc'], {
    env: { PATH: process.env.PATH, GITHUB_SHA: B, GITHUB_REF: 'refs/heads/main',
      GITHUB_REPOSITORY: 'jlee-ax/codex-memory-agent', GH_TOKEN: 'fixture-read-token',
      ...overrides },
    input: stub + loaderScript(), encoding: 'utf8', timeout: 5000,
  });
}

test('loader passes only audited immutable URL and read-only fixture token to local curl stub', () => {
  const result = exerciseLoader();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, 'GET_IMMUTABLE_LOADER\nEXECUTE_TRUSTED_LOADER\n');
});

for (const [name, overrides] of [
  ['non-default ref', { GITHUB_REF: 'refs/pull/7/merge' }],
  ['wrong repository', { GITHUB_REPOSITORY: 'other/repo' }],
  ['malformed SHA', { GITHUB_SHA: B + '/evil' }],
]) {
  test('loader rejects ' + name + ' before any API read', () => {
    const result = exerciseLoader(overrides);
    assert.notEqual(result.status, 0);
    assert.equal(result.stdout, '');
  });
}
