# Contributing to django-ray

Thank you for contributing. The full development, testing, documentation, and release guide is in
[`docs/contributing.md`](docs/contributing.md). The conventions below apply to human contributors and
automated agents alike.

Suspected security vulnerabilities do not belong in public issues or pull requests. Follow
[`SECURITY.md`](SECURITY.md) and use its private reporting channel without publishing reproduction
details, exploit instructions, credentials, or secrets.

## Branches

Create branches from an up-to-date `main`. Use lowercase kebab-case after one of these prefixes:

| Change | Branch | Example |
|---|---|---|
| Feature or enhancement | `feat/` | `feat/issues-25-33-contributor-qol` |
| Bug fix | `fix/` | `fix/ray-job-timeout-race` |
| Documentation only | `docs/` | `docs/worker-mode-selection` |
| Maintenance, tooling, or dependencies | `chore/` | `chore/ruff-upgrade` |
| Test-only change | `test/` | `test/worker-reconnect-coverage` |
| Performance work | `perf/` | `perf/terminal-graph-preparation` |
| CI-only change | `ci/` | `ci/qualification-gate` |

`feat/` is the default for feature work. Repository conventions take precedence over generic tool
defaults, so automated agents must not substitute an unrelated `agent/`, `codex/`, or similar prefix.
Follow an explicit maintainer-requested branch name when one is provided.

## Commits and pull requests

For significant architectural choices, use the repository-only
[ADR template and lifecycle guidance](adrs/README.md). Track decision approval,
implementation evidence, and supersession separately. ADRs are reviewed in GitHub
and are not part of the published documentation site.

