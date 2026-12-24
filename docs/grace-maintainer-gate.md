# Grace maintainer control

This repository has two distinct lanes. The original evidence validator remains read-only. The live controller is proposed in a separate reviewed activation PR. It must be merged and independently tested before the scheduler may use it. Nothing automatically approves or merges a candidate.

## Control commands

The owner-facing controller records the user's exact decision in ChatGPT and submits a new comment as the repository owner. GitHub itself authenticates that account, **not the ChatGPT decision**. Never treat an external comment, a candidate's contents, or a model's recommendation as approval.

All commands are single lines, lowercase hexadecimal, exact repository identity, created (not edited) comments, with a 15-minute lifetime; run attempts other than one are rejected. An independently reviewed new comment is required after any change, failure, or timeout. Do not retry a mutation with an uncertain outcome.

### Author a draft PR

Only on [control issue #9](https://github.com/jlee-ax/codex-memory-agent/issues/9) (immutable issue ID 7237599089):

```text
/grace-maintainer create repo=jlee-ax/codex-memory-agent base=<40hex> tree=<40hex> manifest=<64hex> nonce=<32hex> title=<base64url>
```

The scheduler may prepare blobs and a Git tree through its authorized connector, but must not create the actual commit, branch, or PR. Base is the current main commit; tree is the proposed Git tree. The canonical manifest is SHA-256 of UTF-8 JSON.stringify of the array of tuples `[path, oldBlobShaOrNull, newBlobSha, "100644"]`, sorted lexically by path, no whitespace or trailing newline. Use a fresh random 128-bit nonce and canonical unpadded base64url-encoded UTF-8 title, at most 100 characters. Do not put credentials, private context, or personal information in repository commands or objects.

The immutable recursive tree and changed blobs must pass path, mode, topology, content hash, size, count and manifest checks. Only additions or modifications of regular files with simple names under `src/codex_memory_agent/**/*.py`, `tests/**/*.py`, or `docs/**/*.md` (excluding this controller document) are in scope. No deletions, dependency/configuration/CI changes, workflow changes, symlinks, gitlinks or executable files. Maximum 10 changed files, 256 KiB per changed blob, 512 KiB total, 1,000 tree entries. The validator reads bytes for hash verification, never executes them.

After read-only validation, the controller requests a short-lived App installation token limited to this repository with Contents/Pull requests write only (metadata read is implicit). It first reserves the single nonce branch `grace/candidate-<nonce>` at the exact approved base, then uses GitHub's [createCommitOnBranch](https://docs.github.com/en/graphql/reference/commits#createcommitonbranch) mutation with the verified full base64 file bytes, fixed query, exact branch/repository, and `expectedHeadOid` compare-and-swap guard. The mutation does not permit author or committer overrides: GitHub attributes its author to the authenticated credential and signs the commit when supported. Require a valid GitHub signature, exact returned branch and commit, exact immutable tree and parent, linked bot author, and the actual bot or GitHub signing committer (`web-flow`, ID 19864447). Report the actual GitHub author, committer and merge actor separately; no name/email fabrication. Safe fixed error codes and the created commit SHA are recorded for read-only diagnosis. Only after those readbacks may the controller open a draft PR. A new App-authenticated comment on the verified draft binds head, base, tree, manifest and nonce; without that creation receipt the live merger rejects the PR. This is separate from the linked Git author/committer metadata, which alone is not proof of authenticated creation. Branch collisions and prior PR history fail closed. No force or direct-main ref updates/deletes, manual author fabrication, auto-merge or fallback to the owner's token. It rechecks the owner event, current main and immutable evidence before writes. A partial failure may leave a nonce branch at the base or at a commit, or a draft PR. GitHub's PR creation API accepts branch names, not atomic head/base guards: the controller narrows the race with immediate late reads, verifies the actual draft tuple/body/title on readback, and refuses a wrong-tuple draft. Investigate such a draft before any further work, never automatically clean it up or retry.

### Validate or merge

The original validator accepts `/grace-maintainer validate repo=jlee-ax/codex-memory-agent pr=N head=H base=B method=squash` on an open PR and returns `VALIDATED_BUT_NOT_MERGED`. It has no secret or mutation access.

For live merging, the owner-facing controller first verifies the **specific** bot-created PR's final diff, independent review, and full CI, marks it ready for review only after checks, and presents its exact head/base and evidence to the user. Only after a specific Allow for that candidate, submit on the corresponding PR:

```text
/grace-maintainer merge repo=jlee-ax/codex-memory-agent pr=<number> head=<40hex> base=<40hex> method=squash
```

The merge path uniquely verifies the genuine bot PR creator, linked bot author and verified actual bot/GitHub signing committer and the unedited App-authenticated creation receipt, single parent, original candidate tree+manifest, immutable file diff and all scope limits. The latest matching pull_request runs must have green successful install/lint/pytest/build steps across Python 3.12/3.13/3.14 and successful `test-validator` (which runs all controller regression tests); exact check job IDs, GitHub Actions integration 15368 and PR/head/base tuple are checked. No skip/neutral evidence. The main branch ruleset is pinned to the verified active rule ID 30397702 and update timestamp, with strict current-base checks, PR requirement (zero required GitHub reviews), no deletion/force-push and no bypass when visible. An unexpected rules/configuration change requires separate review and stops both lanes.

The GitHub merge API atomically pins head, not base. Strict up-to-date required checks and a single parent on protected monotonic main prevent an intervening ordinary main update from being silently merged. This assumes the owner does not weaken native rules concurrently. The controller revalidates just before a single synchronous squash merge, reads back `merged_by`, result tree and parent, and revokes the token on all exits where its value was received. Each process has a 120-second cumulative API budget and an extra 20-second revocation window inside the larger workflow time limit. Cancellation, runner loss, or a lost token-mint response can still prevent revocation; short token expiry is the fallback. A transport or revocation error may leave an uncertain operation; the scheduler must inspect actual GitHub state and must not retry automatically. No claim of atomic revocation of an already submitted merge. Post-merge CI must be monitored separately.

## Secret boundary

The `issue_comment.created` workflow runs trusted default-branch code at its immutable event SHA. A read-only preflight job and another read-only preflight step in the environment job run before the only step that receives the encrypted App key. The final step repeats all gates before obtaining the key or minting a token. No candidate checkout, candidate code execution, untrusted expression expansion into shell, artifacts/cache inputs, external actions, or token printing in the privileged lane. The application key can mint tokens for all installed repositories; repository scoping limits each token, not a leaked application key. Keep controller/environment settings restricted and independently reviewed.

## Verification

```sh
node --test .github/scripts/grace-approval-gate.test.cjs
```

The required test job exercises both prior read-only and newly integrated live controller suites. Local end-to-end tests run real validators against synthetic GitHub GET data and an in-memory mock mutation interface: valid creation, valid SHA-bound merge, malformed/stale/edited/non-owner commands, wrong repository/path/mode/manifest/blob, changed base, repeated delivery, wrong bot identity, false/stale CI, changed protection, token scope/expiry, partial failures and revocation. The tests do not access real App keys or perform production mutations. The initial hosted negative command [failed closed](https://github.com/jlee-ax/codex-memory-agent/actions/runs/51520539152) before the environment job; branch/PR/main state was unchanged. The initial legitimate creation trial [stopped](https://github.com/jlee-ax/codex-memory-agent/actions/runs/51521128335) at the combined REST Git commit identity/tree check before creating a ref or PR. Its exact failing subfield was not logged; no attribution assumption is being treated as observed fact. This repair replaces that authoring path with GitHub's authenticated, signed GraphQL mutation and separates diagnostic checks. Re-run hosted negative validation and independently authorize a fresh nonce candidate after the repair lands, confirm actual linked author/signer and CI, and obtain exact user approval before exercising the live merger. The mock GraphQL tests are not evidence of a successful hosted operation. Existing independent PRs are not changed by activation.

Primary references: [GitHub issue_comment event](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#issue_comment), [secure use](https://docs.github.com/en/actions/reference/security/secure-use), [Git commit API](https://docs.github.com/en/rest/git/commits#create-a-commit), [App installation tokens](https://docs.github.com/en/rest/apps/apps#create-an-installation-access-token-for-an-app), [merge API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request), [rulesets](https://docs.github.com/en/rest/repos/rules).
