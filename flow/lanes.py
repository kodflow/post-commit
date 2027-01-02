"""The lane rule of the post-commit check, for a repository on a version 2 policy.

scripts/lanes.sh calls it in the checkout of a pull request's head, with full
history. It reads git and nothing else: no network, no token.

The base branch says whether the rule applies. When it holds a version 2
policy, a deviation is a refusal. When only the pull request brings one, the
repository is being enrolled and the same findings are warnings. Otherwise
there is nothing to say.

What is judged is what a merge would give, as git computes it: a branch cut
before the last change of develop is not blamed for the files it never touched.
"""

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field

if os.environ.get("LANES_YAML_DIR"):
    sys.path.append(os.environ["LANES_YAML_DIR"])
import yaml

from flow_policy import (POLICY_PATH, PROMOTION_PREFIX, QUICK_JOB_MINUTES, SKIPS_CI, STUB_WORKFLOW, exceptions,
                         parse_policy_v2, policy_version, trunk_branch)

DEVELOP = "develop"
WORKFLOWS = ".github/workflows/"
ACTION_FILES = ("action.yml", "action.yaml")
# What a `uses` may be: a path of the repository, or something named by its content.
PINNED = re.compile(r"\./.*|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[^@\s]+)?@[0-9a-f]{40}|docker://[^@\s]+@sha256:[0-9a-f]{64}")
# The only exemption, and only in the stub's own file: the gate follows this repository.
UNPINNED_GATE = "kodflow/post-commit@main"
QUICK_SUMMARY = "ci-develop"
QUICK_TYPES = ("opened", "reopened", "ready_for_review")
FULL_TYPES = ("opened", "reopened")
# block-merge looks for this exact line, first in the report.
MOVE_MARKER = "<!-- post-commit-lanes: move-to-develop -->"
README = "https://github.com/kodflow/post-commit/blob/main/flow/README.md#writing-quick-and-full"
MAX_COMMITS = 10


class Unreadable(ValueError):
    """A file whose meaning this check does not know."""


@dataclass(frozen=True)
class Pull:
    number: str
    action: str
    draft: bool
    base: str          # branch names
    head: str
    head_repo: str
    repo: str
    base_rev: str      # revisions of the checkout
    head_rev: str
    title: str = ""

    @property
    def own(self):
        return self.head_repo == self.repo

    @property
    def ready_command(self):
        return f"gh pr ready --undo {self.number} && gh pr ready {self.number}"


@dataclass
class Findings:
    items: list = field(default_factory=list)
    move: bool = False

    def add(self, rule, text):
        self.items.append((rule, " ".join(text.split())))


# --- git ----------------------------------------------------------------------

