# Integration and promotion policy

The existing post-commit identity, secret and content gate stays mandatory.
The flow controller adds the common branch contract while retaining each
project's actual CI commands, runners, matrices and dependencies.

| Target | Validation | Admission |
|---|---|---|
| develop | Selected lint/unit jobs report real results | Red lint/unit is allowed; governance, conflicts, review budget and promotion freeze still block |
| main | Complete existing CI, including lint/unit and heavy tests | Only same-repository develop promotions, successful CI and current review evidence |

The GitHub default branch stays main. Feature PRs mistakenly targeting main are
retargeted to develop. No rebase or up-to-date-base requirement is imposed on
develop; conflicts must be resolved. Promotions use merge commits.

## Admission and correction reserve

Apply `flow:merge` to request a merge. Its latest application must be by an
account with write/maintain/admin permission. While a PR of the fleet waits
on something that resolves on its own, flow-control wakes itself about every
three minutes through short flow-tick runs (below). Its five-minute cron
stays as a safety net, but GitHub delays schedules (about nine hours observed
on 18/12/2026), so the cron alone is no SLA.

Only the kodflow-ci App can merge through flow-writer. Its bypass applies only
to that update restriction, never the separate CI/PR rules. The controller
rechecks live SHA values, merge intent, freeze and every exception label the
evaluation relied on (`flow:policy` for an administrator, `flow:correction`)
before merging, and pins the requested head SHA in the API.

### One run, several merges

A run takes one snapshot of the open pull requests: promotions first, then
features, rotated by a cursor (the run number) so that a cut-off never starves
the same tail. Every evaluation fetches main and develop again into one bare
repository per repository and run (incremental fetches, no gc), so a feature
is always simulated against develop's current tip. After a merge only the
open list is read again, because it decides the freeze. A run merges at most
10 pull requests per repository; the fleet shares a 20-minute wall-clock
budget (below the job's 30-minute timeout), split across repositories, each
repository receiving what the earlier ones left. Results already acquired are
printed even when a repository aborts later.

- **develop**: GitHub's `mergeable` is ignored (it is computed lazily against
  the base the PR last saw); the merge-tree against develop's tip decides. An
  old base is not `base-changed`. A conflict is the verdict `merge-conflict`.
- **main**: a promotion keeps `mergeable` and `base-changed`. After it merges,
  develop is restored if the merge deleted it (`develop_restored`; if not, the
  repository stops), then main's policy, gate identity and writer lock are read
  again before any feature.
- **Required checks**: before asking to merge into develop, the controller
  reads develop's rules and holds the PR with `required-checks-pending` or
  `required-checks-failed`. The kodflow-ci App does not hold Checks: read
  (its permissions: actions, administration, contents, metadata, runners,
  pull requests, statuses, workflows; asking a token for checks makes token
  creation fail), so check runs are read with what it has: a context pinned
  to GitHub Actions (integration 15368) through the Actions jobs of the
  head's runs, matched by job name; an unpinned context through the commit
  statuses, then those jobs. A context pinned to another App, or a 403, is
  `required-checks-unreadable`, and nothing is merged. Granting Checks: read
  to the App stays an optional maintainer setting.

| Verdict | Meaning | Run |
|---|---|---|
| `error:<type>` | Git, API or OS error while evaluating this PR | goes on |
| `merge-refused-405/409/422` | GitHub refused the merge | goes on |
| `merge-outcome-unknown` | the merge request failed in transport and the PR is still unmerged when read again | repository stops |
| `budget-exhausted`, `merge-cap-reached` | the rest waits for the next run (`not_evaluated` lists it) | repository stops |

A ready develop → main promotion freezes feature admission. A writer may label
a repair `flow:correction`. Corrections can use the reserve between soft and hard
limits. New functionality stops at the soft boundary. Outside a freeze,
equal/decreasing-volume changes remain possible after that boundary. An already
oversized branch may recover without increasing any dimension, but cannot be
promoted above a hard limit.

Limits cover files, added plus removed lines, total patch bytes and largest
per-file patch. Binary changes count actual blob bytes. Metrics use simulated
merges and PR merge-base semantics, not summed PR statistics. Each reviewer gets
its own exclusions. Initial soft/hard ceilings are 80/100 files, 2000/2500 lines,
64/80 kB total patch and 16/20 kB per-file patch. These are configurable
operational limits, not promises about subscribed vendor allowances.

## Qualification evidence

CI uploads a tiny candidate artifact identifying PR, head, base, merge SHA, run
and attempt. Stale metadata, missing/duplicate summaries, and failed, cancelled,
neutral or skipped required jobs cannot qualify a promotion.

For agent, the controller also waits for the trusted `e2e/runner-template`
aggregate on the exact merge SHA. It verifies the external workflow run and
its freshness against the current CI attempt. Dispatch acceptance is insufficient.
An explicitly skipped dispatch is accepted only when the authored change detector
determined that no family needed building. External checkouts use the merge SHA.

