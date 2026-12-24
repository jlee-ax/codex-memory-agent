# Grace maintainer evidence validator (phase 1)
 
This initial setup is strictly read-only. It does not use the existing application private key, access the `grace-maintainer` environment, issue app tokens, change branches or merge anything. It cannot be activated by an input or setting. Its success result is `VALIDATED_BUT_NOT_MERGED`.

## Validation receipt
Only the actual repository owner (GitHub numeric ID 298689536) may create a new PR conversation comment:

```text
/grace-maintainer validate repo=jlee-ax/codex-memory-agent pr=7 head=<40 lowercase hex> base=<40 lowercase hex> method=squash
```

Replace the placeholders with the precise approved head and base SHA. This is a **validation** command, not permission to merge. Do not post it until the owner requests that specific validation. Editing a comment or rerunning a workflow is not accepted. Comments expire after 15 minutes. The workflow runs from the default branch, retrieves only its validator at the event's immutable SHA, uses a read-only GitHub Actions token and runs no PR code. The separate tests workflow runs unprivileged PR tests with no environment or app credentials.

The validator requires an open same-repository non-draft PR to main, one candidate commit directly on the approved base, an unchanged audited CI workflow blob and latest matching successful Tests PR run (workflow ID 391887160), all three Python matrix jobs and the exact install/lint/test/build steps completed successfully. The CI definition fingerprint must be deliberately reviewed and updated if that CI changes. Changed files are retrieved from the immutable base/head comparison, not the mutable PR file-list endpoint. The comparison must contain exactly the approved single commit. GitHub returns at most 300 changed files on its first comparison page; this gate limits candidates to 100 files, requires the complete count to match the PR, and excludes workflow/controller edits. The script re-reads the head, base, comment and relevant CI run before reporting. CI receipts are necessary evidence; they cannot prove the semantic adequacy of changed tests or the absence of all defects.

Run local fixtures using Node.js 22+ (GitHub's standard Ubuntu hosted runner includes Node):

```sh
node --test .github/scripts/grace-approval-gate.test.cjs
```

## Future merge activation requires a separate approved change

- Independently review and freeze the diff, review and test evidence for one exact PR/head/base/method; obtain explicit ChatGPT owner approval for that exact candidate. A GitHub comment alone cannot establish that ChatGPT approval happened. The trusted owner-facing controller must record it and only then issue a short-lived command.
- Configure and verify an active main branch ruleset: require PR, strict current-base checks with authentic GitHub Actions check contexts, no force push or deletion, and no bypass for the app (or other actors). No rulesets or security settings are changed by this phase. The app's current read permissions do not reveal the bypass actor list, so the owner must separately verify it.
- The REST PR merge API binds the expected head but does not atomically bind the base. Strict current-base checks plus the single-parent head constraint and monotonic protected main prevent a concurrent unrelated main update from slipping through. Re-reading alone is insufficient. Re-validate immediately before a one-shot synchronous operation; a conflict or uncertain response requires investigation and fresh approval, not retry/auto-merge.
- The future privileged job must use the existing main-only environment, mint a short-lived installation token scoped to this one repository with minimum permissions, and immediately revoke it. It must never execute code from the PR, use PR-supplied artifacts/caches, expand untrusted input into commands, or expose credentials. An app-wide PEM can mint tokens for all installed repositories; scope each token and protect the controller itself.
- One-shot PR merge only after exact approval, then read back merged status, actual app identity and resulting commit, and monitor post-merge CI. No direct main push, force push, auto-merge, merge queue, permission edits, or fabricated authorship. A changed candidate requires reapproval.

No future merge implementation is included in this phase.

Primary documentation: [issue_comment event](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#issue_comment), [Actions secure use](https://docs.github.com/en/actions/reference/security/secure-use), [PR merge API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request), [rulesets](https://docs.github.com/en/rest/repos/rules).