def git(*arguments, check=True):
    done = subprocess.run(["git", *arguments], capture_output=True)
    if check and done.returncode:
        raise RuntimeError(f"git {arguments[0]}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout if done.returncode == 0 else None


def commit(revision):
    found = git("rev-parse", "--verify", "--quiet", revision + "^{commit}", check=False)
    return found.decode().strip() if found else None


def is_workflow(path):
    """Whether GitHub reads it as a workflow: directly in the folder."""
    return (path.startswith(WORKFLOWS) and "/" not in path[len(WORKFLOWS):]
            and path.endswith((".yml", ".yaml")))


def is_action(path):
    return path.startswith(".github/") and path.rsplit("/", 1)[-1] in ACTION_FILES and not is_workflow(path)


def tree_files(revision):
    """{path: blob} of the policy, of the workflows and of the action files under .github."""
    found = {}
    if revision is None:
        return found
    for entry in git("ls-tree", "-r", "-z", revision, "--", ".github/").decode(errors="replace").split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            _, kind, blob = meta.split()
            if kind == "blob" and (path == POLICY_PATH or is_workflow(path) or is_action(path)):
                found[path] = blob
    return found


def merged_files(base_rev, head_rev):
    """{path: bytes}: these files as GitHub's merge of the head into the base leaves
    them. In a conflict the head's stands: GitHub does not merge before the author
    has settled it, and this runs again then."""
    done = subprocess.run(["git", "merge-tree", "--write-tree", "--allow-unrelated-histories", "--no-messages",
                           "--name-only", "-z", base_rev, head_rev], capture_output=True)
    if done.returncode not in (0, 1):
        raise RuntimeError(f"git merge-tree: {done.stderr.decode(errors='replace').strip()}")
    tree, *conflicts = done.stdout.decode(errors="replace").rstrip("\0").split("\0")
    found = tree_files(tree)
    if conflicts:
        ours = tree_files(head_rev)
        for path in conflicts:
            found.pop(path, None)
            if path in ours:
                found[path] = ours[path]
    return {path: blob_bytes(blob) for path, blob in found.items()}


def blob_bytes(blob):
    return git("cat-file", "blob", blob)


# --- branches -----------------------------------------------------------------

def check_source(pull, trunk, found):
    if pull.base != trunk or (pull.own and pull.head.startswith(PROMOTION_PREFIX)):
        return
    if pull.own and pull.head == DEVELOP:
        found.add("trunk-source", f"`{trunk}` only takes a `promote/` branch, not `{DEVELOP}` itself: close this pull "
                  "request and order a promotion.")
        return
    found.move = pull.own
    found.add("trunk-source", f"`{trunk}` only takes a promotion, from a `promote/` branch of this repository. This pull "
              f"request goes to `{DEVELOP}`: `gh pr edit {pull.number} --base {DEVELOP}`, unless it is already there, then `{pull.ready_command}` to start its checks.")


def check_trunk_commits(pull, trunk, found):
    """The trunk holds nothing develop cannot reach, but the merges promotions leave."""
    trunk_rev, develop_rev = commit(f"refs/remotes/origin/{trunk}"), commit(f"refs/remotes/origin/{DEVELOP}")
    for name, revision in ((trunk, trunk_rev), (DEVELOP, develop_rev)):
        if revision is None:
            found.add("trunk-commit", f"the branch `{name}` does not exist, and the policy needs it.")
    if not trunk_rev or not develop_rev:
        return
    listed = [line.split() for line in
              git("rev-list", "--parents", trunk_rev, "^" + develop_rev).decode().splitlines()]
    missing = {line[0] for line in listed}
    # Every parent is reachable from the trunk: develop reaches it unless it is listed.
    strays = [line[0] for line in listed if len(line) < 3 or line[2] in missing]
    if strays and pull.base == DEVELOP:
        # The pull request that merges the trunk back is the way out.
        left = set(git("rev-list", trunk_rev, "^" + develop_rev, "^" + pull.head_rev).decode().split())
        strays = [sha for sha in strays if sha in left]
    if not strays:
        return
    shown = ", ".join(f"`{sha[:12]}`" for sha in strays[:MAX_COMMITS])
    if len(strays) > MAX_COMMITS:
        shown += f" and {len(strays) - MAX_COMMITS} more"
    found.add("trunk-commit", f"`{trunk}` holds {len(strays)} commit(s) `{DEVELOP}` cannot reach: {shown}. Merge `{trunk}` "
              f"into a branch cut from `{DEVELOP}`, open its pull request to `{DEVELOP}`, which this rule lets through, and "
              "merge it with a merge commit, never a squash.")


def quick_started(pull, workflow):
    """Whether GitHub lists a run of quick on the head commit. quick does not
    start on a push, so one of its runs says that somebody marked the pull
    request ready, or opened it, on this commit: GitHub may queue that event
    before the one of the push, which is then judged last.

    None when the runs cannot be read: on a private repository the token of
    the job needs actions: read.
    """
    token, api = os.environ.get("LANES_TOKEN"), os.environ.get("GITHUB_API_URL")
    if not token or not api:
        return None
    asked = urllib.request.Request(
        f"{api}/repos/{pull.repo}/actions/runs?head_sha={pull.head_rev}&event=pull_request&per_page=100",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(asked, timeout=10) as answer:
            runs = json.load(answer)["workflow_runs"]
        return any(run["path"].split("@")[0] == workflow for run in runs)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return None


def check_new_commit(pull, policy, files, found):
    # Without quick there is no run to start again.
    if pull.base == DEVELOP and pull.action == "synchronize" and not pull.draft and "quick" in policy:
        # An exception may have it start on a push.
        if exceptions(policy, "events", workflow=policy["quick"]) and starts_on_push(files.get(policy["quick"]), pull.own):
            return
        started = quick_started(pull, policy["quick"])
        if started:
            return
        # Without the runs, a toggle made right after the push cannot be seen.
        unseen = "" if started is False else (" This check could not read the runs of that commit: if you have just "
                                             "marked it ready, wait until this check has started, then toggle again.")
        found.add("new-commit", "a commit was pushed to a pull request already marked ready, and the quick CI does not "
                  f"start on a push. Mark it ready again: `{pull.ready_command}`.{unseen}")


def check_branches(pull, trunk, found):
    """Without develop there is nowhere to move a pull request: that is the one
    thing to say, with what creates it."""
    if commit(f"refs/remotes/origin/{DEVELOP}") or not commit(f"refs/remotes/origin/{trunk}"):
        check_source(pull, trunk, found)
        check_trunk_commits(pull, trunk, found)
        return
    found.add("trunk-commit", f"the branch `{DEVELOP}` does not exist, and the policy needs it. Create it from "
              f"`{trunk}`: `git fetch origin {trunk} && git push origin FETCH_HEAD:refs/heads/{DEVELOP}`, "
              f"then `{pull.ready_command}` to check this pull request again.")


def check_skips(pull, found):
    """A commit of develop, or the title that goes into its merge commit, may
    be the head of a promotion: its full CI would never start."""
    if pull.base != DEVELOP:
        return
    why = ("GitHub starts no workflow for a commit whose message says so, and a promotion of it would wait for a "
           "full CI that never starts.")
    if SKIPS_CI.search(pull.title):
        found.add("skip-ci", f"the title goes into the merge commit on `{DEVELOP}`. {why} Take the instruction out of "
                  f"the title, then `{pull.ready_command}` to check it again.")
    log = git("log", "-z", "--format=%H%n%B", f"{pull.base_rev}..{pull.head_rev}").decode(errors="replace")
    named = [entry.split("\n", 1)[0] for entry in log.split("\0") if SKIPS_CI.search(entry.partition("\n")[2])]
    if named:
        shown = ", ".join(f"`{sha[:12]}`" for sha in named[:MAX_COMMITS])
        found.add("skip-ci", f"commit(s) {shown} tell GitHub to skip the CI. {why} Reword them.")


# --- workflows ----------------------------------------------------------------

class Loader(yaml.BaseLoader):
    """Every scalar as text: `on` stays `on`, 30 stays "30". A key written twice is
    refused, as GitHub refuses it: keeping one would judge half of the file."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.constructor.ConstructorError(
                None, None, f"a key is written twice in the block of line {node.start_mark.line + 1}", node.start_mark)
        return mapping


def load_workflow(raw):
    try:
        document = yaml.load(raw, Loader=Loader)
    except (yaml.YAMLError, UnicodeDecodeError) as error:
        raise Unreadable("not valid YAML: " + str(error).splitlines()[0]) from None
    if not isinstance(document, dict):
        raise Unreadable("not a workflow")
    return document


def as_list(value):
    if isinstance(value, list):
        return value
    return [value] if value not in (None, "") else []


def events(document):
    """{event: its settings}, whichever way `on` is written."""
    declared = document.get("on")
    if isinstance(declared, dict):
        return {name: value if isinstance(value, dict) else {} for name, value in declared.items()}
    return {name: {} for name in as_list(declared) if isinstance(name, str)}


def jobs_of(document):
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs or any(not isinstance(job, dict) for job in jobs.values()):
        raise Unreadable("no readable `jobs`")
    return jobs


def needs_of(job):
    return [name for name in as_list(job.get("needs")) if isinstance(name, str)]


def quoted(names):
    return ", ".join(f"`{name}`" for name in names)


def check_extra(policy, documents, found):
    declared = {policy.get("quick"), policy.get("full"), STUB_WORKFLOW}
    for path, document in documents.items():
        starts = [name for name in ("pull_request", "pull_request_target") if name in events(document)]
        if starts and path not in declared and not exceptions(policy, "extra-workflow", workflow=path):
            found.add("extra-workflow", f"`{path}` starts on {quoted(starts)} and is neither `quick` nor `full`. Move its "
                      f"jobs there, or declare it in `exceptions` of `{POLICY_PATH}` with its reason.")


def check_events(policy, lane, path, document, branch, types, found):
    # An exception adds events, it never takes one of the model away: the syncs of
    # enforce.sh and the promotions count on each of them.
    excepted = exceptions(policy, "events", workflow=path)
    declared, wrong = events(document), []
    settings = declared.get("pull_request")
    if settings is None:
        wrong.append("it does not start on `pull_request`")
    else:
        branches, kinds = as_list(settings.get("branches")), set(map(str, as_list(settings.get("types"))))
        if branches != [branch] and not (excepted and (branch in branches or "branches" not in settings)):
            wrong.append(f"`branches` must {'hold' if excepted else 'be'} `[{branch}]`")
        elif any(str(name).startswith("!") for name in branches):
            wrong.append("`branches` must exclude none")
        if not (kinds >= set(types) if excepted else kinds == set(types)):
            wrong.append(f"`types` must {'hold' if excepted else 'be'} `[{', '.join(types)}]`")
        filters = [key for key in ("branches-ignore", "paths", "paths-ignore") if key in settings]
        if filters:
            wrong.append(f"{quoted(filters)} would leave its summary pending for ever")
    # On full, never: the guard of the first job lets that event through.
    if "pull_request_target" in declared and (lane == "full" or not excepted):
        wrong.append("it starts on `pull_request_target`")
    if "push" in declared and not excepted and pushes_anywhere(declared["push"]):
        wrong.append("its `push` starts at each push of a pull request's branch: name the branches")
    if wrong:
        found.add("events", f"`{path}` ({lane}): " + "; ".join(wrong) + ".")


def starts_on_push(raw, own):
    """Whether a push to a pull request starts it, in so many words. The push of a
    fork starts nothing in this repository."""
    try:
        declared = events(load_workflow(raw or b""))
    except Unreadable:
        return False
    return ("synchronize" in as_list(declared.get("pull_request", {}).get("types"))
            or own and "push" in declared and not declared["push"])


def pushes_anywhere(settings):
    """Whether a push to any branch can start the workflow."""
    branches = as_list(settings.get("branches"))
    if branches:
        return any(set("*?+[") & set(str(name)) for name in branches)
    # With tags alone, a push to a branch starts nothing.
    return "branches-ignore" in settings or not {"tags", "tags-ignore"} & set(settings)


def check_summaries(policy, lane, path, jobs, names, found):
    """The jobs GitHub requires are there, run whatever happens, and between them
    wait for every other job."""
    summaries = {}
    for name in names:
        holders = [key for key, job in jobs.items() if str(job.get("name") or key) == name]
        if len(holders) != 1:
            found.add("summary", f"`{path}` ({lane}): {'no job is' if not holders else 'several jobs are'} named `{name}`, "
                      "the summary GitHub waits for.")
            continue
        key = holders[0]
        summaries[key] = jobs[key]
        if "uses" in jobs[key] or "strategy" in jobs[key]:
            found.add("summary", f"`{path}` ({lane}): `{name}` is a called workflow or a matrix, which GitHub reports under "
                      "another name. Make it a plain job.")
        condition = re.sub(r"\s", "", str(jobs[key].get("if", "")))
        if condition not in ("always()", "${{always()}}"):
            found.add("summary", f"`{path}` ({lane}): the condition of `{name}` must be `if: always()` and nothing else. "
                      "GitHub counts a skipped required check as green.")
    if len(summaries) != len(names):
        return
    waited = {need for job in summaries.values() for need in needs_of(job)}
    left = [key for key in jobs if key not in waited and key not in summaries
            and not exceptions(policy, "summary-needs", workflow=path, job=key)]
    if left:
        found.add("summary-needs", f"`{path}` ({lane}): {quoted(names)} must list {quoted(left)} in `needs`, or its red "
                  "holds nothing.")


def check_timeouts(policy, path, jobs, files, found):
    for key, job in jobs.items():
        allowed = exceptions(policy, "timeout", job=key)
        limit = allowed[0]["minutes"] if allowed else QUICK_JOB_MINUTES
        for label, problem in timeout_problems(key, job, limit, bool(allowed), files, (), set()):
            found.add("timeout", f"`{path}` (quick): job `{label}` {problem}")


def timeout_problems(label, job, limit, excepted, files, callers, seen):
    """(job, what is wrong). A job that calls a workflow of this repository cannot
    carry a limit: each job of that workflow must. Each workflow is read once, by
    the first job that calls it."""
    called = job.get("uses")
    if called is None:
        written = str(job.get("timeout-minutes", ""))
        if not written:
            yield label, f"has no `timeout-minutes`: write one, {limit} at most."
        elif not re.fullmatch(r"[0-9]+(\.[0-9]+)?", written):
            yield label, f"has a `timeout-minutes` that is not a number: write one, {limit} at most."
        elif not 0 < float(written) <= limit:
            yield label, (f"has `timeout-minutes: {written}`: it must be above 0, and {limit} at most. Correct it, move it "
                          "to `full`, or declare a `timeout` exception with its reason.")
        return
    called = str(called)
    if not called.startswith("./"):
        # Another repository's workflow is not in this checkout.
        if not excepted:
            yield label, f"calls `{called}`, whose limits cannot be read here: declare a `timeout` exception for it."
        return
    path = called[2:]
    if path in callers:
        yield label, f"calls `{path}`, which calls itself."
        return
    if path in seen:
        return
    seen.add(path)
    if path not in files:
        yield label, f"calls `{path}`, which does not exist."
        return
    try:
        inner = jobs_of(load_workflow(files[path]))
    except Unreadable as error:
        yield label, f"calls `{path}`: {error}."
        return
    for key, item in inner.items():
        yield from timeout_problems(f"{label} / {key}", item, limit, excepted, files, (*callers, path), seen)


def check_forgiven(policy, lane, path, jobs, files, found):
    for key, job in jobs.items():
        if not exceptions(policy, "continue-on-error", job=key):
            for where in forgiven(key, job, files, set()):
                found.add("continue-on-error", f"`{path}` ({lane}): {where} has `continue-on-error`, so its red blocks "
                          "nothing. Remove it, or declare a `continue-on-error` exception with its reason.")


def forgiven(label, job, files, seen):
    """What carries `continue-on-error` in a job, its steps and the workflows of
    this repository it calls, each workflow read once."""
    if job.get("continue-on-error", "false") != "false":
        yield f"job `{label}`"
    for position, step in enumerate(as_list(job.get("steps")), 1):
        if isinstance(step, dict) and step.get("continue-on-error", "false") != "false":
            yield f"step {position} of job `{label}`"
    called = str(job.get("uses", ""))
    path = called[2:]
    if not called.startswith("./") or path in seen or path not in files:
        return
    seen.add(path)
    try:
        inner = jobs_of(load_workflow(files[path]))
    except Unreadable:
        # check_workflows says so for every workflow.
        return
    for key, item in inner.items():
        yield from forgiven(f"{label} / {key}", item, files, seen)


def uses_of(document, action):
    """Each `uses` GitHub reads: the calling jobs and the steps of a workflow, the
    steps of a composite action."""
    if action:
        holders = [document.get("runs")]
    else:
        jobs = document.get("jobs")
        holders = list(jobs.values()) if isinstance(jobs, dict) else []
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        if not action and "uses" in holder:
            yield holder["uses"]
        for step in as_list(holder.get("steps")):
            if isinstance(step, dict) and "uses" in step:
                yield step["uses"]


def check_pinned(documents, found):
    for path, document in documents.items():
        for value in uses_of(document, is_action(path)):
            if isinstance(value, str) and (PINNED.fullmatch(value)
                                           or path == STUB_WORKFLOW and value == UNPINNED_GATE):
                continue
            found.add("pinned", f"`{path}` uses `{value}`, which can change under you. Pin it to a full commit SHA, "
                      "`owner/repo@<40 hex>  # version`, or `docker://image@sha256:<64 hex>`.")


# --- the first job of full ------------------------------------------------------

PROMOTION = ("!(startsWith(github.head_ref,'promote/')"
             "&&github.event.pull_request.head.repo.full_name==github.repository)")
# The conditions of a guard, as tokens() writes them. A closed list: no reading of
# a free condition proves what it does for every branch name.
GUARD_CONDITIONS = {PROMOTION, "github.event_name=='pull_request'&&" + PROMOTION}


def tokens(condition):
    """A condition without its ${{ }}, cut so that no space counts but the ones of
    its quoted texts."""
    text = str(condition)
    # Text around the braces makes GitHub read a string, always true: it is kept.
    if text.startswith("${{") and text.endswith("}}") and "${{" not in text[3:]:
        text = text[3:-2]
    return re.findall(r"'(?:[^']|'')*'|&&|\|\||\S", text)


# What cannot turn a failing step or its job into a success. Anything else (a
# container, defaults, an environment) is not read, so it makes no guard.
GUARD_JOB_KEYS = {"name", "runs-on", "timeout-minutes", "permissions", "if", "needs", "steps", "continue-on-error"}
GUARD_STEP_KEYS = {"name", "id", "if", "run", "shell", "continue-on-error"}
# One echo of one quoted text in which the shell expands nothing.
PLAIN_ECHO = re.compile(r"""echo ("[^"$`\\]*"|'[^']*')( >&2)?""")


def tampered(document):
    """Whether the workflow changes the shell of every step."""
    defaults = document.get("defaults") or {}
    run = (defaults.get("run") or {}) if isinstance(defaults, dict) else None
    names = document.get("env") or {}
    return (not isinstance(run, dict) or run.get("shell", "bash") not in ("bash", "sh") or not isinstance(names, dict)
            or any(name in ("ENV", "PATH", "SHELLOPTS") or name.startswith(("BASH", "LD_")) for name in names))


def is_guard(job):
    """Whether a job always runs, and fails for every pull request but a promotion."""
    if set(job) - GUARD_JOB_KEYS or job.get("continue-on-error", "false") != "false":
        return False
    if "if" in job and "".join(tokens(job["if"])) != "always()":
        return False
    # The first step: one before it could change the environment of this one.
    step = next(iter(as_list(job.get("steps"))), None)
    if not isinstance(step, dict) or "if" not in step or not always_fails(step):
        return False
    return "".join(tokens(step["if"])) in GUARD_CONDITIONS


def always_fails(step):
    # GitHub writes the value of a ${{ }} into the script: it could be anything.
    script = str(step.get("run", ""))
    if "${{" in script:
        return False
    # Cut where a shell does, which is not everywhere splitlines() does.
    lines = [line.strip(" \t") for line in script.split("\n") if line.strip(" \t")]
    return (not set(step) - GUARD_STEP_KEYS and step.get("continue-on-error", "false") == "false"
            and step.get("shell", "bash") in ("bash", "sh") and bool(lines)
            and lines[-1] == "exit 1"
            and all(line.startswith("#") or PLAIN_ECHO.fullmatch(line) for line in lines[:-1]))


def conjuncts(condition):
    """The parts of a condition joined by && outside parentheses, without spaces;
    None when a || stands beside them, or when GitHub reads a string."""
    if "${{" in "".join(tokens(condition)):
        return None
    parts, depth = [""], 0
    for token in tokens(condition):
        depth += {"(": 1, ")": -1}.get(token, 0)
        if depth == 0 and token == "||":
            return None
        if depth == 0 and token == "&&":
            parts.append("")
        else:
            parts[-1] += token
    return parts


def outlives_guard(job, guards):
    """Whether a job may start although the guard before it failed. GitHub holds it
    back by itself, unless its condition calls one of the status functions."""
    condition = str(job.get("if", ""))
    bare = re.sub(r"'(?:[^']|'')*'", "''", condition)
    if not re.search(r"\b(always|failure|cancelled|success)\s*\(", bare, re.I):
        return False
    parts = [part.lower() for part in conjuncts(condition) or ()]
    held = {"success()"} | {f"needs.{key}.result=='success'".lower() for key in guards & set(needs_of(job))}
    return not held & set(parts)


def check_guard(path, document, jobs, summaries, found):
    guards = set() if tampered(document) else {
        key for key, job in jobs.items() if not needs_of(job) and is_guard(job)}
    if not guards:
        found.add("full-guard", f"`{path}` (full): its first job must fail unless the head is a `promote/` branch of this "
                  f"repository, in a form this check can read: copy it from {README}.")
        return
    behind, grown = set(guards), True
    while grown:
        more = {key for key, job in jobs.items() if key not in behind and behind & set(needs_of(job))}
        behind, grown = behind | more, bool(more)
    left = [key for key in jobs if key not in behind]
    if left:
        found.add("full-guard", f"`{path}` (full): {quoted(left)} must need {quoted(sorted(guards))}, directly or not, or a "
                  "pull request that is no promotion starts them.")
    loose = [key for key, job in jobs.items() if key in behind - guards and str(job.get("name") or key) not in summaries
             and outlives_guard(job, guards)]
    if loose:
        name = sorted(guards)[0]
        found.add("full-guard", f"`{path}` (full): the condition of {quoted(loose)} starts it even when `{name}` failed. "
                  f"Remove `always()`, `failure()` and `cancelled()`, or list `{name}` in its `needs` and join "
                  f"`needs.{name}.result == 'success'` with `&&`.")


def check_workflows(policy, files, found):
    documents = {}
    for path, raw in files.items():
        if path == POLICY_PATH:
            continue
        try:
            documents[path] = load_workflow(raw)
        except Unreadable as error:
            found.add("workflow", f"`{path}`: {error}.")
    check_pinned(documents, found)
    documents = {path: document for path, document in documents.items() if not is_action(path)}
    check_extra(policy, documents, found)
    if "quick" not in policy:
        return
    trunk = trunk_branch(policy)
    for lane, branch, types, names in (("quick", DEVELOP, QUICK_TYPES, [QUICK_SUMMARY]),
                                       ("full", trunk, FULL_TYPES, policy["promotion_checks"])):
        path = policy[lane]
        if path not in files:
            found.add("workflow", f"`{path}` ({lane}) does not exist, and the policy names it.")
        if path not in documents:
            continue
        check_events(policy, lane, path, documents[path], branch, types, found)
        try:
            jobs = jobs_of(documents[path])
        except Unreadable as error:
            found.add("workflow", f"`{path}` ({lane}): {error}.")
            continue
        check_summaries(policy, lane, path, jobs, names, found)
        check_forgiven(policy, lane, path, jobs, files, found)
        if lane == "quick":
            check_timeouts(policy, path, jobs, files, found)
        else:
            check_guard(path, documents[path], jobs, names, found)


# --- verdict --------------------------------------------------------------------

def read_policy(raw):
    """(policy, None) or (None, why it is refused)."""
    if raw is None:
        return None, "it is absent"
    try:
        return parse_policy_v2(raw), None
    except ValueError as error:
        return None, str(error)


def declares_v2(raw):
    """Also when the file no longer parses: a broken policy must not read as none."""
    if raw is None:
        return False
    version = policy_version(raw)
    if version is not None:
        return version == 2
    letters = re.sub(rb"\\u00([67][0-9a-fA-F])", lambda found: bytes([int(found[1], 16)]), raw.replace(b"\0", b""))
    return re.search(rb'"version"\s*:\s*2(?![0-9.])', letters) is not None


def judge(pull):
    """(enrolled, findings). None when neither side holds a version 2 policy."""
    blob = tree_files(pull.base_rev).get(POLICY_PATH)
    base_raw = blob_bytes(blob) if blob else None
    files = merged_files(pull.base_rev, pull.head_rev)
    enrolled = declares_v2(base_raw)
    if not enrolled and not declares_v2(files.get(POLICY_PATH)):
        return None
    found = Findings()
    policy, refused = read_policy(files.get(POLICY_PATH))
    if refused:
        found.add("policy", f"`{POLICY_PATH}`, as this pull request leaves it, is refused: {refused}.")
        # The branches are still judged, by the policy in force.
        policy = read_policy(base_raw)[0]
    else:
        check_workflows(policy, files, found)
    if policy:
        trunk = trunk_branch(read_policy(base_raw)[0] or policy)
        check_branches(pull, trunk, found)
        check_new_commit(pull, policy, files, found)
        check_skips(pull, found)
    return enrolled, found


def report(enrolled, found):
    title = ("### ❌ Lanes: {} refusal(s)" if enrolled else "### ⚠️ Lanes: {} warning(s)").format(len(found.items))
    lines = [MOVE_MARKER] if enrolled and found.move else []
    lines += [title, ""]
    if not enrolled:
        lines += ["The base branch holds no version 2 policy yet. Once it does, each of these refuses the pull request.", ""]
    lines += [f"- **{rule}**: {text}" for rule, text in found.items]
    lines += ["", f"> The rule and two complete workflows: {README}", ""]
    return "\n".join(lines) + "\n"


def annotation(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv=None):
    parser = argparse.ArgumentParser()
    for name in ("number", "action", "draft", "base", "head", "head-repo", "repo", "base-rev", "head-rev", "report", "title"):
        parser.add_argument("--" + name, required=True)
    options = vars(parser.parse_args(argv))
    target = options.pop("report")
    options["draft"] = options["draft"] == "true"
    verdict = judge(Pull(**options))
    if verdict is None or not verdict[1].items:
        return 0
    enrolled, found = verdict
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(report(enrolled, found))
    for rule, text in found.items:
        print(f"::{'error' if enrolled else 'warning'}::lanes, {rule}: {annotation(text)}")
    return 1 if enrolled else 0


if __name__ == "__main__":
    raise SystemExit(main())