Agent's project graph validator reads the preserved authored workflow under
.github/flow-source; it continues validating project-owned tables and their graph.
The generated wrapper graph is guarded by managed-file hashes and migration tests.
Validator source drift blocks rollout until the pinned profile is reviewed.

## Review stage

CodeRabbit is the only reviewer the controller reads. Where its single paid
review happens is the policy's `review_stage`:

```json
"review_stage": "integration",
"review_wait_minutes": 20
```

**`promotion`** (the default, unchanged). After all CI succeeds and the diff
fits hard limits, the controller requests one full CodeRabbit review per
head/base pair on the promotion, then requires its evidence. Vendor push
triggers are disabled. Polling does not repeat requests or enable paid
overflow. A project may ask for that review earlier with
`"review_after_checks": ["ci-lint", "ci-unit"]`: optional, nonempty, unique,
a subset of `promotion_checks`. It moves only the request: the promotion
stays `validation-running` or `validation-incomplete`, and so unmergeable,
until every check in `promotion_checks` has succeeded, and the request
carries the same head/base marker, so the end of CI never posts a second one.

Silence and green commit statuses do not prove a review. Adapters bind completion
to the current head, require reported file coverage and reject quota, partial,
error and unresolved-findings results. Unknown formats stay pending. CodeRabbit's
format was checked against real reviews. ktn-linter PR 861 exposed CodeRabbit
success with description "Review rate limited" and no submitted review; this is
covered by tests. After quota recovery, an operator may request a review with
`@coderabbitai full review`; the controller does not retry paid reviews.

**`integration`**. The review happens once per feature, on its way into
develop, and never blocks it. The controller posts nothing: CodeRabbit
ignores commands posted by kodflow-ci[bot] (2 answers out of 21, measured on
18/12/2026), so it is CodeRabbit itself that starts on the `flow:merge` label,
configured in `.coderabbit.local.yaml`:

```yaml
reviews:
  auto_review:
    enabled: false
    labels: [flow:merge]        # a positive label starts a review even when enabled is false
    base_branches: [^develop$]  # CodeRabbit adds the default branch on its own
    auto_incremental_review: false
```

