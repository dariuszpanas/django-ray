# Coordinated Beta upgrade: database and artifact stage

This public Docker Compose recipe runs the first bounded part of
[#381](https://github.com/dariuszpanas/django-ray/issues/381): preserve released
database history and filesystem artifacts across a stopped-writer migration.
It selects a reviewed `v0.4.0`, `v0.5.0`, `v0.6.0`, `v0.7.0`, `v0.7.1` or `v0.8.0` Git archive and independently installs
released and candidate wheels. Each version uses its own locked dependency environment.
No task manager, Ray process, Kubernetes client or shared database starts.

The recipe runs SQLite and PostgreSQL 17 serially. Every phase uses a fresh
Python process and checks its installed module path. The released version creates
eight synthetic task records representing success, failure, cancellation, retry,
an external result/input, a Ray Job, queued work and uncertain running work.
It also creates attempts, a worker lease and stored progress/RuntimeEnv fields.
These records exercise released persistence; they are not claims that those
outcomes were produced by real remote execution.

1. Read-only inventory observes two nonterminal tasks and an active lease. It
   verifies the database is unchanged; that state must block a real upgrade.
2. The released lifecycle cancels the queued fixture and records the explicitly
   synthetic uncertain fixture as LOST without retry. Its synthetic lease is
   stopped. This is fixture preparation, **not deployed drain evidence**.
3. Back up the settled database and all fixture artifacts. SQLite uses its native
   backup API; PostgreSQL uses `pg_dump` with a separate socket-only database.
4. Restore into an independent database and artifact directory. A fresh released
   process compares every original model field and reads the actual filesystem
   input and result through released storage APIs.
5. The candidate migrates that restored database. It compares all historical
   fields, reads input/result artifacts, and proves historical result reads do
   not import the removed callable or let the historical Task enqueue work.
   Temporarily missing and corrupt result files are rejected by the storage API;
   the original bytes are restored and the complete artifact digest must match.
6. Enqueue one current task without starting a worker.
7. Open the migrated database with a fresh selected-baseline process in database-enforced
   read-only mode. Retain migrations through `0030`, compare the original history,
   read the original artifacts, and fetch the candidate's queued task through the
   released backend. No reverse migration, old writer, or task execution runs.
8. Restore the original backup into a second independent database and read it
   with the old version. The candidate-only write is absent: restoring this
   backup after new writes would lose those writes. The rehearsal never replaces
   the database that received the candidate write.

The runtime ZIP and progress JSON are preservation fixtures. This stage compares
their retained bytes; it does not claim a supported workflow detail rendering,
encrypted RuntimeEnv delivery or execution from that archive. The installed
package bytes and the backup are checked again after all child processes exit.
The read-only code rollback proves this fixture's data readability after an enqueue;
it does not qualify restarting old managers or reading every result produced by
current execution. The [0.6 to 0.7 upgrade procedure](../../docs/deployment/upgrading-from-0.6.md)
records that released boundary. Each later candidate needs its own migration,
rollback and deployed rehearsal decisions under the
[coordinated Beta policy](../../docs/stability.md#coordinated-beta-upgrades).

## Public Linux invocation

Use an admitted Linux Docker Engine build/run environment, Docker Compose 2.17+
(named build contexts), Git, Python 3.12+ and GNU `timeout`. The existing
transaction qualification Dockerfile supplies the candidate environment and
private PostgreSQL tools; no separate database service or custom executor is used.
Build resources need their own admission. The execution limits do not bound image
construction. Do not run this on the host's Python environment.

From a clean committed candidate checkout with the released tag fetched:

```bash
set -euo pipefail
test -z "$(git status --porcelain)"
baseline_parent=$(mktemp -d)
export UPGRADE_BASELINE_SOURCE="$baseline_parent/released"
export DJANGO_RAY_UPGRADE_BASELINE=0.8.0
export UPGRADE_BASELINE_COMMIT=$(python -c 'from qualification.upgrade.contract import BASELINE_COMMIT; print(BASELINE_COMMIT)')
python -m qualification.upgrade.prepare "$UPGRADE_BASELINE_SOURCE"
sha256sum "$UPGRADE_BASELINE_SOURCE/source.tar" | cut -d ' ' -f 1 > "$baseline_parent/baseline-sha256.txt"
source_dir=$(mktemp -d)
git archive HEAD | tar -x -C "$source_dir"
git rev-parse HEAD HEAD^{tree} > "$baseline_parent/candidate-source.txt"
chmod 755 "$source_dir" "$baseline_parent" "$UPGRADE_BASELINE_SOURCE"
export UPGRADE_EVIDENCE_DIR=$(mktemp -d)
sudo chown 10001:10001 "$UPGRADE_EVIDENCE_DIR"
cd "$source_dir"
compose=(docker compose -p "upgrade-$RANDOM-$$" -f qualification/upgrade/data.yaml)
trap '"${compose[@]}" down --timeout 20 --remove-orphans' EXIT
"${compose[@]}" config --quiet
"${compose[@]}" build data
timeout --signal=INT --kill-after=20s 900s "${compose[@]}" run --no-deps --rm data
sudo chown "$(id -u):$(id -g)" "$UPGRADE_EVIDENCE_DIR"
python - "$baseline_parent/baseline-sha256.txt" "$UPGRADE_EVIDENCE_DIR/execution-manifest.json" <<'PY'
import json
import sys
from pathlib import Path

expected = Path(sys.argv[1]).read_text().strip()
manifest = json.loads(Path(sys.argv[2]).read_text())
assert manifest["baseline_archive_sha256"] == expected, "released archive differs from caller export"
PY
cat "$UPGRADE_EVIDENCE_DIR/execution-manifest.json"
```

The export command refuses a different commit for the selected released tag. The caller's fresh Git
export is the baseline authority; its retained SHA256 must match the archive
inside the executing image. The archive's PAX commit header is an additional
metadata check, not independent proof of its contents. Runtime verification also
compares every installed package file with its source tree. Keep the host baseline
digest, candidate archive identity,
build output/image identity, console output, `execution-manifest.json` and
`junit.xml` together. The caller retains the temporary directories for inspection
and removes them when finished.

The path-selected [Upgrade Data Qualification workflow](../../.github/workflows/upgrade-qualification.yml)
runs this same command against Git archives on a disposable hosted Linux runner.
It records source and image identity and retains JUnit, receipts and bounded
console output. A passing hosted run proves this database stage only.

Execution has no network, one CPU, 1 GiB RAM without swap, 128 processes and a
512 MiB `/tmp`. Each child has a 60-second timeout with bounded output. The outer
900-second deadline covers the entire process. PostgreSQL has no TCP listener,
ten connections, 16 MiB shared buffers, 1 MiB work memory and a 32 MiB temporary
file limit. A clean server shutdown is required; timeout/forced shutdown, missing
phases, version/import drift, changed history or failed fixture cleanup fails the
stage. The caller's Compose trap removes the container after failure or cancellation.

## Selecting the release boundary

`DJANGO_RAY_UPGRADE_BASELINE` accepts only `0.4.0`, `0.5.0`, `0.6.0`, `0.7.0`, `0.7.1` and `0.8.0`; its default remains
`0.4.0` for existing callers. Each entry pins a reviewed released commit. Export
`UPGRADE_BASELINE_COMMIT` from that selection before building so the image checks
the same archive identity; the runtime independently verifies the selected pin.
Use `0.8.0` as the current released baseline for ongoing candidate qualification.
Hosted database qualification runs all six baselines separately and retains
distinct artifacts. The 0.4.0, 0.5.0, 0.6.0, 0.7.0 and 0.7.1
lanes remain historical preservation coverage; they cannot establish a
0.8.0-to-candidate upgrade. The native workflow explicitly selects 0.8.0 for
all four recipes. Neither selection nor a passing individual recipe accepts a
later release candidate or closes the final upgrade criterion in
[#372](https://github.com/dariuszpanas/django-ray/issues/372).

Each tag is pinned to its released source. These recipes rebuild its wheel
with that release's locked dependencies; they do not install the separately
published PyPI wheel or source distribution. Published-artifact availability and
installation checks are a separate release obligation. Adding the baseline and
workflow selection prepares the rehearsal; only a passing receipt for the final
candidate source establishes its result.

The candidate version comes from the selected source checkout's `pyproject.toml`.
Its installed wheel must match that version, while source and package digests
identify the exact code even before a development version bump. An equal version
string does not make the baseline and candidate source interchangeable. Each
manifest records both versions and the released commit. No old receipt is relabeled.

The advisory receipt adapter `django-ray-45180ea-receipts-v1` and its retained
parser fixtures still describe their historical 0.6.0 baseline. They do not
normalize the current 0.8.0 native receipts. Supporting those observations requires
a separately reviewed adapter contract; never change historical fixture versions
or source identities to make them appear current.

Selecting a baseline does not qualify its native runtime scenarios. The next
release still needs the applicable source-matched native and deployed assertions,
final versioned candidate, and coordinated drain/restore evidence. Database-only
receipts continue to report `complete_upgrade_gate: false`.

## Remaining release acceptance

### Opt-in native Core rehearsal

`native.yaml` adds a sequential real-manager rehearsal on the same exact released
and candidate wheels. The path-selected [Upgrade Native Qualification workflow](../../.github/workflows/upgrade-native-qualification.yml)
runs Core, Jobs, Jobs manager crash and Core/Ray loss in parallel across disposable
hosted Linux runners against the reviewed 0.8.0 baseline while a companion
checkpoint job enforces the exact-source CI Gate before the `Upgrade Native Gate`
converges. Each recipe checks runner capacity and retains separate
source, archive, image, log and runtime receipts for each scenario. Every runtime
container retains the limits below and a 1,200-second execution deadline. A
passing run qualifies these native assertions only; the remaining acceptance
list still applies.

For an admitted standalone environment, use the source
export and baseline preparation above, select `qualification/upgrade/native.yaml`,
and build/run service `native` under an outer 1,200-second timeout. The native
service requires two CPUs, 8 GiB RAM without swap, 1,024 PIDs, 512 MiB shared
memory and 3 GiB temporary storage. The container has no external network.

On phase failure, the diagnostic reads at most 262,147 bytes ending at the
observed manager-log EOF before UTF-8 replacement decoding and universal-newline
normalization, then prints the last 65,536 characters. Appended growth cannot
extend that read. Missing or unreadable logs produce a fixed unavailable marker
while the original phase exception is re-raised. This bounds the requested
content read, not buffered readahead, process RSS, filesystem latency or an
immutable snapshot under concurrent truncation or overwrite. Native workload,
cleanup and receipt assertions remain unchanged.

For each of SQLite and PostgreSQL it observes queued and running blockers, runs
success/failure/retry work with the old manager, cancels queued work through the
old lifecycle, and requires terminal rows and inactive leases after the manager
stops. Ray itself is shut down before backup. The database and external input/result
artifacts are independently restored; old code reads that restore before candidate
migrations and current Core execution. Original task/attempt fields and artifacts
are checked through the installed versions' APIs.

This opt-in stage is under qualification. Its receipt keeps
`complete_upgrade_gate: false`: Core task preservation does not supply Jobs,
workflow rendering, encrypted RuntimeEnv, uncertain-outcome reconciliation,
manager-crash recovery or execution-retirement proof. Keep the database-only
recipe's independent rollback evidence alongside this additional runtime stage.

`jobs.yaml` selects service `jobs` for the same sequence using real Ray Jobs
instead of Core. The owned Ray dashboard listens only inside the no-network
container, and each Job receives the selected installed package and disposable
settings through its RuntimeEnv. Jobs run serially through the actual manager;
the receipt identifies the runner. No Ray Client connection is used.

Both runtime recipes finish with a fresh selected-baseline reader after candidate execution.
Database-enforced read-only mode retains migrations through `0030` and checks
all nine old/current task records, attempts and input/result artifacts. The
candidate adds one nonfinite-result task after the existing execution cases.
It must fail with a fixed completion-encoding diagnostic after one invocation;
Jobs must retain a versioned, identity-matching non-retryable completion.
This case retains the fixture's one-attempt configuration and does not alone
prove suppression of a larger automatic retry budget. This
extends the enqueue-only rollback fixture with actual completed work. It does
not restart old managers or qualify old execution of current request carriers.

Python executable selection follows each phase's installed environment through
`PATH`, each native phase uses an isolated `HOME` directory so Ray 2.60 local
auth-token files cannot bleed across baseline and candidate phases, and remote
tasks assert the corresponding Ray version.
The Jobs recipe stores its RuntimeEnv as an encrypted snapshot and ships a tiny
Python module in a local ZIP. Successful remote work must import that module from
the delivered working directory. A temporary key stays separately in the owned
fixture; it is not included in the database/artifact backup or execution manifest.
Old and current readers decrypt retained snapshots after restore, while missing
or incorrect keys must fail before application invocation. The archive is covered
by the existing artifact backup/digest checks. This does not qualify key rotation
or replace the separate manager-crash recovery requirement.

The success task also executes a two-step Ray workflow with schema-v3 reporting.
The 0.6.0, 0.7.0, 0.7.1 and 0.8.0 baselines and candidate use their package defaults; the historical 0.5.0
baseline uses its required opt-in. The snapshot includes its run, topology and node-detail rows,
including binary page content. Each version's own authorized progress readers and
admin graph projection must produce a complete two-node, one-edge successful graph
after restore. Old read-only SQLite code checks both old and candidate-created
graphs. On PostgreSQL, the released reader requests row locks; the final read-only
phase verifies its SQLSTATE 25006 refusal instead of claiming graph access. Stored
workflow rows still match, and earlier restored old/current graph reads pass.
This exercises the admin's graph data, not a browser-rendering test.
SQLite execution phases use WAL and immediate transactions for the concurrent
manager/progress writers; read-only phases retain ordinary read transactions.
PostgreSQL remains the multi-connection coordination evidence.

The opt-in `jobs-crash.yaml` recipe uses the same bounds and historical sequence,
then sends SIGKILL to the candidate manager while its success Job is running.
The task stays a visible running blocker until a replacement manager adopts it
after lease expiry. Job ID, attempt and execution generation must remain equal;
an invocation marker must remain exactly one after successful completion. This
checks abrupt Jobs manager loss after restoration, including encrypted RuntimeEnv
and workflow preservation. It does not qualify Core manager loss or reconcile an
unknown external side effect. Only candidate crash phases shorten the lease to six
seconds, retaining two-second heartbeats. The default recipes remain unchanged.

Before either candidate crash recipe starts work, the stopped, drained fixture
uses `django_ray_lease_policy` to change the seeded database authority from
60 seconds/revision 1 to 6 seconds/revision 2. After the manager and Ray children
exit and the fixture has no active leases or nonterminal work, the same public
command restores 60 seconds/revision 3. Both revision-checked transitions must
preserve task, attempt, workflow and lease history. Their receipt facts are
required; active or stale-active leases refuse the transition without cleanup
or a force override. Released phases never invoke the candidate-only command.

The separate opt-in `core-loss.yaml` recipe kills the candidate Core manager and
retires all old local Ray child processes. A fresh Ray instance and replacement
manager must preserve the task identity as `LOST` without automatic replay under
the fixture's one-attempt policy. Only after old processes are gone does the probe
explicitly retry its side-effect-free task. Retry advances the attempt and
generation once; claiming that retry advances generation again. Completion must
retain those exact identities and the original historical data. The
invocation marker records the interrupted invocation plus the explicit retry.
The crash phase uses a thirty-second stuck timeout and two-second task heartbeats.
This proves manager-plus-Ray loss, not adoption of a surviving Core ObjectRef or
safe retry of an unknown external side effect.

The Jobs recipes also run a candidate-only legacy-failure phase after preserved
history and rollback reads. Four real Ray Jobs each append one harmless marker: two fail and two succeed. A separate candidate manager adopts their legacy running
carriers with three attempts configured: the missing-completion case must become
`LOST` without replay, while a valid completion must win over failed Job status.
The two successful Jobs have expired missing/malformed completions and must
also become `LOST` without replay. A log-read observer must remain untouched. The receipt records both outcomes,
unchanged attempt/generation, preserved history, inactive leases and reaped Ray
children. This phase runs in a fresh one-CPU Ray instance on SQLite and PostgreSQL,
within the existing 240-second phase deadline and owned fixture cleanup. It does
not invoke a retired django-ray payload or authorize mixed-version execution.
Independent PostgreSQL tests cover completion/owner/attempt/generation/job/lease
replacement before the loss fence; the deployed probe is not a concurrency proof.

Every receipt always contains `complete_upgrade_gate: false` and the remaining
acceptance list. A successful database stage does not close #381. Before release:

- Prove real old-version producers/managers drain their work, and unresolved or
  uncertain remote outcomes remain visible blockers until explicitly reconciled.
- Inventory/retire old execution carriers/readers/purgers and prove unsupported
  execution is rejected before application invocation without relabeling or replay.
- Run current-version Ray Core/Jobs smoke and manager crash recovery with exact
  lease, attempt and generation fencing on the candidate Ray/Python tuple.
- Prove rendered historical workflow reads and encrypted RuntimeEnv recovery,
  including missing/corrupt artifact outcomes.
- Rehearse the migration-specific code-rollback boundary and publish the operator
  decision table. This recipe only proves restoration of a pre-write backup and
  explicitly demonstrates its data-loss boundary after candidate writes.

Cold Ray is `skip` for this database-only stage; the remaining runtime stages
require the applicable cold-Ray proof under the
[deployed gate matrix](../../docs/deployment/local-kuberay-gate.md). The full
Linux CI checkpoint and exact-source application/release evidence remain required.
Mixed-version running cohorts, live ObjectRef migration and two-cluster handoff
are outside the coordinated Beta commitment.

## Additional installed worker modes

The candidate non-crash Core phase also checks the installed worker CLI on each
database. After the default manager exits, the existing Ray instance serves two
sequential concurrency-one observations: `--sync` on its own queue, then
`--cluster auto` on a different queue. Each requires the exact installed package,
a fixed result, process/mode witnesses, one attempt/generation, an unchanged older
task on an unselected queue, graceful manager exit and an inactive owned lease.
The fixture removes only its new rows and leases and compares the preserved
history. Both modes share one sixty-second observation, including bounded
cleanup; there is no additional per-mode allowance. Connection/query limits and
the existing 240-second phase process deadline remain the outer bounds.

This adds no container or concurrent manager to the existing 2-CPU, 8-GiB,
1024-PID admission. The sample ML manager uses the same Core command/dispatch
with a dedicated queue; this observation establishes that execution-mode and
queue-path equivalence only. It does not claim all four sample Deployments were
rolled out, custom ML dependencies ran, or Kubernetes replica topology was
qualified. Those unchanged manifest/resource contracts retain their separate
rendered tests and applicable platform evidence. The receipt names this limit
explicitly; a local simulated observer test is not installed native proof.

## Remaining execution-retirement inventory

The native candidate-read phase checks retired durable-task carriers before
Django setup, after verifying the installed package location and version. Four
unversioned Job payload variants and two positional Core variants must return
fixed non-retryable refusals without crossing application setup/import, input,
completion or callable boundaries. The Job CLI must exit 78 without exposing
payloads; malformed input must also refuse. Current Core/Jobs execution and
preserved history are still checked by the remaining native phases on SQLite
and PostgreSQL. Three additional unbound durable workflow-leaf variants must
refuse before application/progress handling. Resource-free tests do not establish
that hosted evidence.

Two independently bound inline `rq1` Job requests must also refuse before those
application boundaries, for both inline and referenced argument encodings.
Their CLI refusal still exits 78 without exposing application values. Current
`rq2` reference execution remains covered by native Jobs qualification; the
native async CLI tests use stored references for success, failure and context.

Keep these execution and historical-data boundaries separate:

| Boundary | Current source to audit in the retirement change |
| --- | --- |
| Old Ray Job payload execution | Unversioned and bound inline rq1 carriers refuse in `runtime/entrypoint.py` before setup; current stored rq2 references execute |
| Positional unversioned remote invocation | Refused in `src/django_ray/runtime/remote.py`; standalone nested workflows remain supported |
| Non-strict Job failure fallback | Retired log retrieval and automatic replay in `django_ray_worker.py`; unknown effects retain `LOST`. The diagnostic runner API remains separate from completion authority. |
| Unbound durable workflow leaves | Refused before setup/publication in `runtime/remote.py`; coordinator requires complete strict durable context. Standalone no-context workflows remain supported. |
| Strict request-family discrimination | `src/django_ray/ray_job_protocol.py`, rq1/rq2 classification |
| Input artifact purgers and reference readers | `src/django_ray/input_storage.py`, `src/django_ray/ray_job_request_storage.py` and their cleanup commands |

The runtime follow-up must distinguish inert historical reads from execution
acceptance, retain malformed/retired strict-family rejection, and preserve
current rq2 receipts and manager recovery. Neither a current migration pass nor
a terminal fixture row establishes that an old producer can safely keep writing.


The installed-candidate carrier probe also rejects all four missing-identity
RuntimeEnv marker variants before Django setup or current-default resolution.
This is execution refusal only: historical task and artifact readers remain in
the preserved-data stage, and current named, empty and encrypted snapshots retain
their ordinary validation paths.
