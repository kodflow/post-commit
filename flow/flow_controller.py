"""Serialized GitHub admission controller. Default mode is read-only.

Run once per repository through the pinned flow action and its concurrency
group. Only this App may update develop/main; other rules still apply to it.
"""

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
import zipfile
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flow_api import APIError, GitHub, authorized_label, repository_name
from flow_core import Verdict, admit_integration, admit_promotion
from flow_evidence import PROVIDERS
from flow_git import GitError, MergeConflict, Repository
from flow_policy import limits, load_policy, review_stage, review_wait_minutes
from flow_paths import excluded
from flow_reviews import evidence
from flow_evidence import timestamp


def blob_sha(content):
    if isinstance(content, str):
        content = content.encode()
    return hashlib.sha1(b"blob " + str(len(content)).encode() + b"\0" + content).hexdigest()


def contents(api, repo, path, ref):
    result = api.request("GET", f"repos/{repo}/contents/{path}?ref={ref}")
    if result.get("encoding") != "base64" or result.get("size", 0) > 1024 * 1024:
        raise ValueError("managed configuration must be a small base64 text blob")
    data = base64.b64decode(result["content"])
    if blob_sha(data) != result["sha"]:
        raise ValueError("configuration blob checksum mismatch")
    return data, result["sha"]


def checkout_objects(path, repo, number, token, timeout=300):
    """Fetch main, develop and one candidate into the run's bare repository.

    The repository is created once per run and every later fetch is
    incremental. Automatic gc and maintenance stay off: a run is short-lived
    and must not spend its budget repacking. timeout bounds each git call so
    that the fetch never outlives the run's budget.
    """
    env = os.environ.copy()
    env.update({"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"})
    if token:
        encoded = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + encoded})
    def git(*args):
        try:
            process = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
                                      "-c", "maintenance.auto=false", "-C", str(path), *args],
                                     env=env, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as error:
            raise GitError("candidate object fetch timed out") from error
        if process.returncode:
            raise GitError("could not fetch candidate objects")
    if not Path(path, "HEAD").exists():
        git("init", "--bare", "-q")
    git("fetch", "--quiet", "--no-tags", "https://github.com/" + repo + ".git",
        "+refs/heads/main:refs/heads/main", "+refs/heads/develop:refs/heads/develop",
        f"+refs/pull/{number}/head:refs/heads/candidate")


def unresolved_threads(api, repo, number):
    owner, name = repo.split("/")
    query = """query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100,after:$cursor){nodes{id isResolved isOutdated comments(first:1){nodes{author{login}}}} pageInfo{hasNextPage endCursor}}}}}"""
    cursor = None
    threads = {provider: [] for provider in PROVIDERS}
    for _ in range(1000):
        response = api.request("POST", "graphql", {"query": query, "variables": {
            "owner": owner, "name": name, "number": number, "cursor": cursor}})
        if response.get("errors"):
            raise ValueError("could not read review threads")
        connection = response["data"]["repository"]["pullRequest"]["reviewThreads"]
        for thread in connection["nodes"]:
            if thread["isResolved"] or thread["isOutdated"]:
                continue
            author = thread["comments"]["nodes"][0].get("author") or {}
            for provider, definition in PROVIDERS.items():
                if author.get("login") in definition["authors"]:
                    threads[provider].append(thread["id"])
        if not connection["pageInfo"]["hasNextPage"]:
            return threads
        cursor = connection["pageInfo"]["endCursor"]
    raise ValueError("review threads pagination limit reached")