From the latest `flow:merge` label event, a feature otherwise admissible is
held as `review-wait` until the first of: a review submitted by
coderabbitai[bot] after the label; a CodeRabbit reply created or edited after
it saying its review limit is reached, or a CodeRabbit quota status ("Review
rate limited"); `review_wait_minutes` (default 20, only with this stage).
Human commands, CodeRabbit acknowledgements and its summary comment, rewritten
on every pass, never end the wait. A dry run reads the same and writes nothing.
A promotion then needs CI only: no anchor, no request, no evidence. The
reviewer's soft/hard volumes keep applying, so they become the size of the
batch a promotion carries. `review_after_checks` is refused with this stage.

Because CodeRabbit always covers the default branch, a promotion labeled
`flow:merge` also starts one CodeRabbit review. It is not waited for.

## Protected paths

```json
"protected_paths": [".github/flow-policy.json", ".github/workflows/**", "flow/**"]
```

Globs of the control plane. A feature or promotion whose diff (from its fork
point, renames as delete plus add) touches one is held as
`protected-path-changed` unless an administrator applied `flow:policy`, the
same authorization as a managed-file change, rechecked right before the merge.

## Deployment

The privileged controller runs centrally here with the existing per-owner App
tokens. Its private key is not copied to targets; target PR code never executes
in the controller. Runtime uses Python stdlib, Git and gh. Migration additionally
uses the pinned PyYAML requirement and Python 3.11 or newer.

```sh
python -m pip install -r flow/requirements.txt
python flow/flow_rollout.py -- kodflow/ktn-linter
python flow/flow_rollout.py --output-dir /tmp/flow-preview -- kodflow/ktn-linter
python flow/flow_rollout.py --apply -- kodflow/ktn-linter
python flow/flow_rollout.py --audit -- kodflow/ktn-linter
```

Dry-run never modifies GitHub. Apply opens a migration PR, preserves authored CI
under .github/flow-source, splits advisory and full CI, and configures reviewers.
Standalone heavy pipelines can join the full graph: SDK cross-platform E2E no
longer needs to run on every feature push. Tag publication and delivery builds
are retained.

SDK explicitly retains its original main-push CI because sdk-release.yml consumes
that successful run before publishing. This temporarily repeats full qualification
after promotion on SDK; removing it requires migrating the release proof first.
Unknown workflow_run consumers block migration instead of losing publication.

Protections are installed only after managed producers exist on both branches.
Develop is created from main when absent; existing branches receive an install
PR first. Organization rules are preferred when accessible, scoped to enrolled
repositories, with repository fallback. Unavailable enforcement is an error.
Unrelated rulesets and existing migration PR edits are preserved.

## Guarantee

Rollout stops at the first profile drift, and with it every protection. On
ktn-linter that left develop unprotected; a promotion merge with
`delete_branch_on_merge` deleted it. `flow/flow_guarantee.py` therefore runs on
its own once the policy is on main, without regenerating the migration: develop
exists (created from main), `flow-branch-guard` forbids deleting or force-pushing
develop and main with no bypass, merge commits are allowed, the `flow:*` labels
exist, and flow-develop/flow-main/flow-writer are reconciled as soon as the
`managed_files` pinned in the installed policy match on both branches. The
controller also recreates develop at the promotion head if a merge removed it.

```sh
python flow/flow_guarantee.py --check -- kodflow/ktn-linter   # drift, exit 1
python flow/flow_guarantee.py --apply -- kodflow/ktn-linter   # repair
```

`scripts/enforce.sh --flow` connects deployment to fleet reconciliation; the
scheduled workflow enables it. Existing callers without the flag keep their
old behavior. Profiles currently cover post-commit, ktn-linter, agent, libprobe
and sdk against inspected workflow blob SHA values. Other repositories report
flow=needs-profile; their job classification is never guessed or called migrated.
Workflow source drift requires a reviewed profile update.

Managed policy/CI changes after enrollment require administrator authorization
through `flow:policy` on their integration PR and promotion. Ordinary feature PRs
cannot silently remove required producers or change review exclusions.

## Checks

```sh
python -m unittest discover -s flow -p 'test_*.py' -v
bash tests/run.sh
shellcheck -S warning scripts/*.sh tests/*.sh
git diff --check
```

Git tests use real temporary repositories and merges. Other tests cover API
pagination, stale candidates, serialized admission, source/matrix preservation,
partial/absent reviews, quota-success statuses, producer readiness and org fallback.

## Wake-up: flow-tick

No job sleeps around the clock. At the end of a writing flow-control run,
`flow/flow_tick.py after` dispatches `.github/workflows/flow-tick.yml` when
the pure function `tick_needed` says a repository of the fleet is in a state
that resolves without anyone acting: `review-wait`,
`required-checks-pending`, `validation-running`, `promotion-frozen`,
mergeability pending, or a merge made in the run. flow-tick's job token asks
for `actions: write` only; it waits three minutes (`timeout-minutes: 6`),
dispatches `flow-control` with `apply=true` and `source=tick`, and ends. A
newer tick cancels a waiting one (`concurrency: flow-tick`). A
workflow_dispatch created with the job's GITHUB_TOKEN does start a run.

- **Nothing changed, nothing evaluated.** Each run reads, per repository,
  main and develop SHAs, each open PR's head, labels, last update and
  statuses (one GraphQL query) and the latest Actions runs, and hands those
  fingerprints to the tick, which hands them back. On a tick, a repository
  whose fingerprint did not change and whose `review-wait` has not outlived
  20 minutes is skipped (`unchanged since the last run` in the summary). Cron
  and manual runs always evaluate.
- **The chain ends by itself.** When no repository waits, no tick is
  dispatched. After 10 ticks in a row that evaluated nothing (about 40
  minutes), the chain stops too; the cron takes over.
- **Watchdog.** A writing run dispatches a tick only when none is queued or
  running; a lost tick is replaced by the next writing run, cron included.
- **Summary.** Per repository, the verdicts and the REST requests left; the
  tick state; how many flow-control runs a person dispatched in the last 7
  days (ticks dispatch as github-actions[bot]; the target is 0).
- Below 1500 REST requests left on an owner's token, a repository is
  evaluated read-only (`apply-suspended` in the summary).

Writing flow-control runs (cron, tick, dispatch with apply) share the
concurrency group `flow-control-apply`; a dry run gets `flow-control-dry-<run
id>` and never evicts them. Accepted risk: a targeted writing run can evict a
waiting fleet run; the next tick or cron run evaluates again.

## Runbook: the controller misbehaves at 3 a.m.

1. **Stop writing.** Set the repository variable `FLOW_PAUSE=true`
   (`gh variable set FLOW_PAUSE --body true -R kodflow/post-commit`). Every
   flow-control run reads it before minting any token and then runs
   read-only; a read-only run dispatches no tick, so the chain stops. Its
   summary says `apply=false`.
2. **Stop the runs in flight**, which read the variable before you set it:
   `gh run list -R kodflow/post-commit -w flow-control.yml -s in_progress`
   (and `-w flow-tick.yml`), then `gh run cancel <id> -R kodflow/post-commit`.
3. **Roll back.** Once `flow-good-*` tags exist (cut from main only after the
   tick is live), set `FLOW_CONTROLLER_REF=refs/tags/flow-good-<date>`:
   flow-control, still run from main, checks out that tag. Any other value is
   ignored. Before the first such tag, roll back by reverting the promotion
   that brought the fault, with `FLOW_PAUSE` still set.
4. **Resume.** Remove `FLOW_PAUSE` (`gh variable delete FLOW_PAUSE`), then
   `FLOW_CONTROLLER_REF` once main is fixed. The next cron run restarts the
   chain if something waits.
