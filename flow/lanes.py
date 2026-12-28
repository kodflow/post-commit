"""The lane rule of the post-commit check, for a repository on a version 2 policy.

scripts/lanes.sh calls it in the checkout of a pull request's head, with full
history. It reads git and nothing else: no network, no token.

The base branch says whether the rule applies. When it holds a version 2
policy, a deviation is a refusal. When only the pull request brings one, the
repository is being enrolled and the same findings are warnings. Otherwise
there is nothing to say.

What is judged is what a merge would give, computed file by file: a branch cut
before the last change of develop is not blamed for the files it never touched.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from itertools import product

if os.environ.get("LANES_YAML_DIR"):
    sys.path.append(os.environ["LANES_YAML_DIR"])
import yaml

from flow_policy import (POLICY_PATH, PROMOTION_PREFIX, QUICK_JOB_MINUTES, STUB_WORKFLOW, exceptions,
                         parse_policy_v2, policy_version, trunk_branch)

DEVELOP = "develop"
WORKFLOWS = ".github/workflows/"
QUICK_SUMMARY = "ci-develop"
QUICK_TYPES = ("opened", "reopened", "ready_for_review")
FULL_TYPES = ("opened", "reopened")
# block-merge looks for this exact line, first in the report.
MOVE_MARKER = "<!-- post-commit-lanes: move-to-develop -->"
README = "https://github.com/kodflow/post-commit/blob/main/flow/README.md#writing-quick-and-full"
MAX_COMMITS = 10


class Unreadable(ValueError):
    """An expression or a file whose meaning this check does not know."""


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


def tree_files(revision):
    """{path: blob} of the policy and of the workflows GitHub would read."""
    found = {}
    if revision is None:
        return found
    for entry in git("ls-tree", "-z", revision, "--", WORKFLOWS, POLICY_PATH).decode(errors="replace").split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            _, kind, blob = meta.split()
            if kind == "blob" and (path == POLICY_PATH or path.endswith((".yml", ".yaml"))):
                found[path] = blob
    return found


def merged_files(base_rev, head_rev):
    """{path: bytes}: these files as a merge of the head into the base leaves them."""
    ancestor = git("merge-base", base_rev, head_rev, check=False)
    before = tree_files(ancestor.decode().split()[0] if ancestor else None)
    ours, theirs = tree_files(head_rev), tree_files(base_rev)
    result = {}
    for path in sorted(before.keys() | ours.keys() | theirs.keys()):
        old, head, base = before.get(path), ours.get(path), theirs.get(path)
        chosen = base if head == old else head
        if chosen is None:
            continue
        if old and head and base and len({old, head, base}) == 3:
            result[path] = merge_blobs(head, old, base)
        else:
            result[path] = blob_bytes(chosen)
    return result


def blob_bytes(blob):
    return git("cat-file", "blob", blob)


def merge_blobs(head, old, base):
    """Both sides changed the file. In a conflict the head's stands: GitHub does
    not merge it before the author has settled it, and this runs again then."""
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for name, blob in (("head", head), ("old", old), ("base", base)):
            paths.append(os.path.join(folder, name))
            with open(paths[-1], "wb") as handle:
                handle.write(blob_bytes(blob))
        merged = git("merge-file", "-p", *paths, check=False)
    return blob_bytes(head) if merged is None else merged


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
              f"request goes to `{DEVELOP}`: `gh pr edit {pull.number} --base {DEVELOP}` (done for you when the branch is "
              f"in this repository), then `{pull.ready_command}` to start its checks.")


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


def check_new_commit(pull, policy, found):
    # Without quick there is no run to start again.
    if pull.base == DEVELOP and pull.action == "synchronize" and not pull.draft and "quick" in policy:
        found.add("new-commit", "a commit was pushed to a pull request already marked ready, and the quick CI does not "
                  f"start on a push. Mark it ready again: `{pull.ready_command}`.")


# --- workflows ----------------------------------------------------------------

def load_workflow(raw):
    # BaseLoader reads every scalar as text: `on` stays `on`, 30 stays "30".
    try:
        document = yaml.load(raw, Loader=yaml.BaseLoader)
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
    if exceptions(policy, "events", workflow=path):
        return
    declared, wrong = events(document), []
    settings = declared.get("pull_request")
    if settings is None:
        wrong.append("it does not start on `pull_request`")
    else:
        if as_list(settings.get("branches")) != [branch]:
            wrong.append(f"`branches` must be `[{branch}]`")
        if sorted(map(str, as_list(settings.get("types")))) != sorted(types):
            wrong.append(f"`types` must be `[{', '.join(types)}]`")
        filters = [key for key in ("branches-ignore", "paths", "paths-ignore") if key in settings]
        if filters:
            wrong.append(f"{quoted(filters)} would leave its summary pending for ever")
    if "pull_request_target" in declared:
        wrong.append("it starts on `pull_request_target`")
    if "push" in declared and pushes_anywhere(declared["push"]):
        wrong.append("its `push` starts at each push of a pull request's branch: name the branches")
    if wrong:
        found.add("events", f"`{path}` ({lane}): " + "; ".join(wrong) + ".")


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
        for label, problem in timeout_problems(key, job, limit, bool(allowed), files, ()):
            found.add("timeout", f"`{path}` (quick): job `{label}` {problem}")


def timeout_problems(label, job, limit, excepted, files, callers):
    """(job, what is wrong). A job that calls a workflow of this repository cannot
    carry a limit: each job of that workflow must."""
    called = job.get("uses")
    if called is None:
        written = str(job.get("timeout-minutes", ""))
        if not written:
            yield label, f"has no `timeout-minutes`: write one, {limit} at most."
        elif not re.fullmatch(r"[0-9]+(\.[0-9]+)?", written):
            yield label, f"has a `timeout-minutes` that is not a number: write one, {limit} at most."
        elif not 0 < float(written) <= limit:
            yield label, (f"has `timeout-minutes: {written}`, above {limit}. Shorten it, move it to `full`, or declare a "
                          "`timeout` exception with its reason.")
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
    if path not in files:
        yield label, f"calls `{path}`, which does not exist."
        return
    try:
        inner = jobs_of(load_workflow(files[path]))
    except Unreadable as error:
        yield label, f"calls `{path}`: {error}."
        return
    for key, item in inner.items():
        yield from timeout_problems(f"{label} / {key}", item, limit, excepted, files, (*callers, path))


# --- the first job of full ------------------------------------------------------

TOKEN = re.compile(r"\s*(?:(?P<text>'(?:[^']|'')*')|(?P<op>&&|\|\||==|!=|[!(),])|(?P<name>[A-Za-z_][\w-]*(?:\.[\w-]+)*))")
FUNCTIONS = {
    "startswith": lambda text, start: str(text).lower().startswith(str(start).lower()),
    "endswith": lambda text, end: str(text).lower().endswith(str(end).lower()),
    "contains": lambda text, part: str(part).lower() in str(text).lower(),
    "always": lambda: True, "success": lambda: True, "failure": lambda: False, "cancelled": lambda: False,
}


def evaluate(expression, context):
    """A GitHub condition over a small context. Unreadable for anything unknown,
    so that a guard is never believed on a guess."""
    text = str(expression).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    tokens, position = [], 0
    text = text.rstrip()
    while position < len(text):
        match = TOKEN.match(text, position)
        if not match:
            raise Unreadable("unknown syntax")
        tokens.append((match.lastgroup, match.group(match.lastgroup)))
        position = match.end()
    tokens.append(("end", ""))

    def take(value=None):
        if value is not None and tokens[0] != ("op", value):
            raise Unreadable("unknown syntax")
        return tokens.pop(0)

    def either():
        left = both()
        while tokens[0] == ("op", "||"):
            take()
            right = both()
            left = left or right
        return left

    def both():
        left = compared()
        while tokens[0] == ("op", "&&"):
            take()
            right = compared()
            left = left and right
        return left

    def compared():
        left = single()
        while tokens[0] in (("op", "=="), ("op", "!=")):
            operator, right = take()[1], single()
            if isinstance(left, str) and isinstance(right, str):
                same = left.lower() == right.lower()
            elif isinstance(left, bool) and isinstance(right, bool):
                same = left == right
            else:
                raise Unreadable("a comparison between two types")
            left = same if operator == "==" else not same
        return left

    def single():
        kind, value = take()
        if (kind, value) == ("op", "!"):
            return not single()
        if (kind, value) == ("op", "("):
            inner = either()
            take(")")
            return inner
        if kind == "text":
            return value[1:-1].replace("''", "'")
        if kind != "name":
            raise Unreadable("unknown syntax")
        if tokens[0] == ("op", "("):
            return called(value)
        if value.lower() in ("true", "false"):
            return value.lower() == "true"
        if value.lower() not in context:
            raise Unreadable(f"`{value}` is not known here")
        return context[value.lower()]

    def called(name):
        arguments = []
        take("(")
        while tokens[0] != ("op", ")"):
            arguments.append(either())
            if tokens[0] != ("op", ")"):
                take(",")
        take(")")
        try:
            return FUNCTIONS[name.lower()](*arguments)
        except (KeyError, TypeError):
            raise Unreadable(f"`{name}` is not known here") from None

    result = either()
    if tokens[0][0] != "end":
        raise Unreadable("unknown syntax")
    return bool(result)


def pull_contexts(trunk):
    """(context, whether it is a promotion) for the pull requests full can start on."""
    here, fork = "owner/name", "someone/name"
    heads = [(PROMOTION_PREFIX + "0123456789ab", here), (PROMOTION_PREFIX + "0123456789ab", fork), ("feat/x", here),
             ("feat/x", fork), (DEVELOP, here), ("x/" + PROMOTION_PREFIX + "y", here), ("promote-x", here)]
    for (head, repo), draft, action in product(heads, (False, True), FULL_TYPES):
        promotion = repo == here and head.startswith(PROMOTION_PREFIX)
        if promotion and draft:
            continue  # the App opens none
        yield {"github.event_name": "pull_request", "github.repository": here, "github.head_ref": head,
               "github.base_ref": trunk, "github.event.action": action,
               "github.event.pull_request.draft": draft, "github.event.pull_request.head.ref": head,
               "github.event.pull_request.base.ref": trunk,
               "github.event.pull_request.head.repo.full_name": repo,
               "github.event.pull_request.base.repo.full_name": here,
               "github.event.pull_request.head.repo.fork": repo == fork}, promotion


# What cannot turn a failing step or its job into a success. Anything else (a
# container, defaults, an environment) is not read, so it makes no guard.
GUARD_JOB_KEYS = {"name", "runs-on", "timeout-minutes", "permissions", "if", "needs", "steps", "continue-on-error"}
GUARD_STEP_KEYS = {"name", "id", "if", "run", "shell", "continue-on-error"}
# One echo of one quoted text in which the shell expands nothing.
PLAIN_ECHO = re.compile(r"""echo ("[^"$`\\]*"|'[^']*')( >&2)?""")


def tampered(document):
    """Whether the workflow changes the shell of every step."""
    shell = ((document.get("defaults") or {}).get("run") or {}).get("shell", "bash")
    names = document.get("env") or {}
    return (shell not in ("bash", "sh") or not isinstance(names, dict)
            or any(name in ("ENV", "PATH", "SHELLOPTS") or name.startswith(("BASH", "LD_")) for name in names))


def is_guard(job, trunk):
    """Whether a job always runs, and fails for every pull request but a promotion."""
    if set(job) - GUARD_JOB_KEYS or job.get("continue-on-error", "false") != "false":
        return False
    cases = list(pull_contexts(trunk))
    try:
        if "if" in job and not all(evaluate(job["if"], context) for context, _ in cases):
            return False
    except Unreadable:
        return False
    # The first step: one before it could change the environment of this one.
    step = next(iter(as_list(job.get("steps"))), None)
    if not isinstance(step, dict) or "if" not in step or not always_fails(step):
        return False
    try:
        return all(evaluate(step["if"], context) != promotion for context, promotion in cases)
    except Unreadable:
        return False


def always_fails(step):
    lines = [line.strip() for line in str(step.get("run", "")).splitlines() if line.strip()]
    return (not set(step) - GUARD_STEP_KEYS and step.get("continue-on-error", "false") == "false"
            and step.get("shell", "bash") in ("bash", "sh") and bool(lines)
            and re.fullmatch(r"exit [1-9][0-9]*", lines[-1]) is not None
            and all(line.startswith("#") or PLAIN_ECHO.fullmatch(line) for line in lines[:-1]))


def conjuncts(condition):
    """The parts of a condition joined by && outside parentheses, without spaces;
    None when a || stands beside them."""
    text = str(condition).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    parts, depth = [""], 0
    # A quoted text is kept whole, whatever it holds.
    for token in re.findall(r"'(?:[^']|'')*'|&&|\|\||\S", text):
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


def check_guard(path, document, jobs, summaries, trunk, found):
    guards = set() if tampered(document) else {
        key for key, job in jobs.items() if not needs_of(job) and is_guard(job, trunk)}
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
        if lane == "quick":
            check_timeouts(policy, path, jobs, files, found)
        else:
            check_guard(path, documents[path], jobs, names, trunk, found)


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
    return re.search(rb'"version"\s*:\s*2(?![0-9.])|\\u', raw.replace(b"\0", b"")) is not None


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
        check_source(pull, trunk, found)
        check_trunk_commits(pull, trunk, found)
        check_new_commit(pull, policy, found)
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
    for name in ("number", "action", "draft", "base", "head", "head-repo", "repo", "base-rev", "head-rev", "report"):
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