Use [Conventional Commits](https://www.conventionalcommits.org/) for commit messages and PR titles:

```text
<type>[optional scope][!]: <imperative summary>
```

Use one of `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, or
`test`. Keep commits focused and use `!` for an intentional breaking change; add a
`BREAKING CHANGE:` footer when the history needs additional migration detail.

For a material change, treat each retained logical commit as the portable, PR-grade change record.
Its body must stand on its own in `git log`, mirrors, archives, changelog tooling, and other systems
without GitHub metadata. Explain the observable behavior and why it is needed. Add important
boundaries, compatibility or rollout impact, and useful repository-local investigation paths when
they materially help a future reader. One large atomic commit is valid; use proportional detail for
small mechanical changes and keep unrelated changes in separate logical commits.

The tracked `.yaga.toml` configuration is the authoritative structural policy. It requires a
Conventional Commit header no longer than 72 characters with a summary of at least 10 characters, a
blank line, and a descriptive body of at least 100 characters excluding footers. Wrap body prose at
72 characters; footers use a 100-character limit. End every retained commit
with a `Validation:` trailer that records exact commands and results or a specific reason validation
was not run. PR titles use the same Conventional Commit header policy but do not require a body or
trailer. Imperative wording and useful historical context remain writing guidance rather than
semantic guesses made by the linter.

A compact commit can look like this:

```text
<type>[optional scope][!]: <imperative summary>

Explain the observable change and why it is needed. Include only the
boundaries, rollout details, or investigation paths that materially help.

Validation: `<command>` passed.
```

Install dependencies and configure the tracked template and local `commit-msg` hook for this
checkout or worktree:

```bash
make install

# If dependencies are already installed:
make configure-git
```

The tracked hook validates the final message with the same YAGA policy used by the local range
check and hosted required check. Compose the message in the configured editor with `git commit`, or
prepare a complete message file and use `git commit --file <path>`. Do not assemble prose with
repeated `-m` flags, which create separate paragraphs, and do not bypass the hook with `--no-verify`.

Examples:

| Change | Commit or PR title |
|---|---|
| Feature | `feat: add runtime environment cache metrics` |
| Bug fix | `fix(worker): preserve completion during timeout cancellation` |
| Documentation | `docs: clarify Ray Job worker selection` |
| Maintenance | `chore(deps): update Ruff` |

A PR should explain the problem and approach, call out migrations or persisted-protocol changes, list
validation results, and link the issue with `Closes #<number>` when appropriate. PR descriptions and
issue trailers are supplemental: they must not be the only place durable commit context exists. Keep
the material facts aligned between the PR and every retained logical commit, but format each surface
independently. PR descriptions use natural Markdown rather than 72-column hard wrapping. Use as many
logical commits as the change needs; one large atomic commit is valid, while unrelated cleanup belongs
in a separate change.

The required `Commit Messages` GitHub Actions check validates the PR title, the full message of
every commit, and the PR description (`.yaga/description-policy.toml`) for ordinary pull requests.
Trusted same-repository Dependabot pull requests keep the required check but are excluded from title,
commit-message, and PR-description linting; the workflow still fetches and verifies their exact event
head, and the separate required `CI Gate` validates their complete change.
`CI Gate` fails unless lint, docs, typing, supported-Python tests, PostgreSQL, live-cluster faults,
testproject, the tracked Docker Compose smoke, minimum/latest dependencies, and package build all
succeed. For ordinary pull requests, the hosted commit check runs the same authoritative `.yaga.toml`
configuration as the tracked local hook and `make commit-check`.

## Rebase auto-merge

The repository uses pull requests for every change, but merges should preserve the descriptive commits
inside the PR. Do not squash a PR. After CI is green, enable auto-merge with the rebase method:

```bash
gh pr merge --auto --rebase <PR-number>
```

Auto-merge waits for `Commit Messages`, `CI Gate`, `Qualification Gate`, one approving review
(dismissed on new pushes), and resolved review threads. On owner-authored same-repository pull requests,
`Pull Request Review Verdict` (`github-actions[bot]`) submits that approving review once the `.yaga/agent-review-policy.toml`
`codex` lens passes on the current head; on trusted `dependabot[bot]` pull requests, the maintainer
approves after CI succeeds. The rebase method preserves each descriptive
commit on `main`. The `Commit Messages` workflow validates ordinary PR titles and commit messages from
a base-branch checkout with read-only repository permission. Its Dependabot exclusion still verifies
the exact event head and is limited by trusted `pull_request_target` event metadata to the bot's
same-repository branch namespace.
Native `CI Gate` runs with `always()` and rejects failed, cancelled, timed-out, or skipped blocking
jobs, including a package build skipped after an upstream failure.

Native Compiled Graph validation is not run on public GitHub-hosted runners; use the guarded local
KubeRay pilot when issue #102 requires that evidence. Coverage-debt review and benchmark workflows,
post-merge/manual documentation builds, and tag/manual release workflows remain outside the PR merge
gate. PR-facing equivalents that protect correctness live in the blocking CI workflow; Codecov
upload is advisory within the otherwise blocking Python 3.12 job.

Native shutdown sampling is diagnostic and does not replace CI Gate. The bounded
`Native Shutdown Investigation` workflow runs for its affected PR paths or manual dispatch;
its failure remains visible, and a successful sample does not establish a crash repair.
Review its evidence when investigating issue #557 before release acceptance.
Native exit controls are manual diagnostics and do not replace CI Gate. The
same workflow offers historical/current source comparisons for issue #707;
Real Ray stress sampling is a manual diagnostic and does not replace CI Gate.
See the native pytest exit investigation guide in `docs/contributing.md`.

Automated pull-request review verdicts publish GitHub review states without replacing CI Gate.
The `Pull Request Review Verdict` and `Pull Request Review Wake` workflows evaluate the trusted
`.yaga/agent-review-policy.toml` (`codex` lens) against default-branch code and submit an
approving or change-requesting GitHub review without checking out untrusted pull-request code.
Before every publisher path, `scripts/check_pr_review_admission.py` fetches current PR metadata and
admits only repository owner user ID `15094983` with a head branch in the same repository. Other
PRs receive a bounded hold summary and no automated review. A bot comment that wakes the workflow
does not authorize approval. External PRs need maintainer review; agents must obtain the current
user's explicit authorization for the specific PR and current head before workflow approval,
formal approval, auto-merge or merge, as required by `AGENTS.md`. Bulk maintenance instructions do
not grant that authorization. This publisher safeguard does not prevent contributors opening PRs
or replace the existing required checks and review rules.

The trusted publisher also posts one bounded YAGA triage comment using
`.github/pr-triage-policy.toml`. It reports sensitive paths and exact tree matches among five recent
closed PRs, classifies author/source identity, and holds external changes without an explicit
maintainer acknowledgment of the current head, base and policy. Findings are review evidence, not
claims about intent. A hold fails the triage step and prevents automatic review publication. The
owner-only publisher guard still applies after acknowledgment. Triage comments do not approve
workflow execution, revoke existing reviews, supply a required current-head merge status or grant
an agent permission to merge. Both trusted triage/review and repository-wide YAGA quality
checks are pinned to the same released YAGA 0.7.2 version.

Path-selected deployed evidence is reviewed under the affected-gate policy. The public
`Transaction Qualification` workflow runs the installed-wheel PostgreSQL fixture for relevant
changes. Its passing current-source result is required when the enqueue-only gate row applies,
in addition to `CI Gate` and `Commit Messages`; it is not a repository-wide required status.

Before every push and again before enabling auto-merge, fetch and inspect the exact history that the
rebase merge will retain:

```bash
git fetch origin
git log --format=fuller origin/main..HEAD
make commit-check
PR_TITLE='feat: describe the pull request' make commit-title-check
```

For every material commit shown by that log, compare its body with the PR description before pushing
and again before enabling auto-merge. They should agree on observable behavior, important boundaries,
rollout or activation impact, validation, and useful investigation starting points. Semantic parity
does not require copied wording, identical headings, or identical wrapping.

Fold `fixup!`/`squash!` commits, CI repairs, review repairs, formatting-only follow-ups, and other
development iterations into the logical commit they correct. Use an interactive rebase when needed,
then push rewritten branches with `--force-with-lease`. Do not collapse genuinely independent changes:
retain each one as a focused commit with its own descriptive body and `Validation:` trailer. Validate
the final PR title separately before enabling auto-merge.

If an auto-merge PR conflicts with `main`, update the branch from the latest `main`, resolve
conflicts, rerun the affected checks, re-evaluate the full-gate triggers below, and push. Auto-merge
waits for the new head's checks. The merge policy requires `Commit Messages`, `CI Gate`,
`Qualification Gate`, one approving review (with stale reviews dismissed on push and extra approval
for unattributed changes), and resolved review threads, and permits rebase merges only. The active
ruleset has no bypass actors.
Administrator privileges are not a configured exception to the required checks.
Any separately authorized infrastructure recovery must preserve and restore the exact
original ruleset, record its validation evidence and verify the resulting history.

After committing and fetching `origin`, run `uv run make pre-push-check` to combine
quality, workflow, committed-tree, branch, changed-path and commit-policy checks.
See [the YAGA policies](docs/contributing.md#repository-checks-with-yaga) for budgets,
explicit inputs and the distinction between working files and committed evidence.

## Worktree and staging safety

Inspect the worktree before editing:

```bash
git status --short
git branch --show-current
git log -1 --oneline
```

Preserve unrelated changes. In a shared dirty worktree, use a separate worktree or coordinate with the
owner instead of moving or rewriting their files. Stage explicit paths, then inspect the staged diff:

```bash
git add AGENTS.md CONTRIBUTING.md docs/contributing.md
git diff --cached --check
git diff --cached
```

Do not use `git add .`, broad restore/reset commands, or an all-files formatter without confirming the
scope.

## Validation before a pull request

Linux is the supported execution target. Do not run full CI, broad test suites, or native Ray
validation on a non-Linux workstation. Windows compatibility is hosted-only and advisory: the
time-bounded GitHub Actions Windows lane checks package imports, distribution builds, and runtime
dependency advisories without starting Ray. It is outside `CI Gate` and release certification;
Linux dependency audits remain blocking. Focused resource-free checks and host-side tools remain
available locally.

Path-selected deployed evidence is reviewed under the affected-gate policy. The supplemental
Application Qualification workflow runs the public native Chainsaw core stage on a disposable
GitHub Actions Linux cluster. Its affected assertions must pass when required by the trigger matrix;
it is separate from the global `CI Gate` and needs no private test service.

Run `uv run make ci` only in an explicitly bounded Linux environment. If none is available, record
that reason and use passing exact-head hosted Linux `CI Gate` as the full-suite checkpoint. This
does not waive a required deployed-behavior KubeRay gate. Do not automatically start or repurpose
shared Docker/Kubernetes infrastructure to satisfy a checkpoint.

Before ordinary pushes, run `uv run make pre-push-check` plus the narrowest affected tests and applicable
schema, documentation, or packaging checks. Every push to an open PR receives the broad exact-head
hosted CI matrix. Record the commands and results in the retained commit and PR instead of treating
one broad command as the only valid evidence.

A PR changing executable package or runtime behavior needs a full Linux validation checkpoint once
before final review or auto-merge. It is also required for release candidates, break-glass merges, dependency,
packaging, build, or CI-composition changes, and before a required local KubeRay gate. Later changes
limited to PR or commit metadata, documentation, or tests do not invalidate that result; focused
delta checks and green final-head hosted CI suffice. Package, dependency, and deployment metadata or
manifests are not exempt, and a runtime-affecting review repair re-evaluates the triggers. A PR
containing only exempt deltas does not require a local full gate. Current-head `CI Gate` is the final
broad merge proof.

When triggered, `uv run make ci` checks formatting, lint, types, the CI coverage floors, strict
documentation, and the package build for the current interpreter without modifying tracked files.
GitHub Actions additionally tests the supported Python and dependency-resolution matrix. Use
`uv run make format` or `uv run make fix` explicitly when files should be changed. Do not run another
local full gate merely because an exempt focused follow-up changed the commit hash; record the
passing checkpoint and the focused delta evidence instead.

Changes that cross the local deployment boundary also follow the
[local KubeRay final-gate trigger matrix](docs/deployment/local-kuberay-gate.md). Run a required gate
from a clean checkout after the Linux full-suite checkpoint. Select all affected scenarios and
record their assertions before execution; a reviewed source-owned DRT workload may provide the
bounded proof. The historical full script is not required for every runtime PR. Reuse relevant
unchanged platform qualification, while retaining exact-source product evidence. Releases and broad
deployment changes require the full applicable matrix and the coordinated Beta upgrade rehearsal.
Choose `required` or `skip` for the cold-Ray step as the matrix specifies, and retain a concise semantic validation summary in the material commit and PR.
The summary records the exact gate command and result, the explicit cold-Ray decision, the verified
source-tree match, and the relevant workload-readiness, authenticated API/task-smoke, and preservation
outcomes. For a recommended gate, record either the same passing summary or a specific reason it was
not run. The complete secret-free evidence block remains available as bounded runtime diagnostics;
do not paste its image IDs, pod hashes, cluster UIDs, checksums, or similar run-specific identifiers
into durable Git history by default. Retain an identifier only in a focused issue or PR comment or
diagnostic artifact when an investigation needs it, and explain how it will be used. Add the summary
to the retained commit by amending only its message, then prove the emitted `source_tree` still equals
`git rev-parse HEAD^{tree}` without recording the hash; any tree change requires a new run.
Deployment-independent documentation and policy changes remain outside this gate.

For faster iteration on documentation changes, run the strict documentation build directly:

```bash
make docs-build-strict
```

The Linux full gate includes `real_ray` tests, which start an isolated local Ray runtime and do not require
the configured Kubernetes cluster. `live_cluster` tests are opt-in; follow `docs/contributing.md` when
a change needs them. Record exact commands and results in each retained material commit and the PR;
when a relevant check was not run, record a specific reason rather than a bare `not run` or `N/A`.

## Automated agents and shared project memory

Automated agents must follow [`AGENTS.md`](AGENTS.md), including instruction precedence, safe handling
of unrelated changes, explicit staging, and validation reporting.

If an ignored repository-local Obsidian vault is available, agents should use it for targeted context
retrieval and handoffs. Start from its entry point and current-workspace note, verify its source commit,
search only for relevant concepts, and write one task-local handoff. The vault never overrides source
or tests and must not contain secrets. Work must continue normally when Obsidian is unavailable.


### YAGA commit policy

The required `Commit Messages` check and local hook/Make commands use released
YAGA 0.7.2 with the structural policy in `.yaga.toml` and PR description rules in
`.yaga/description-policy.toml`. All tracked YAGA policies declare
`required-version = ">=0.7.2"` and are audited by `yaga policy check --strict`
during `make repository-check`. Spelling with pinned Typos 1.50.2 is an explicit
additional check. Node.js and npm are no longer development prerequisites.

`make commit-check` checks non-merge commits in the selected range. An empty
valid range succeeds; invalid revisions fail. `make commit-title-check` reads
`PR_TITLE` as one literal argument and applies header and spelling rules without
requiring a body or trailer. The hook uses explicit editor mode to remove Git
comments, including the configured semicolon template guidance, before validation.
Literal file checks retain comments. Missing or broken tools fail the check.

The immutable released Action runs on `pull_request_target` with read-only
permissions. Checkout omits `ref` to use the exact trusted runner commit. It
fetches and verifies the event head without checking out or executing PR code.
The Action reads committed trusted configuration, and concurrency includes both
PR number and head so stale events cannot cancel current-head evidence.

Trusted same-repository Dependabot PRs on `dependabot/` branches skip title,
commit-message and commit-spelling rules after provenance/head verification.
Ordinary PRs cannot opt out through a bot-like branch name or author string.
No general PR author allowlist is enabled. Repository spelling and CI still run.

Commit spelling uses the isolated built-in dictionary locally and in the Action;
PR, parent and global Typos configuration cannot weaken it. The Action installs
Typos outside the checkout after SHA-256 verification. Local commands obtain the
pinned CLI and Typos through uvx. `make commit-policy-test` runs the retained
structural fixtures through that installed CLI.

### Repository spelling

Run `make spelling-check` to check docs, source, tests and configuration with
Typos 1.50.2. The command uses `uvx` to obtain the pinned tool without a manual
installation and also runs in `make check`, `make ci`, and the required lint job.
It includes tracked files and new non-ignored files, uses only `_typos.toml`, and
returns a failure for spelling findings or tool errors. Binary PNG/ICO assets are
excluded. File-specific exceptions preserve deliberately malformed test data and
published command syntax; do not add broad dictionary exceptions to hide mistakes.
Commit spelling through YAGA is qualified separately under issue #521.

## Conditional qualification merge gate

Required Linux CI runs the primary test lanes directly through `pyrn` (keeping
the `real_ray` lane wrapped in `scripts/observe_pytest_exit.py` for native exit
diagnostics) and validates required path-selected qualifications through
`Qualification Gate`. The retired advisory test-planning and `pyrn` shadow
workflows are no longer executed on pull requests.

`Qualification Gate` is the single required aggregate for path-selected application,
native upgrade (all four recipes), latency, cancellation and monitoring qualification. Keep `CI Gate` and
`Commit Messages` required independently; qualification waits for Linux CI and
must not become a prerequisite of `CI Gate`.

The exact-source CI prerequisite has a 35-minute deadline inside a 36-minute
workflow step. This allows time for the 20-minute test lanes, downstream package
validation and scheduling overhead while keeping the wait finite. Qualification job budgets also
include their work after that prerequisite; increasing the wait does not reduce
the workload or cleanup allowance. A failed current CI attempt still refuses
qualification immediately, and an older successful attempt cannot satisfy it.

One PR workflow owns selection, the reusable qualification jobs and their final
aggregate. It selects from the complete changed-file inventory, including both
paths of renames, and refuses stale heads or more than 3,000 changed files. The
versioned `scripts/qualification_policy.json` retains the prior path scopes.
Changing the gate or policy selects every qualification. There is no expensive
qualification job on an unaffected documentation-only change.

Every selected reusable workflow must succeed. Missing, cancelled, skipped or
failed selected jobs fail the aggregate. A skipped job passes only when selection
explicitly marks it not applicable; the job summary records that distinction.
The aggregate runs with `always()` and depends on selection and every qualification call,
so rerunning a prerequisite remains within the same dependency graph. Manual
qualification dispatch remains diagnostic and cannot substitute for these results.
Selection and aggregation have five-minute deadlines; workload deadlines and
resource limits remain in their reusable workflows. No polling runner waits for
unrelated workflow status names.

The active ruleset requires `Qualification Gate`, `CI Gate` and `Commit Messages`.
The individual conditional qualification contexts were replaced after the aggregate
passed all selected workloads. GitHub can rebase a passing PR onto newer `main`
commits without requiring a branch update. Checks apply to the current PR head.
CodeQL and the other repository protections remain in force. Windows remains advisory.
Transaction and data upgrade checks retain their separate affected-gate requirements.
