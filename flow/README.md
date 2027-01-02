# Integration and promotion policy

Two versions of the policy live side by side. A repository is on the first until
its `develop` holds a `.github/flow-policy.json` of version 2; from then on
`flow-control.yml` leaves it alone and [version 2](#version-2-promotions-only)
is all that applies. The other sections of this page describe version 1.

## Version 2: promotions only

Merges into `develop` are ordinary GitHub merges. `promotion.py` judges one kind
of pull request: a promotion, which the App opens from `promote/<first 12
characters of a commit of develop>` to the trunk, the default branch.

A repository declares itself in `.github/flow-policy.json`:

```json
{
  "version": 2,
  "quick": ".github/workflows/quick.yml",
  "full": ".github/workflows/ci.yml",
  "promotion_checks": ["ci-main"],
  "exceptions": [
    {"rule": "timeout", "job": "cross-lint", "minutes": 35, "reason": "12 minutes on average, 26 at most"},
    {"rule": "extra-workflow", "workflow": ".github/workflows/preview.yml", "reason": "publishes the preview, tests nothing"}
  ]
}
```

| Key | Value |
|---|---|
| `version` | `2` |
| `trunk` | Optional. The default branch, when it is not `main`. Never `develop` |
| `quick`, `full` | The workflow of pull requests to `develop`, and the one of promotions: two different `.github/workflows/*.yml`. Both, or neither when the repository has no CI |
| `promotion_checks` | Required with `full`, refused without it: the job names GitHub shows for the summaries of `full`. Not `post-commit`, `ci-develop`, `flow-promotion` nor `flow-admission` |
| `exceptions` | Optional list, one object for each deviation from the model |

Any other key, or a key written twice, is refused. An exception holds `rule`, a
one-line `reason`, and exactly the keys of its rule:

| `rule` | Other keys | Allows |
|---|---|---|
| `extra-workflow` | `workflow` | This workflow, neither `quick` nor `full`, starts on a pull request |
| `events` | `workflow` (`quick` or `full`) | It starts on more events than the ones of the model, never on fewer |
| `summary-needs` | `workflow` (`quick` or `full`), `job` | Its summary does not wait for this job |
| `timeout` | `job`, `minutes` (31 to 360) | This job of `quick` may run up to `minutes` |
| `continue-on-error` | `job` | This job of `quick` or `full`, its steps and what it calls may carry `continue-on-error` |

`job` is the id of the job in the file, not its displayed name.
`flow_policy.exceptions(policy, rule, ...)` reads them.

**Which policy.** The one of the trunk: a commit cannot change the rules it is
judged by. When the trunk holds none, or a version 1, the repository is being
enrolled and the promoted commit's is read. The promoted commit must hold a
valid version 2 policy in both cases.

**The enrolment pull request.** It goes to `develop` with the policy, the
workflows and, as `.github/workflows/post-commit.yml`, a copy of
`stub/post-commit-v2.yml`, whose `block-merge` moves a stray pull request to
`develop`. A private repository keeps the `runs-on` its two jobs have. Policy and
stub go in the same pull request, from any branch but `chore/post-commit`, which is
the one of `enforce.sh`: until the policy is on `develop`, `enforce.sh` holds the
branches to `stub/post-commit.yml`, and it leaves the pull request alone. Without
that file, it opens a sync once the policy is there.

**What merges.** All of it, whether or not GitHub has rules on the repository:

- the App opened the pull request, from its own repository, and the branch bears
  the name of its head;
- `develop` can reach that commit, and the trunk is where it was when the pull
  request was opened;
- the last run of `full` for this promotion succeeded, each name of
  `promotion_checks` being one job at success. Without `full`, `post-commit`
  alone decides, and a run of an undeclared workflow refuses the promotion;
- `post-commit` is one job, at success.

The merge names its method, `merge`, and the head it expects. No label is read.
A changed workflow or policy needs none either: the administrator's promotion is
the gate on those files, and `changed_ci_files` lists them.

| Outcome | Meaning | Status `flow-promotion` |
|---|---|---|
| `ready` | It may merge now | success |
| `waiting` | A run is absent or going on, or GitHub has not computed the merge | pending |
| `red` | A job failed, timed out or was cancelled: "re-run failed jobs" may clear it | failure |
| `refused` | No new run clears it: a skipped, neutral, missing or duplicated check, a moved trunk, a conflict, an invalid policy, a merge GitHub refuses. It takes another promotion | failure |
| `merged` | Done | success; failure when somebody else than the App merged it |

`refused` wins over `waiting`, which wins over `red`: failed jobs run again only
once the run is over. In a red run, a skipped or missing summary counts as red.

**A trunk that moves during the merge.** With the rules on, the App alone updates
the trunk. Where GitHub refuses rules, anybody may push to it, and GitHub's merge
does not take the base it expects. There the App writes the merge commit itself,
with the tree of the trial merge that the CI tested, and moves the trunk to it
naming the commit it expects there: GitHub refuses when the trunk has moved, and
shows the pull request as merged otherwise. A promotion that a person merged is said red on its pull
request: the App merges what is proved, and only that.

**Renaming a promotion check** takes two promotions, since the trunk still asks
for the old name: first the workflow reports both names and the policy asks for
the new one, then the old name goes. During the first one the old summary is an
ordinary job: the new one lists it in its `needs`, and its condition becomes
`always() && needs.<first job>.result == 'success'`. The same holds for the path
of `full`: the old file takes an `extra-workflow` exception until the second.

**Branch rules.** `rules.py` installs three rulesets, always on the repository,
never on its organization:

| Ruleset | Branch | Holds |
|---|---|---|
| `promotion-develop` | `develop` | Pull request, `post-commit`, `ci-develop` when the policy names `quick`; no deletion, no force push. GitHub merges |
| `promotion-trunk` | the trunk | Pull request, merge commits only, `post-commit`, `flow-promotion` from the App, the `promotion_checks`; no deletion, no force push |
| `promotion-writer` | the trunk | Updates by the App alone, through a pull request |

Neither branch asks for an approval, resolved conversations or an up-to-date
branch. `install` also allows merge commits, and first of all cuts `develop` from
the trunk when it is missing. When GitHub refuses that branch nothing is changed
and the state is `blocked`: an administrator creates it, then runs it again.

It replaces what would hold a promotion back: another required check, squash
only, required conversations or approvals, an up-to-date branch, signed commits,
any rule it does not know, and what refuses the creation of a `promote/` branch. A
ruleset for `develop` or the trunk alone is disabled; one that also covers other
branches keeps them and excludes the ones it is in the way of; a classic branch protection is deleted. Tags, other branches and whatever does
not block, the `post-commit` ruleset included, stay as they are. An organization
ruleset is reported as a blocker: only its administrator can change it. A classic
protection of `promote/*` is not read: if it refuses the branch, the command stops
and says that a branch rule may be the cause.

The former rules are saved first, as JSON in a comment on the enrolment pull
request. That copy is never replaced; a former rule that appears later is saved
in a comment of its own before it goes. A copy counts when the App or an
administrator wrote it and it reads back whole. Without a pull request to save
them on, nothing former is changed, the merge setting included, and the state is
`blocked`. The version 1 rulesets
(`flow-develop`, `flow-main`, `flow-writer`) are former rules like the others. The
three names above belong to this program: a difference in one of them is a drift,
which the daily run repairs without a copy.

- With a CI, or from version 1, the first promotion installs the rules. Coming from
  version 1, see `ci-develop` green on the enrolment pull request before it enters
  `develop`: version 1 does not wait for it, and leaves the repository as soon as
  `develop` holds version 2. If it entered red, or with a policy that is refused,
  nothing can enter `develop` any more: an administrator disables `flow-develop`
  and `flow-writer`, merges the correction, sets both active again, and gives the
  command.
- Without a CI, once the policy is on the trunk:
  `python3 flow/rules.py --repository owner/name --saved-on <pull request> --apply`
- The daily run keeps them once the trunk holds a version 2 policy. A `blocked`
  repository makes it red; the command above clears it. It visits no fork:
  `bash scripts/enforce.sh --flow --apply owner/fork` does it by hand, and each
  promotion puts the rules back.
- Where GitHub refuses rules for the plan, the state is `not-locked`.

**Going back**, by an administrator, in one sitting: the daily run undoes it
halfway.

1. Disable the three `promotion-*` rulesets and the `post-commit` one, whose check
   refuses any change that takes the policy away.
2. Push to the trunk, without a pull request, a commit that removes the policy. On a
   repository that was on version 1 (post-commit, ktn-linter), it puts back the
   version 1 policy and every file its `managed_files` pins instead, and the same
   goes to `develop`: the version 1 controller skips a repository whose `develop`
   holds version 2, and its rules would then wait for ever.
3. Set `post-commit` active again.
4. Put the former rules back, from every saved comment of the enrolment pull
   request: the first, and those of the rules that appeared later. Each ruleset
   they hold was active: set it to `active` if it is now disabled, or
   `PUT repos/{repo}/rulesets/{id}` with the saved `conditions` alone if a branch
   was excluded from it. The `promotion-*` ones stay disabled.
5. For each branch under `branch_protection` in any of these comments, `PUT
   repos/{repo}/branches/{branch}/protection` with its `protection` object, as it
   is; when its `required_signatures` is true, `POST` to
   `repos/{repo}/branches/{branch}/protection/required_signatures`.
6. When the first comment holds `"allow_merge_commit": false`, `PATCH repos/{repo}`
   with it.

**Where the fleet stands.** `bash scripts/enforce.sh --audit --all` prints one
state per repository, forks and empty ones included:

| State | Meaning |
|---|---|
| `enrolled` | The default branch holds a valid policy, of version 1 or 2 |
| `not-locked` | The same, but GitHub refuses rules on this repository |
| `not-enrolled` | No policy there, or one that is refused; the line says why |
| `empty` | No commit yet |
| `security-fork` | The private fork of a security advisory, where no CI runs |

`error:*` means the audit could not tell, and it exits 1.

**Public logs.** Inside GitHub Actions, whose logs and summaries are public here,
`enforce.sh`, `flow_fleet.py` and `flow_guarantee.py` name public repositories
only. The others, unreadable ones included, are counted by state, without name,
pull request or message from GitHub. Their errors still make the run red, with
the command that shows the detail: run by hand, everything is named. A new
output goes through `conceal` and `reveal` in `enforce.sh`, `PublicLog` in
Python. Targets typed when starting a workflow by hand are printed by GitHub
itself: for a private repository, run the command by hand instead.

### What the check refuses

The `post-commit` check reads the policy of the **base branch**, at its tip. With
a version 2 there, each line below turns a pull request red. When only the pull
request brings a version 2, the same findings are warnings: the repository is
being enrolled. Everywhere else the check says nothing.

| Rule | Refused | Way out |
|---|---|---|
| `policy` | The policy the pull request leaves is absent or invalid | Correct it |
| `trunk-source` | A pull request to the trunk that is not from a `promote/` branch of the repository | `block-merge` moves it to `develop`, unless it is a draft or comes from a fork: then `gh pr edit N --base develop`. In both cases, `gh pr ready --undo N && gh pr ready N` starts its checks |
| `trunk-commit` | The trunk holds a commit `develop` cannot reach, other than a merge whose second parent it reaches: that one is a promotion | Merge the trunk into a branch cut from `develop`. Its pull request to `develop` is let through; merge it with a merge commit |
| `trunk-commit` | `develop` does not exist | The one finding about branches: create it from the trunk with the command it gives. Nothing is moved |
| `skip-ci` | A pull request to `develop` whose title or a commit message tells GitHub to skip the CI (`[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]`, `[actions skip]`, a `skip-checks: true` line) | Take it out, then `gh pr ready --undo N && gh pr ready N` |
| `new-commit` | A push to a pull request to `develop` already marked ready, unless a `quick` run is listed on the pushed commit (see below) | `gh pr ready --undo N && gh pr ready N` |
| `extra-workflow` | Another workflow starts on `pull_request` or `pull_request_target` | Move its jobs, or an exception |
| `events` | `quick` or `full` starts on other events than the ones below | An exception allows more events, never fewer, and never `pull_request_target` on `full`: the guard of its first job lets that event through |
| `summary` | A summary is missing, held by two jobs, a matrix or a called workflow, or has another condition than `always()` | |
| `summary-needs` | No summary of the workflow lists this job in its `needs` | List it, or an exception |
| `timeout` | A job of `quick` without `timeout-minutes`, or above 30 | Shorten it, move it to `full`, or an exception |
| `continue-on-error` | A job or a step of `quick`, `full` or a workflow of this repository they call, with any value but `false` | Remove it, or an exception on the job of `quick` or `full` |
| `full-guard` | `full` has no first job that fails for anything but a promotion, or a job that does not need it, directly or not | Copy the one below |
| `pinned` | A `uses` of a workflow or of an `action.yml` / `action.yaml` under `.github` that is neither `./…`, `owner/repo[/path]@<40 hex>` nor `docker://image@sha256:<64 hex>` | Pin it, the version in a comment. No exception |
| `workflow` | `quick` or `full` does not exist, or a workflow or an action file cannot be read | |

**A push judged late.** GitHub may queue the `ready_for_review` of a
`gh pr ready --undo N && gh pr ready N` before the `synchronize` of the push just
made: that one then cancels it and is judged last. The check therefore reads the
runs of the pushed commit and refuses nothing when `quick` has one, which only
`opened`, `reopened` or `ready_for_review` can have started. On a private
repository the read needs `actions: read` in the job's permissions; without it
the refusal stands.

After a push, wait for the gate to start on the new commit before the toggle:

```sh
until [ -n "$(gh run list --commit "$(git rev-parse HEAD)" --workflow post-commit.yml --json databaseId --jq '.[]')" ]
do sleep 5; done && gh pr ready --undo N && gh pr ready N
```

**To add with the next change of the stub**, not on its own: `actions: read` on
the `post-commit` job of `stub/post-commit-v2.yml`, so that private repositories
get the same reading.

**Skipped CI.** GitHub starts no `pull_request` workflow when the message of the
head commit holds one of the `skip-ci` strings, and a promotion's head is a commit
of `develop`, whose merge commit carries the title of its pull request. The check
reads them when it runs: it does not run again when only the title changes, and it
does not run at all when the head commit itself holds one, which the required
check then shows as missing. The body of the pull request is not read: leave the
merge commit message of the repository on its default, the title.

The workflows and the policy are judged as a merge would leave them, so a branch
cut before the last change of `develop` is not blamed for it. `new-commit` does
not apply without a `quick`: there is no run to start again.

**Pinned actions.** `pinned` has no exception in the policy. One use is let
through, written in the code: `kodflow/post-commit@main`, in
`.github/workflows/post-commit.yml` alone.

**Called workflows.** A job that calls a workflow cannot carry
`timeout-minutes`. When it calls one of this repository (`./.github/workflows/…`),
every job of that workflow must carry its own, under the same limit; a `timeout`
exception names the calling job and holds for them all. A workflow of another
repository cannot be read from here: it always takes the exception.

**Several summaries in `full`.** Each name of `promotion_checks` is required, so
a job needs to be in the `needs` of one of them only.

**What the runner needs.** git, bash, and for a version 2 repository git 2.38 and
python3 3.10, or later. PyYAML, when it is missing, is installed for the run,
pinned by hash, on Linux with Python 3.10 to 3.14; on any other runner, install it
yourself. What the check cannot get or read refuses the pull request.

### Writing `quick` and `full`

`quick` starts on a pull request to `develop`: `opened`, `reopened`,
`ready_for_review`. `full` starts on a pull request to the trunk: `opened`,
`reopened`. Neither starts on `synchronize`, neither has a `paths` filter, which
would leave a required check pending for ever. Other events are free (`push` with
named branches, `workflow_dispatch`, `schedule`).

A change of base starts nothing, the one GitHub makes when the branch under a
stacked pull request is merged and deleted included. `ci-develop` is then missing:
`gh pr ready --undo N && gh pr ready N` starts it.

A complete `quick.yml`:

<!-- example: quick -->
```yaml
name: quick
on:
  pull_request:
    branches: [develop]
    types: [opened, reopened, ready_for_review]
permissions:
  contents: read
concurrency:
  group: quick-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  test:
    # On a draft only the summary runs, and it is red.
    if: ${{ !github.event.pull_request.draft }}
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - run: make test
  ci-develop:
    if: always()
    needs: [test]
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - name: every job succeeded
        env:
          NEEDS: ${{ toJSON(needs) }}
        run: jq -e 'length > 0 and all(.[]; .result == "success")' <<< "$NEEDS"
```

The check cannot prove what a summary does with its results. It must be red when
a job failed, was cancelled or was skipped, a draft included: GitHub shows the
verdict of the draft until the next run reports. A repository that selects its
jobs accepts a skipped one only when the selector said so, and must then refuse
the draft in so many words, for example with
`[ "${{ github.event.pull_request.draft }}" != true ]` as its first step.

A complete `ci.yml`, for `"full": ".github/workflows/ci.yml"` and
`"promotion_checks": ["ci-main"]`:

<!-- example: full -->
```yaml
name: ci
on:
  pull_request:
    branches: [main]
    types: [opened, reopened]
permissions:
  contents: read
jobs:
  promotion:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - name: only a promotion
        if: >-
          github.event_name == 'pull_request'
          && !(startsWith(github.head_ref, 'promote/')
          && github.event.pull_request.head.repo.full_name == github.repository)
        run: |
          echo "::error::this pull request is not a promotion: it goes to develop"
          exit 1
  test:
    needs: [promotion]
    runs-on: ubuntu-latest
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - run: make test-all
  ci-main:
    if: always()
    needs: [promotion, test]
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - name: every job succeeded
        env:
          NEEDS: ${{ toJSON(needs) }}
        run: jq -e 'length > 0 and all(.[]; .result == "success")' <<< "$NEEDS"
```

The check accepts the condition of the first job as written above, with or without
its `event_name` part, whatever the spaces and with or without `${{ }}`: nothing
else. Its `run` is `echo` lines, each of one quoted text without `$`, then
`exit 1`. That step is the first of its job, whose own `if` is absent or
`always()`. Summaries apart, another job may use `always()` only if it needs the
first one and its condition adds `&& needs.<first job>.result == 'success'`.

**CodeRabbit.** It reviews the pull requests to `develop`, and by default reads
the default branch only. The pull request that brings the policy sets this in
`.coderabbit.local.yaml`; when the file already exists, only `reviews` is added to
it:

```yaml
inheritance: true
reviews:
  auto_review:
    enabled: true
    base_branches: ["^develop$"]
```

and carries the `.coderabbit.yaml` rendered from it, the only file CodeRabbit
reads:

```bash
python3 scripts/coderabbit.py render --root stub/coderabbit --owner <owner> \
    --local <repository>/.coderabbit.local.yaml > <repository>/.coderabbit.yaml
```

**Syncs.** Once `develop` holds a version 2, `enforce.sh` compares `stub/post-commit-v2.yml`, the
runner-template stubs and `.coderabbit.yaml` with `develop` and opens its pull
requests there. An open one that is behind, or still on the trunk, is closed and
replaced: opening it is what starts its checks.

### The command

```sh
bash scripts/promote.sh owner/name
```

It starts `promote.yml` in this repository as you, prints the run, then where to
find the pull request. Nothing else is asked: a green promotion merges by itself, deploying
repositories included.

| Step | On a person's command | On the run that takes over |
|---|---|---|
| 1 | The person is an administrator of the target, or nothing is done and the run in progress goes on. So is whoever runs an old run again | The App opened the pull request it was given as a promotion, or the run stops |
| 2 | A red left on the trunk by the last promotion, or by one merged in the last 24 hours, is reported, if it was not | |
| 3 | An open promotion, neither red nor refused, is followed | |
| 4 | `develop` holds a valid version 2 policy, is ahead of the trunk, and its last pull request has a green `ci-develop` when the policy names `quick`, or [nothing of it is left](#a-quick-run-github-no-longer-keeps) | |
| 5 | First promotion: the former rules are saved on the pull request that brought the policy to `develop`, and replaced. Later ones: the rules are brought in line with the policy of the trunk. A rule only a person can lift stops the command | |
| 6 | A red or refused promotion is closed, its branch deleted | |
| 7 | `promote/<12 characters>` is created at the tip of `develop`, and the App opens the pull request | |
| 8 | It is looked at every minute until it is merged, red, refused or closed | the same |
| 9 | Once it is merged, its branch is deleted and the runs of that push on the trunk are watched | the same |

A step that fails stops the command there: a red promotion stays open when
`develop` cannot be promoted. A command replaces the run in progress, so it also
follows the open promotion, and those merged before it until they are reported. When
it stops before that, it starts a run that does. When it finds nothing new to
promote, it follows the last one if its report is still due, and otherwise ends red
saying so. After 50 minutes the run starts itself again with the
number of the pull request, since the App's token lasts an hour. That run only
follows: it never opens nor closes a promotion. When the checks have not started
30 minutes after the last opening, the promotion counts as refused; a run that waits
for a machine has started.

### A quick run GitHub no longer keeps

GitHub deletes runs and their jobs after the retention set for them, so step 4
tells "absent" from "not green". A `ci-develop` that is there and is not a
success (job or, without a run, commit status: red, cancelled, skipped, pending,
queued) stops the command, as does a run that lists no `ci-develop`. When no
quick run and no `ci-develop` status is listed on the head of that pull request,
the command goes on, warns in its log and in the body of the promotion, and
names the pull request: the full run tests the promoted commit, so nothing enters
the trunk untested. This also covers a quick run that never started, which
cannot be told apart. An error of GitHub, or a list not read to its end, is not
an absence: the command stops.

The red comment of a promotion never says "never run by the quick lane" about
jobs of a run that is gone. What the push of a merged promotion started on the
trunk is judged on the runs GitHub still lists: a red that GitHub deleted before
anybody looked is no longer said.

**What it says, and where.** A red or refused promotion gets one comment per
attempt. It mentions the person, gives the reason, links the red jobs, names those the
quick lane never ran, and lists the pull requests since the last promotion.
A publication that ends red gets one too: the push of the merge, and the
workflows that start within two minutes of the end of one of its runs
(`workflow_run`). A run that waits for an approval is not waited for. A deployment
that the push of a later promotion cancelled is said red too, and two promotions
merged within two minutes may each report a release of the other. The logs are public:
for a private target they hold its name and the outcome only.

**After a red.** If a machine failed, "Re-run failed jobs" on the pull request,
then the same command: it follows the same commit. Otherwise correct it on
`develop`, then the same command: it closes that promotion and takes the new tip.
Closing the pull request abandons it; when no run follows it any more, its branch
stays until somebody deletes it.

**The run is green** only when the promotion is merged and what it published is
green, or when another run has taken over. Each error of GitHub is tried five
times; then the run is red, and the pull request says that nobody follows it any
more. A newer command for the same target replaces the run in progress, and
follows the same promotion. The daily `enforce` run is red while a promotion has
been open for more than a day, on a fork excepted.

**The App's token**, limited to the target:

| Permission | For |
|---|---|
| `metadata: read` (implied) | the repository, the person's permission |
| `contents: write` | reading commits and the policy, the branch, the merge |
| `workflows: write` | a branch or a merge that carries changed workflow files |
| `pull-requests: write` | opening, closing, commenting |
| `actions: read` | runs and jobs |
| `statuses: write` | `flow-promotion` |
| `administration: write` | the rules of step 5; only in the token of steps 1 to 7 |

**When the command itself is broken**, run the repaired one before it is merged:
`bash scripts/promote.sh owner/name --ref <branch of post-commit>`. The runs that take
over stay on that branch, or on the default one when it is gone.

# Version 1

The existing post-commit identity, secret and content gate stays mandatory.
The flow controller adds the common branch contract while retaining each
project's actual CI commands, runners, matrices and dependencies.

| Target | Validation | Admission |
|---|---|---|
| develop | Selected lint/unit jobs report real results | Red lint/unit is allowed, unless `integration_checks` names the job; governance, conflicts, review budget and promotion freeze still block |
| main | Complete existing CI, including lint/unit and heavy tests | Only same-repository develop promotions, successful CI and, unless `promotion_review` is `false`, current review evidence |

The GitHub default branch stays main. Feature PRs mistakenly targeting main are
retargeted to develop. No rebase or up-to-date-base requirement is imposed on
develop; conflicts must be resolved. Promotions use merge commits.

## Admission and correction reserve

Apply `flow:merge` to request a merge. Its latest application must be by an
account with write/maintain/admin permission. The central controller polls the
enrolled fleet every five minutes or runs on demand through flow-control.
GitHub schedules can be delayed; this is not a five-minute SLA.

Only the kodflow-ci App can merge through flow-writer. Its bypass applies only
to that update restriction, never the separate CI/PR rules. The controller
rechecks live SHA values, merge intent, freeze and every exception label the
evaluation relied on (`flow:policy` and `flow:volume` for an administrator,
`flow:correction`) before merging, and pins the requested head SHA in the API.

### One run, several merges

A run snapshots the open pull requests: promotions first, then features
rotated by the run number. Each evaluation fetches main and develop again into
one bare repository per run, so a feature is simulated against develop's
current tip, and a merge this run made must be in that fetch
(`merge-not-visible` otherwise). At most 10 merges per repository; the fleet
shares a 20-minute budget. A result is recorded before its PR is evaluated, so
a merge is reported even when a later step fails.

- **develop**: `mergeable` is ignored; the merge-tree against develop decides.
  Required checks are read from statuses and from the Actions jobs of the
  head's `pull_request` runs (the App has no Checks: read), the qualification
  workflow excluded. A job name two workflows report, a context pinned to
  another App, or a 403 is `required-checks-unreadable`: nothing is merged.
- **main**: a promotion keeps `mergeable` and `base-changed`; afterwards
  develop is restored if deleted, and main's policy is read again.

| Verdict | Run |
|---|---|
| `error:<type>` on one PR, before any merge of it | goes on |
| `merge-refused-<403/404/405/409/422>` | goes on |
| `merge-outcome-unknown`, or an error after a merge | repository stops |
| `budget-exhausted`, `merge-cap-reached` (`not_evaluated`) | repository stops |

Whatever stops a PR short of its merge sets its status back to pending.

A ready develop → main promotion freezes feature admission. A writer may label
a repair `flow:correction`. Corrections can use the reserve between soft and hard
limits. New functionality stops at the soft boundary. Outside a freeze,
equal/decreasing-volume changes remain possible after that boundary. An already
oversized branch may recover without increasing any dimension, but cannot be
promoted above a hard limit.

### Volume exception for one pull request

`flow:volume` lifts the volume ceilings of the pull request that carries it:
soft, hard and the no-growth rule of an oversized develop, and the hard limit of
a promotion. Its latest application must be by an administrator; applied by
anyone else it has no effect. It is checked again right before the merge, so
removing it stops the merge.

It lifts nothing else. Managed files, conflicts, the promotion freeze, required
checks, promotion CI, current review evidence and `flow:merge` still decide.
During a freeze the pull request also needs `flow:correction`.

It does not propagate. The promotion that carries such a change needs its own
`flow:volume` when it exceeds a hard limit, and until develop is back below the
hard limits, other pull requests that grow a measure are refused. An exception
that was needed reads `volume-exception`, with the exceeded measures in the
run's result. When the volume fits, the label is ignored and the verdict is the
ordinary one. Like `flow:policy`, the label covers the pull request, not one
head: commits pushed after it was applied are covered too.

### Promotions qualified by the CI alone

A project may decide that a promotion needs no review, in its
`.github/flow-policy.json`:

```json
"promotion_review": false
```

The key is an optional boolean; absent means `true`, and nothing changes. The
volume ceilings exist only to keep a promotion readable by its reviewer, so
`false` removes both, and no volume is measured.

- **main**: no review is requested, no review evidence is read and no
  `flow-anchor` status is posted. Managed files, source, base, head,
  mergeability, the CI receipt, every name of `promotion_checks` at success
  and `flow:merge` still decide. The verdict reads `qualified-by-ci`.
- **develop**: no soft, hard or recovery limit. Managed files, conflicts, the
  promotion freeze, required checks and `flow:merge` still decide. The verdict
  reads `no-volume-ceiling`.

`flow:volume` then has nothing to lift and is not read. `review_after_checks` is
accepted and ignored: there is no request to move. `reviewers` stays required,
because other tools read it. `flow_cli.py simulate` follows the same key.
`flow_rollout.py` rebuilds a policy from `projects.json`, which has no
per-project value for this key: run by hand with `--apply` on a repository whose
profile still matches, it proposes a pull request that drops the key. The daily
run no longer calls it.

### More checks required on develop

By default develop requires two contexts, `post-commit` and `flow-admission`. A
project may require more, in its `.github/flow-policy.json`:

```json
"integration_checks": {"[lint]": 15368}
```

The key is optional; absent, nothing changes. Each entry is the job name GitHub
shows and the App that reports it. The names join the required checks of
`flow-develop`; `flow-main` and `flow-writer` do not change, and a promotion does
not read them. Refused: an empty object, the contexts the flow sets itself
(`post-commit`, `flow-admission`, `flow-promotion`), the names in
`promotion_checks`, the raw name of a matrix (`${{ … }}`), and any App but GitHub
Actions (15368): the controller cannot read a check pinned to another one.

- **What passes**: the latest job of that name on the head, at success or
  neutral. Red reads `required-checks-failed`; absent or running,
  `required-checks-pending`. A skipped job is ignored, in a new run as in a new
  attempt, so it neither hides an earlier red nor counts as a green: GitHub alone
  would accept it. A job copied by a partial re-run keeps its original place.
- **Which job**: one that a `pull_request` run reports on every pull request to
  develop. It must be the only job of that name, in a single workflow
  (`required-checks-unreadable` otherwise). List that workflow in
  `managed_files`, or a pull request may empty it without `flow:policy`. Behind a
  `paths` filter, the other pull requests would wait forever. Nothing checks that
  the job exists: see it green on develop first.
- **Not the qualification workflow**: it is never read for develop. If it has a
  job of the same name, a pull request opened against main by mistake and
  retargeted carries both, and GitHub may refuse it until a new commit.
- **Before merging it**: a refused value on `main` stops the controller for that
  project, repairs included. Run
  `python flow/flow_cli.py rulesets --policy .github/flow-policy.json` first. For
  a repository of an organization, add `--organization-repositories <name>`,
  without the owner: only then does the command refuse the key as the daily run
  would.
- **When**: the policy is read on the project's `main`. Once the key is there and
  each branch holds the files its own policy pins, the daily `enforce.yml` run installs
  the rule by itself: approve the key before promoting it. Until then nothing
  more is required, and the controller does not say so.
- **Going back**: remove the key and promote. The next daily run, or
  `flow_guarantee.py --apply`, restores the two contexts. The pull request that
  removes the key needs the check too: if it can no longer pass, an administrator
  first removes it from the `flow-develop` ruleset, and that pull request must
  enter develop before the next daily run puts it back. The promotion does not
  read it; other pull requests to develop wait until the promotion and the daily
  run after it.
- **Organizations**: an organization ruleset is shared between repositories, so
  the key is refused there and that repository's rules are left as they are, with
  an error in the run. Repository rulesets, the fallback, accept it.

As with `promotion_review`, `projects.json` has no value for this key:
`flow_rollout.py --apply`, run by hand, proposes a pull request that drops it.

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

GitHub may recreate the trial merge commit of an unchanged pull request, for
example when it leaves draft: the SHA changes, the content does not. The receipt
then still counts if the commit it names and the current trial commit have the
same tree, and if each has exactly two parents, the base then the head of the
pull request. Trees and parents are read from GitHub, never from the receipt.
PR, head, base, run and attempt stay compared exactly. Anything else, an
unreadable commit or an API error included, reads `stale-validation`. When the
SHA is unchanged, no commit is read.

"Re-run failed jobs" raises the attempt without running the candidate job again.
The controller then reads the receipt of the highest attempt up to the current
one, `flow-candidate-<n>`. Exactly one artifact must have that name, and the
receipt must name the same attempt, run, PR, head and base, and a trial commit
that still stands as above. Job results always come from the current attempt,
which lists the jobs carried over. With `external_e2e`, a partial re-run is
refused unless the dispatch job runs again: re-run all jobs.

For agent, the controller also waits for the trusted `e2e/runner-template`
aggregate on the merge SHA of the accepted receipt, the commit the CI tested,
even if GitHub has recreated it since. It verifies the external workflow run and
its freshness against the current CI attempt. Dispatch acceptance is insufficient.
An explicitly skipped dispatch is accepted only when the authored change detector
determined that no family needed building. External checkouts use the merge SHA.

Agent's project graph validator reads the preserved authored workflow under
.github/flow-source; it continues validating project-owned tables and their graph.
The generated wrapper graph is guarded by managed-file hashes and migration tests.
Validator source drift blocks rollout until the pinned profile is reviewed.

After all CI succeeds and the diff fits hard limits (or an administrator's
`flow:volume` lifts them), the controller requests
one full CodeRabbit review per head/base pair. Vendor push
triggers are disabled. Polling does not repeat requests or enable paid overflow.

A project may ask for that review earlier by naming, in its
`.github/flow-policy.json`, the promotion checks after which it is requested:

```json
"review_after_checks": ["ci-lint", "ci-unit"]
```

The list is optional, nonempty, unique and a subset of `promotion_checks`.
Absent, nothing changes. Present, the controller reads the qualification run
while it is still running: once the candidate receipt is accepted for the
current pull request, and every named summary has completed with success,
the review is requested, under the same volume condition. Any other
receipt error (stale, missing, invalid) still requests nothing. The option
moves only the request. The promotion stays `validation-running` or
`validation-incomplete`, and so unmergeable, until the run has completed and
every check in `promotion_checks`, `ci-heavy` included, has succeeded.
`flow-main` keeps requiring those checks too. The request carries the same
head/base marker, so the end of CI never posts a second one.

Silence and green commit statuses do not prove a review. Adapters bind completion
to the current head, require reported file coverage and reject quota, partial,
error and unresolved-findings results. Unknown formats stay pending. CodeRabbit's
format was checked against real reviews.

ktn-linter PR 861 exposed CodeRabbit success with description "Review rate
limited" and no submitted review. This is covered by tests.
After quota recovery, an operator may request a review manually using
`@coderabbitai full review`; the controller does not retry paid reviews
continuously.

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
`delete_branch_on_merge` deleted it. `flow/flow_guarantee.py` therefore works
alone once the policy is on main, and the daily run calls nothing else: develop
exists (created from main), `flow-branch-guard` forbids deleting or force-pushing
develop and main with no bypass, merge commits are allowed, the `flow:*` labels
exist, and flow-develop/flow-main/flow-writer are reconciled as soon as each
branch holds the `managed_files` its own policy pins. The controller also
recreates develop at the promotion head if a merge removed it.

- **Each branch by its own policy**: a CI change that `flow:policy` let into
  develop waits there for its promotion, and is not a drift. A managed file that
  differs from the policy beside it is one, on either branch: the run is red and
  the three rulesets are left as they are. What they require is always read from
  main's policy, so a change on develop loosens nothing before its promotion.
- **Rules by what the policy sets**: a field GitHub adds to a rule is ignored. One
  more or one less bypass actor, branch, rule or required check is a drift, and
  is repaired.
- **A plan without rulesets**: the result says `"rules": "unavailable:plan"` and the
  rest is still guaranteed. It is a state, not a failure.
- **Before installation**: `not-installed`, nothing is written, the run stays green.

```sh
python flow/flow_guarantee.py --check -- kodflow/ktn-linter   # drift, exit 1
python flow/flow_guarantee.py --apply -- kodflow/ktn-linter   # repair
```

`scripts/enforce.sh --flow` connects deployment to fleet reconciliation; the
scheduled workflow enables it. It runs the guarantee alone: the generator,
`flow_rollout.py`, is run by hand. Existing callers without the flag keep their
old behavior. Profiles currently cover post-commit, ktn-linter, agent, libprobe
and sdk against inspected workflow blob SHA values. Other repositories report
flow=needs-profile; their job classification is never guessed or called migrated.
Workflow source drift requires a reviewed profile update before the generator can
be run again; the daily run does not read it.

Managed policy/CI changes after enrollment require administrator authorization
through `flow:policy` on their integration PR and promotion. Ordinary feature PRs
cannot silently remove required producers or change review exclusions.

Without the label, a pull request to develop must leave every managed file as
develop has it: in the simulated merge, same mode and content, or absent on both
sides. Develop may hold a newer version than main, authorized by an earlier
`flow:policy`; putting back main's version, or an intermediate one, is refused.
A pull request in conflict reads `merge-conflict`: its managed files are judged
once it merges cleanly. A promotion is compared with the hashes pinned in main's
policy, and needs the label for any file that differs.

With a valid `flow:policy`, a managed file may be deleted, on both targets.
`.github/flow-policy.json` itself may not. An API error other than a 404 refuses.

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