def validation_receipt(api, repo, pr, policy):
    """Pair current PR SHA/base with immutable metadata from the selected CI run."""
    workflow = policy["qualification_workflow"]
    runs = api.pages(f"repos/{repo}/actions/runs", "workflow_runs", {
        "head_sha": pr["head"]["sha"], "event": "pull_request"})
    runs = [run for run in runs if run.get("path", "").split("@")[0] == workflow]
    if not runs:
        return {}, "validation-not-started"
    run = max(runs, key=lambda item: item["id"])
    running = run["status"] != "completed"
    # A running run is read only for a policy that asks for the review after
    # some checks; its partial results always come with validation-running,
    # which nothing may merge on.
    if running and not policy.get("review_after_checks"):
        return {}, "validation-running"
    attempt = run.get("run_attempt", 1)
    artifacts = api.pages(f"repos/{repo}/actions/runs/{run['id']}/artifacts", "artifacts")
    artifacts = [a for a in artifacts if a["name"] == f"flow-candidate-{attempt}" and not a.get("expired")]
    if len(artifacts) != 1 or artifacts[0].get("size_in_bytes", 0) > 65536:
        return {}, "validation-running" if running and not artifacts else "candidate-receipt-missing"
    raw = api.request("GET", f"repos/{repo}/actions/artifacts/{artifacts[0]['id']}/zip", raw=True)
    try:
        if len(raw) > 65536:
            raise ValueError("oversized candidate receipt")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if archive.namelist() != ["flow-candidate.json"] or archive.infolist()[0].file_size > 4096:
                raise ValueError("invalid candidate receipt archive")
            receipt = json.loads(archive.read("flow-candidate.json"))
    except (ValueError, zipfile.BadZipFile, RuntimeError, NotImplementedError):
        return {}, "candidate-receipt-invalid"
    expected = {"version": 1, "pr": pr["number"], "head": pr["head"]["sha"],
                "base": pr["base"]["sha"], "merge": pr["merge_commit_sha"],
                "run_id": run["id"], "attempt": attempt}
    if receipt != expected:
        return {}, "stale-validation"
    jobs = api.pages(f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs")
    result = {}
    for context in policy["promotion_checks"]:
        matches = [job for job in jobs if job["name"] == context]
        # A missing or duplicate summary must not accidentally validate a lane.
        if len(matches) == 1 and matches[0]["status"] == "completed":
            result[context] = matches[0]["conclusion"]
    if running:
        return result, "validation-running"
    if policy.get("external_e2e") and all(result.get(c) == "success" for c in policy["promotion_checks"]):
        error = external_e2e_receipt(api, repo, pr["merge_commit_sha"], run, jobs, policy["external_e2e"])
        if error:
            return {}, error
    return result, ""


def review_gate(policy, checks, validation_error):
    """Return (review_ready, merge_block) for a promotion's CI results.

    merge_block is empty only when the receipt is clean and every promotion
    check succeeded: review_after_checks never changes it. review_ready is
    true then, or, when the policy names review_after_checks, as soon as
    those checks succeeded on a valid receipt whose run may still be going.
    """
    merge_block = validation_error or (
        "validation-incomplete" if any(checks.get(name) != "success" for name in policy["promotion_checks"]) else "")
    early = policy.get("review_after_checks")
    review_ready = not merge_block or bool(
        early and validation_error in ("", "validation-running")
        and all(checks.get(name) == "success" for name in early))
    return review_ready, merge_block


def external_e2e_receipt(api, repo, merge, source_run, jobs, spec):
    dispatch = [job for job in jobs if job["name"] == spec["dispatch_job"]]
    if len(dispatch) != 1 or dispatch[0].get("conclusion") not in {"success", "skipped"}:
        return "external-e2e-dispatch-incomplete"
    if dispatch[0]["conclusion"] == "skipped":
        return ""  # Authored change detector determined that no family was built.
    statuses = api.pages(f"repos/{repo}/commits/{merge}/statuses")
    matches = [s for s in statuses if s["context"] == spec["context"]
               and (s.get("creator") or {}).get("login") == spec["bot_login"]]
    if not matches:
        return "external-e2e-not-completed"
    latest = max(matches, key=lambda s: s["id"])
    cutoff = timestamp(source_run.get("run_started_at") or source_run["created_at"])
    if latest["state"] != "success" or timestamp(latest["created_at"]) < cutoff:
        return "external-e2e-not-successful"
    match = re.fullmatch(r"https://github.com/" + re.escape(spec["repository"]) + r"/actions/runs/([0-9]+)", latest.get("target_url") or "")
    if not match:
        return "external-e2e-invalid-origin"
    run = api.request("GET", f"repos/{spec['repository']}/actions/runs/{match[1]}")
    if (run.get("event") != "repository_dispatch" or run.get("path", "").split("@")[0] != spec["workflow"]
            or run.get("status") != "completed" or run.get("conclusion") != "success"
            or timestamp(run["created_at"]) < cutoff):
        return "external-e2e-run-incomplete"
    return ""


# CodeRabbit's own words for "no review is coming": its included review
# limit reply (real one: "Your included review limit is currently reached")
# and its quota commit status ("Review rate limited", kodflow/ktn-linter#861).
QUOTA_MARKERS = ("review limit", "rate limited")
# The summary comment is rewritten on every pass, quota or not; it is never
# evidence of anything here.
SUMMARY_MARKERS = ("summarize by coderabbit.ai", "review skipped")


def review_wait(now, labeled_at, reviews, comments, statuses, minutes):
    """How a develop admission stands with CodeRabbit's review (review_stage integration).

    The review is non-blocking: it is waited for, never required. The wait
    starts when flow:merge was labeled (CodeRabbit starts on that label) and
    ends at the first of: a review CodeRabbit submitted after it
    ("review-arrived"); a CodeRabbit quota reply created or edited after it,
    or a quota status of its context ("review-quota"); minutes elapsed
    ("review-timeout"). Otherwise "review-wait". Human commands, CodeRabbit
    acknowledgements and its summary comment never end the wait. Pure: the
    caller supplies the clock and the payloads.
    """
    definition = PROVIDERS["coderabbit"]
    start = timestamp(labeled_at)
    def after(*values):
        return any(value and timestamp(value) >= start for value in values)
    for review in reviews:
        if (review.get("user") or {}).get("login") in definition["authors"] and after(review.get("submitted_at")):
            return "review-arrived"
    for comment in comments:
        if (comment.get("user") or {}).get("login") not in definition["authors"]:
            continue
        body = (comment.get("body") or "").lower()
        if any(marker in body for marker in SUMMARY_MARKERS):
            continue
        if any(marker in body for marker in QUOTA_MARKERS) and after(comment.get("created_at"), comment.get("updated_at")):
            return "review-quota"
    for status in statuses:
        description = (status.get("description") or "").lower()
        if (status.get("context") in definition["contexts"] and any(marker in description for marker in QUOTA_MARKERS)
                and after(status.get("created_at"), status.get("updated_at"))):
            return "review-quota"
    if now >= start + timedelta(minutes=minutes):
        return "review-timeout"
    return "review-wait"


def writer_bypass_ok(detail, policy):
    """Whether the merger App, and only it, bypasses flow-writer, as far as the caller can see.

    GitHub returns bypass_actors only to a caller with write access to the
    ruleset (REST "Get a repository ruleset"), i.e. Administration: write. The
    controller's token has Administration: read, so for it the field is absent
    and the exact list cannot be compared. It then falls back to
    current_user_can_bypass, which states the caller's own bypass: the App
    must bypass through pull requests only. The full list stays reconciled by
    flow_guarantee, which runs with Administration: write. When the list is
    visible it must match exactly.
    """
    if "bypass_actors" in detail:
        expected = [{"actor_type": "Integration", "actor_id": policy["merger_app_id"], "bypass_mode": "pull_request"}]
        return detail["bypass_actors"] == expected
    return detail.get("current_user_can_bypass") == "pull_requests_only"


def promotion_open(open_prs, repo):
    """A ready develop -> main promotion of this repository freezes features."""
    return any(p["base"]["ref"] == "main" and p["head"]["ref"] == "develop"
               and (p["head"].get("repo") or {}).get("full_name") == repo and not p["draft"] for p in open_prs)


# Most merges one run makes in one repository. A run is not a release train:
# past this, the next run takes over with a fresh snapshot.
MAX_MERGES = 10
PASSING = {"success", "skipped", "neutral"}
WAITING = {"queued", "in_progress", "waiting", "requested", "pending"}


# The GitHub Actions App: a check it reports is a job of a workflow run.
ACTIONS_APP_ID = 15368


def required_state(rules, jobs, statuses, own=("flow-admission",)):
    """What develop's required checks say about a head, before asking to merge.

    The kodflow-ci App does not hold Checks: read, so check runs are read the
    two ways its token can: a context pinned to GitHub Actions (integration
    15368) through the Actions jobs of the head's runs, matched by job name
    as validation_receipt does; an unpinned context through the commit
    statuses, then the jobs. A context pinned to another App cannot be read
    that way: "required-checks-unreadable", and nothing is merged. The latest
    report decides. The controller's own context is excluded: it is posted
    just before the merge. "" means every required check passed.
    """
    pending = failed = unreadable = False
    def from_jobs(context):
        nonlocal pending, failed
        matching = [job for job in jobs if job.get("name") == context]
        if not matching:
            return False
        latest = max(matching, key=lambda job: job.get("id", 0))
        if latest.get("status") != "completed":
            pending = True
        elif latest.get("conclusion") not in PASSING:
            failed = True
        return True
    for rule in rules:
        if rule.get("type") != "required_status_checks":
            continue
        for required in (rule.get("parameters") or {}).get("required_status_checks", []):
            context, app = required.get("context"), required.get("integration_id")
            if context in own:
                continue
            if app == ACTIONS_APP_ID:
                if not from_jobs(context):
                    pending = True
                continue
            if app is not None:
                unreadable = True
                continue
            reported = [item for item in statuses if item.get("context") == context]
            if not reported:
                if not from_jobs(context):
                    pending = True
                continue
            state = max(reported, key=lambda item: item.get("id", 0)).get("state")
            if state == "success":
                continue
            if state in WAITING:
                pending = True
            else:
                failed = True
    if failed:
        return "required-checks-failed"
    if unreadable:
        return "required-checks-unreadable"
    return "required-checks-pending" if pending else ""


class Controller:
    def __init__(self, api, repo, *, apply=False, token=None, deadline=None, cursor=0, clock=time.monotonic,
                 wallclock=lambda: datetime.now(timezone.utc)):
        self.api, self.repo, self.apply = api, repository_name(repo), apply
        self.token = token
        self.status_cache = {}
        self.bot_login = "kodflow-ci[bot]"
        # deadline is on clock's scale (time.monotonic by default); None means
        # unbounded, for a single-repository call by hand.
        self.deadline, self.cursor, self.clock = deadline, cursor, clock
        self.wallclock = wallclock
        # Results acquired so far: a caller still prints them when run() raises.
        self.results = []
        # Labels whose authorization an evaluation saw, per PR number: fresh()
        # checks them again right before the merge.
        self.authorizations = {}
        self.workdir = None

    def status(self, sha, context, state, reason):
        if not self.apply:
            return None
        if sha not in self.status_cache:
            self.status_cache[sha] = self.api.pages(f"repos/{self.repo}/commits/{sha}/statuses")
        for previous in self.status_cache[sha]:
            if previous["context"] == context and (previous.get("creator") or {}).get("login") == self.bot_login:
                if previous["state"] == state and previous["description"] == reason[:140]:
                    return previous
                break
        result = self.api.request("POST", f"repos/{self.repo}/statuses/{sha}", {
            "context": context, "state": state, "description": reason[:140],
        })
        self.status_cache[sha].insert(0, result)
        return result

    def fresh(self, pr, main, develop):
        current = self.api.request("GET", f"repos/{self.repo}/pulls/{pr['number']}")
        refs = {branch: self.api.request("GET", f"repos/{self.repo}/git/ref/heads/{branch}")["object"]["sha"]
                for branch in ("main", "develop")}
        if not authorized_label(self.api, self.repo, current, "flow:merge"):
            return False
        # An exception the evaluation relied on must still hold: a revoked
        # flow:policy or flow:correction stops the merge here, not next run.
        for label in sorted(self.authorizations.get(pr["number"], ())):
            if label == "flow:policy":
                if not authorized_label(self.api, self.repo, current, label, admin_only=True):
                    return False
            elif not authorized_label(self.api, self.repo, current, label):
                return False
        if current["base"]["ref"] != pr["base"]["ref"]:
            return False
        if current["base"]["ref"] == "develop":
            opened = self.api.pages(f"repos/{self.repo}/pulls", parameters={"state": "open"})
            if promotion_open(opened, self.repo) and not authorized_label(self.api, self.repo, current, "flow:correction"):
                return False
        return (current["state"] == "open" and not current["draft"]
                and current["head"]["sha"] == pr["head"]["sha"]
                and refs == {"main": main, "develop": develop})

    def remaining(self):
        return None if self.deadline is None else self.deadline - self.clock()

    def writer_locked(self, policy):
        # A PR check alone cannot serialize merges. Verify the actual update
        # restriction, including inherited org rules, before the controller merges.
        for branch in ("main", "develop"):
            rules = self.api.pages(f"repos/{self.repo}/rules/branches/{branch}")
            restrictions = [r for r in rules if r["type"] == "update"]
            valid = False
            for rule in restrictions:
                source = rule.get("ruleset_source_type")
                endpoint = (f"orgs/{self.repo.split('/')[0]}" if source == "Organization" else f"repos/{self.repo}")
                detail = self.api.request("GET", endpoint + f"/rulesets/{rule['ruleset_id']}")
                if (detail.get("name") == "flow-writer" and detail.get("enforcement") == "active"
                        and writer_bypass_ok(detail, policy)
                        and detail.get("rules") == [{"type": "update"}]):
                    valid = True
            if not valid:
                return False
        return True

    def keep_develop(self, head, attempts=4, delay=3.0):
        """A promotion's head is develop: never let its merge leave it deleted.

        flow-branch-guard forbids the deletion; this is the second line, for a
        repository whose guard is missing while delete_branch_on_merge is on.
        develop is recreated at the promotion head, which main now contains.
        GitHub deletes the head branch asynchronously after the merge, so a
        present develop is re-read a few times (bounded, about 9 s) before it
        is trusted; the next guarantee run covers a deletion later still.
        """
        for attempt in range(attempts):
            if attempt:
                time.sleep(delay)
            try:
                self.api.request("GET", f"repos/{self.repo}/git/ref/heads/develop")
                continue
            except APIError as error:
                if error.status != 404:
                    raise
            self.api.request("POST", f"repos/{self.repo}/git/refs", {"ref": "refs/heads/develop", "sha": head})
            return True
        return False

    def anchor(self, pr, statuses):
        description = "base=" + pr["base"]["sha"]
        for item in statuses:
            if (item["context"] == "flow-anchor" and item["description"] == description
                    and (item.get("creator") or {}).get("login") == self.bot_login):
                return item["created_at"]
        item = self.status(pr["head"]["sha"], "flow-anchor", "success", description)
        return item["created_at"] if item else None

    def request_reviews(self, pr, comments, reviewers):
        """review_stage promotion only: one full CodeRabbit review per head/base pair."""
        if not self.apply or "coderabbit" not in reviewers:
            return
        marker = f"<!-- flow-review-request coderabbit head={pr['head']['sha']} base={pr['base']['sha']} -->"
        if any((comment.get("user") or {}).get("login") == self.bot_login and marker in comment.get("body", "") for comment in comments):
            return
        self.api.request("POST", f"repos/{self.repo}/issues/{pr['number']}/comments", {
            "body": "@coderabbitai full review\n\n" + marker})

    def labeled_at(self, pr, name):
        """When the label still on the PR was last applied, or None."""
        if name not in {item["name"] for item in pr.get("labels", [])}:
            return None
        for event in reversed(self.api.pages(f"repos/{self.repo}/issues/{pr['number']}/events")):
            if (event.get("label") or {}).get("name") == name:
                return event.get("created_at") if event.get("event") == "labeled" else None
        return None

    def review_pending(self, pr, policy):
        """review_stage integration: whether this feature still waits for CodeRabbit."""
        labeled = self.labeled_at(pr, "flow:merge")
        if not labeled:
            return False  # Nothing asked to merge it, so nothing started a review.
        reviews = self.api.pages(f"repos/{self.repo}/pulls/{pr['number']}/reviews")
        comments = self.api.pages(f"repos/{self.repo}/issues/{pr['number']}/comments")
        statuses = self.api.pages(f"repos/{self.repo}/commits/{pr['head']['sha']}/statuses")
        return review_wait(self.wallclock(), labeled, reviews, comments, statuses,
                           review_wait_minutes(policy)) == "review-wait"

    def evaluate(self, pr, open_prs, policy):
        context = "flow-promotion" if pr["base"]["ref"] == "main" else "flow-admission"
        head = pr["head"]["sha"]
        # develop: the merge-tree against develop's current tip below decides
        # conflicts. GitHub's mergeable is computed lazily against the base the
        # PR last saw, so null or stale there must not hold a feature back.
        if pr["draft"] or (pr["base"]["ref"] == "main" and pr.get("mergeable") is not True):
            return context, Verdict(False, "draft-conflicting-or-mergeability-pending"), None
        data, policy_blob = contents(self.api, self.repo, ".github/flow-policy.json", "main")
        # Read the policy from the protected base branch, never the PR head.
        if json.loads(data) != policy:
            raise ValueError("policy changed during evaluation")
        maintenance = authorized_label(self.api, self.repo, pr, "flow:policy", admin_only=True)
        used = self.authorizations[pr["number"]] = {"flow:policy"} if maintenance else set()
        for path, expected in {**policy["managed_files"], ".github/flow-policy.json": policy_blob}.items():
            try:
                _, actual = contents(self.api, self.repo, path, head)
            except APIError:
                return context, Verdict(False, "managed-policy-file-missing", (path,)), None
            except (ValueError, TypeError, KeyError):
                return context, Verdict(False, "managed-policy-file-invalid", (path,)), None
            if actual != expected and not maintenance:
                return context, Verdict(False, "managed-policy-file-changed", (path,)), None
        with self.candidate_directory() as directory:
            remaining = self.remaining()
            checkout_objects(directory, self.repo, pr["number"], self.token,
                             timeout=300 if remaining is None else max(1.0, min(300.0, remaining)))
            git = Repository(directory)
            main, develop = git.commit("main"), git.commit("develop")
            # Only a promotion is bound to the base it was validated on. A
            # feature is simulated against develop's current tip, whatever
            # base its branch was cut from.
            if pr["base"]["ref"] == "main" and pr["base"]["sha"] != main:
                return context, Verdict(False, "base-changed"), None
            if git.commit("candidate") != head:
                return context, Verdict(False, "candidate-changed"), None
            if policy.get("protected_paths"):
                # The control plane (the controller, its workflows, its policy)
                # changes only with an administrator's flow:policy, like a
                # managed file: develop and promotion alike.
                target = main if pr["base"]["ref"] == "main" else develop
                fork = git.git("merge-base", target, head).stdout.decode().strip()
                changed = [os.fsdecode(p) for p in git.git("diff", "--name-only", "-z", "--no-renames", fork, head).stdout.split(b"\0") if p]
                hits = sorted(path for path in changed if excluded(path, policy["protected_paths"]))
                if hits and not maintenance:
                    return context, Verdict(False, "protected-path-changed", tuple(hits[:10])), None
            providers = {name: item["exclude"] for name, item in policy["reviewers"].items()}
            caps = limits(policy)
            if pr["base"]["ref"] == "develop":
                correction = authorized_label(self.api, self.repo, pr, "flow:correction")
                if correction:
                    used.add("flow:correction")
                try:
                    snapshot = git.simulate(main, develop, head, providers)
                except MergeConflict:
                    return context, admit_integration({}, {}, caps, promotion_open=False,
                                                      correction_authorized=False, conflicts=True), None
                verdict = admit_integration(snapshot.before, snapshot.after, caps,
                    promotion_open=promotion_open(open_prs, self.repo), correction_authorized=correction)
                if verdict.allowed and review_stage(policy) == "integration" and self.review_pending(pr, policy):
                    verdict = Verdict(False, "review-wait")
            else:
                if pr["head"]["ref"] != "develop" or (pr["head"].get("repo") or {}).get("full_name") != self.repo or head != develop:
                    return context, Verdict(False, "invalid-promotion-source"), None
                statuses = self.api.pages(f"repos/{self.repo}/commits/{head}/statuses")
                merge_base = git.git("merge-base", main, head).stdout.decode().strip()
                volumes = {name: git.metrics(merge_base, head, patterns) for name, patterns in providers.items()}
                if any(volumes[name].exceeds(caps[name].hard) for name in caps):
                    return context, Verdict(False, "hard-limit"), None
                checks, validation_error = validation_receipt(self.api, self.repo, pr, policy)
                review_ready, merge_block = review_gate(policy, checks, validation_error)
                if review_stage(policy) == "integration":
                    # Every change was reviewed on its way into develop: no
                    # anchor, no request, no evidence, CI only.
                    if merge_block:
                        return context, Verdict(False, merge_block), None
                    verdict = admit_promotion(head=head, base=main, source_repository=self.repo,
                        repository=self.repo, source_branch="develop", volumes=volumes, limits=caps,
                        reviews={}, checks=checks, required_checks=tuple(policy["promotion_checks"]),
                        reviews_required=False)
                    return context, verdict, (main, develop)
                if not review_ready:
                    return context, Verdict(False, merge_block), None
                anchor = self.anchor(pr, statuses)
                if not anchor:
                    return context, Verdict(False, "review-anchor-not-created-in-dry-run"), None
                comments = self.api.pages(f"repos/{self.repo}/issues/{pr['number']}/comments")
                # The marker keyed on head/base keeps this to one request when
                # the rest of CI finishes after an early one.
                self.request_reviews(pr, comments, tuple(policy["reviewers"]))
                if merge_block:
                    return context, Verdict(False, merge_block), None
                reviews = self.api.pages(f"repos/{self.repo}/pulls/{pr['number']}/reviews")
                threads = unresolved_threads(self.api, self.repo, pr["number"])
                all_paths = [os.fsdecode(p) for p in git.git("diff", "--name-only", "-z", "--no-renames", merge_base, head).stdout.split(b"\0") if p]
                receipts = {name: evidence(name, head=head, base=main, anchor_time=anchor,
                    expected_paths=[p for p in all_paths if not excluded(p, patterns)],
                    reviews=reviews, comments=comments, statuses=statuses, unresolved=threads[name],
                    paths_since=lambda old, new: [os.fsdecode(p) for p in git.git("diff", "--name-only", "-z", "--no-renames", old, new).stdout.split(b"\0") if p])
                    for name, patterns in providers.items()}
                verdict = admit_promotion(head=head, base=main, source_repository=self.repo,
                    repository=self.repo, source_branch="develop", volumes=volumes, limits=caps,
                    reviews=receipts, checks=checks, required_checks=tuple(policy["promotion_checks"]))
            return context, verdict, (main, develop)

    @contextlib.contextmanager
    def candidate_directory(self):
        """The run's bare repository, or a throwaway one outside run()."""
        if self.workdir:
            yield self.workdir
            return
        with tempfile.TemporaryDirectory(prefix="flow-candidate-", ignore_cleanup_errors=True) as directory:
            yield directory

    def main_policy(self):
        raw, _ = contents(self.api, self.repo, ".github/flow-policy.json", "main")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_bytes(raw)
            policy = load_policy(path)
        self.bot_login = policy.get("gate_bot_login", "kodflow-ci[bot]")
        return policy

    def queue(self, open_prs):
        """Promotions first, by number; then features, rotated by the cursor so
        that a budget cut-off never starves the same tail run after run."""
        promotions = sorted((p for p in open_prs if p["base"]["ref"] == "main"), key=lambda p: p["number"])
        features = sorted((p for p in open_prs if p["base"]["ref"] == "develop"), key=lambda p: p["number"])
        if features:
            offset = self.cursor % len(features)
            features = features[offset:] + features[:offset]
        return promotions + features

    def required_checks(self, pr):
        """develop's required checks on the head, from statuses and Actions jobs."""
        sha = pr["head"]["sha"]
        try:
            rules = self.api.pages(f"repos/{self.repo}/rules/branches/develop")
            statuses = self.api.pages(f"repos/{self.repo}/commits/{sha}/statuses")
            jobs = []
            for run in self.api.pages(f"repos/{self.repo}/actions/runs", "workflow_runs", {"head_sha": sha}):
                jobs.extend(self.api.pages(f"repos/{self.repo}/actions/runs/{run['id']}/jobs", "jobs"))
        except APIError as error:
            if error.status == 403:
                return "required-checks-unreadable"
            raise
        return required_state(rules, jobs, statuses)

    def merge(self, pr, result):
        """PUT the merge. Returns False when the repository must stop.

        A refusal GitHub states (405, 409, 422) is a verdict. A transport
        failure leaves the outcome unknown: the PR is read once more, and
        only an unknown outcome stops the repository.
        """
        try:
            response = self.api.request("PUT", f"repos/{self.repo}/pulls/{pr['number']}/merge", {
                "sha": pr["head"]["sha"], "merge_method": "merge"})
            result["merged"] = response.get("merged") is True
            return True
        except APIError as error:
            if error.status in (405, 409, 422):
                result.update(allowed=False, reason=f"merge-refused-{error.status}")
                return True
        except OSError:
            pass
        try:
            current = self.api.request("GET", f"repos/{self.repo}/pulls/{pr['number']}")
        except (APIError, OSError):
            current = {}
        if current.get("merged") is True:
            result["merged"] = True
            return True
        result.update(allowed=False, reason="merge-outcome-unknown")
        return False

    def admit(self, item, open_prs, policy):
        """Evaluate one PR and merge it when allowed. Returns (result, go_on)."""
        pr = self.api.request("GET", f"repos/{self.repo}/pulls/{item['number']}")
        if pr["base"]["ref"] == "main" and (pr["head"]["ref"] != "develop" or (pr["head"].get("repo") or {}).get("full_name") != self.repo):
            if self.apply:
                self.api.request("PATCH", f"repos/{self.repo}/pulls/{pr['number']}", {"base": "develop"})
            return {"pr": pr["number"], "allowed": False,
                    "reason": "retargeted-to-develop" if self.apply else "would-retarget-to-develop", "merged": False}, True
        try:
            context, verdict, refs = self.evaluate(pr, open_prs, policy)
        except (GitError, APIError, OSError) as error:
            # One PR's failure is its own result; the next PR is still evaluated.
            return {"pr": pr["number"], "allowed": False, "reason": "error:" + type(error).__name__,
                    "merged": False}, True
        requested = self.apply and verdict.allowed and refs and authorized_label(self.api, self.repo, pr, "flow:merge")
        if requested and pr["base"]["ref"] == "develop":
            # Read before the status is posted: a PR waiting on post-commit
            # keeps one pending status instead of flipping it every run.
            try:
                waiting = self.required_checks(pr)
            except (APIError, OSError) as error:
                return {"pr": pr["number"], "allowed": False, "reason": "error:" + type(error).__name__,
                        "merged": False}, True
            if waiting:
                verdict, requested = Verdict(False, waiting), False
        self.status(pr["head"]["sha"], context, "success" if verdict.allowed else "pending", verdict.reason)
        result = {"pr": pr["number"], **asdict(verdict), "merged": False}
        if not requested:
            return result, True
        if not self.writer_locked(policy):
            self.status(pr["head"]["sha"], context, "pending", "exclusive-writer-rules-missing")
            result.update(allowed=False, reason="exclusive-writer-rules-missing")
            return result, False
        if not self.fresh(pr, *refs):
            self.status(pr["head"]["sha"], context, "pending", "base-or-head-changed")
            result.update(allowed=False, reason="base-or-head-changed")
            return result, True
        go_on = self.merge(pr, result)
        if result["merged"] and pr["base"]["ref"] == "main":
            result["develop_restored"] = self.keep_develop(pr["head"]["sha"])
            go_on = go_on and result["develop_restored"]
        return result, go_on

    def run(self):
        self.results = []
        policy = self.main_policy()
        if self.apply and not self.writer_locked(policy):
            self.results.append({"allowed": False, "reason": "exclusive-writer-rules-missing", "merged": False})
            return self.results
        # One snapshot to iterate; only the open list, which decides the
        # freeze, is read again after a merge. Each evaluation fetches the
        # current main and develop, so a later admission never reuses the
        # base an earlier merge moved.
        open_prs = self.api.pages(f"repos/{self.repo}/pulls", parameters={"state": "open"})
        queue = self.queue(open_prs)
        merges = 0
        with tempfile.TemporaryDirectory(prefix="flow-candidate-", ignore_cleanup_errors=True) as directory:
            self.workdir = directory
            try:
                for position, item in enumerate(queue):
                    remaining = self.remaining()
                    if remaining is not None and remaining <= 0:
                        self.results.append({"allowed": False, "reason": "budget-exhausted", "merged": False,
                                             "not_evaluated": [p["number"] for p in queue[position:]]})
                        break
                    if merges >= MAX_MERGES:
                        self.results.append({"allowed": False, "reason": "merge-cap-reached", "merged": False,
                                             "not_evaluated": [p["number"] for p in queue[position:]]})
                        break
                    result, go_on = self.admit(item, open_prs, policy)
                    self.results.append(result)
                    if not go_on:
                        break
                    if result["merged"]:
                        merges += 1
                        if item["base"]["ref"] == "main":
                            # main moved: its policy, gate identity and writer
                            # lock are read and checked again before features.
                            policy = self.main_policy()
                            if self.apply and not self.writer_locked(policy):
                                self.results.append({"allowed": False, "reason": "exclusive-writer-rules-missing",
                                                     "merged": False})
                                break
                        open_prs = self.api.pages(f"repos/{self.repo}/pulls", parameters={"state": "open"})
            finally:
                self.workdir = None
        return self.results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    controller = None
    try:
        controller = Controller(GitHub(), args.repository, apply=args.apply, token=os.environ.get("GH_TOKEN"))
        print(json.dumps(controller.run(), indent=2))
        return 0
    except (ValueError, KeyError, TypeError, APIError, GitError, OSError) as error:
        print(json.dumps({"error": str(error), "results": controller.results if controller else []}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
