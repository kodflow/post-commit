"""Promote develop to the trunk of one repository, on the order of a person.

  promote.py administrator TARGET LOGIN...   exit 1 unless each person is one of the target
  promote.py order TARGET LOGIN...   on a person's command: find or open the promotion to follow
  promote.py follow TARGET           follow that one until it is merged and published, red or refused
  promote.py overdue TARGET TRUNK    exit 1 when a promotion has been open for more than a day

promote.yml runs administrator, then order, then follow. After FOLLOW_FOR it
starts itself again with the number: that run calls follow alone, which never
opens nor closes a promotion. What a promotion needs to merge is promotion.py's business.

This repository's logs are public. A line printed here names the target and
nothing else about a private one: job names, reasons and GitHub's answers go on
the pull request of the target. Its number goes from a step to the next in a
file, and to the next run in its event: GitHub prints the env of every step.

Any call may be lost after GitHub acted on it, so each write first looks at what
is already there, and retry() may run the whole of it again.
"""

import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from flow_api import APIError, GitHub, repository_name
from flow_policy import POLICY_PATH, PROMOTION_PREFIX, SKIPS_CI, policy_version
from promotion import (BOT_LOGIN, GATE_JOB, MERGED, READY, RED, RED_CONCLUSIONS, REFUSED, WAITING, Decision, Finding,
                       Facts, branch_name, changed_ci_files, judge, policy_for, post_status, read_file, settle)

LOOK_EVERY = 60             # seconds between two looks
FOLLOW_FOR = 50 * 60        # the App's token lasts one hour
RETRY_AFTER = (10, 20, 40, 60)
# GitHub starts the runs of a push, and those chained to them, a little later.
SETTLED_AFTER = timedelta(minutes=3)
CHAINED_WITHIN = timedelta(minutes=2)
# A command replaces the run in progress, which may still owe a report on the
# promotions before it: they are all looked at again, for as long as this.
REPORTED_FOR = timedelta(days=1)
OVERDUE_AFTER = timedelta(days=1)
# A run is listed as soon as it is queued, however long it then waits for a machine.
STARTED_WITHIN = timedelta(minutes=30)
QUICK_SUMMARY = "ci-develop"
LOGIN = re.compile(r"[A-Za-z0-9_\[\]-]+")
ORDERED_BY = re.compile(r"<!-- promote:by=([A-Za-z0-9_-]+) -->")
MAX_LISTED = 300            # GitHub cuts a body at 65,536 characters


class Stop(Exception):
    """The run ends red. The message goes to the public log; detail is printed
    there only for a public target."""

    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail
        self.due = None     # a promotion another run has to follow


class NothingToPromote(Stop):
    """The trunk already holds every commit of develop."""


def when(text):
    return datetime.fromisoformat(text)


def is_promotion(repo, trunk, pr):
    """Opened by the App from a promote/ branch, whatever became of it."""
    return ((pr.get("user") or {}).get("login") == BOT_LOGIN and pr["base"]["ref"] == trunk
            and pr["head"]["ref"].startswith(PROMOTION_PREFIX)
            and (pr["head"].get("repo") or {}).get("full_name") == repo)


def open_promotions(api, repo, trunk):
    """The latest first; there is one at most unless somebody reopened another."""
    listed = api.pages(f"repos/{repo}/pulls", parameters={"state": "open", "base": trunk})
    return sorted((pr for pr in listed if is_promotion(repo, trunk, pr)), key=lambda pr: -pr["number"])


def unless_stalled(facts, decision, now):
    """The decision, or a refusal when the checks never started, or the secret
    scanner never concluded: no run will ever end the wait."""
    never = [item for item in decision.findings
             if item.reason in ("full-not-started", "check-not-started", "scan-not-concluded")]
    if (decision.outcome != WAITING or not never or now - facts.since < STARTED_WITHIN
            or any(run["status"] != "completed" for run in facts.runs.values())):
        return decision
    return Decision(REFUSED, tuple(Finding(REFUSED, item.reason, item.subject) for item in never))


def install_rules(api, repo, trunk, policy=None, saved_on=None):
    """The first promotion installs the rules of its policy; the next ones put
    back those of the trunk, which the former promotion may have changed."""
    # Imported late: a run that only follows does not need it.
    from rules import install, reconcile
    report = (install(api, repo, policy, saved_on=saved_on, apply=True) if policy
              else reconcile(api, repo, trunk, apply=True))
    # A full run would end on a merge GitHub refuses.
    if report.get("blockers"):
        raise ValueError("a person must first settle " + "; ".join(report["blockers"]))


def bullets(items):
    lines = [f"- {item}" for item in items[:MAX_LISTED]]
    if len(items) > MAX_LISTED:
        lines.append(f"- and {len(items) - MAX_LISTED} more")
    return "\n".join(lines) or "None."


def code(text):
    return "`" + str(text).replace("`", "'") + "`"


class Promoter:
    def __init__(self, api, repo, *, sleep=time.sleep, now=lambda: datetime.now(timezone.utc), log=print):
        self.api, self.sleep, self.now, self.log = api, sleep, now, log
        self.public, self.said, self.placed, self.left = False, None, {}, None
        found = self.retry("read the repository", lambda: api.request("GET", f"repos/{repository_name(repo)}"))
        # GitHub's own spelling: heads are compared with it.
        self.repo, self.trunk = found["full_name"], found["default_branch"]
        self.public = found.get("private") is False

    # --- plumbing ---

    def say(self, text, detail=""):
        line = f"{text}: {detail}" if detail and self.public else text
        if line != self.said:
            self.log(line)
            self.said = line

    def retry(self, action, call):
        """Every error of GitHub is tried again, then ends the run."""
        for pause in (*RETRY_AFTER, None):
            try:
                return call()
            except (APIError, OSError, json.JSONDecodeError) as error:
                answer = f"HTTP {error.status}" if getattr(error, "status", None) else "no usable answer"
                if pause is None:
                    raise Stop(f"cannot {action}: {answer} from GitHub, {len(RETRY_AFTER) + 1} times",
                               getattr(error, "message", "")) from error
                self.log(f"cannot {action} yet: {answer} from GitHub, next try in {pause} s")
                self.sleep(pause)

    def get(self, path):
        return self.api.request("GET", f"repos/{self.repo}/{path}")

    def absent(self, path):
        """What GET gives, None on a 404."""
        try:
            return self.get(path)
        except APIError as error:
            if error.status == 404:
                return None
            raise

    def comment(self, number, marker, text):
        """Once for a marker, however often the run looks."""
        def write():
            endpoint = f"repos/{self.repo}/issues/{number}/comments"
            for item in self.api.pages(endpoint):
                if (item.get("user") or {}).get("login") == BOT_LOGIN and marker in (item.get("body") or ""):
                    return
            self.api.request("POST", endpoint, {"body": f"{text}\n\n{marker}"})
        self.retry("comment on the pull request", write)

    # --- reading ---

    def merged_since(self, base, commit):
        """The pull requests of develop that commit holds and base does not."""
        spec = f"compare/{base}...{commit}"
        since = when(self.get(spec + "?per_page=1")["merge_base_commit"]["commit"]["committer"]["date"])
        commits = {item["sha"] for item in self.api.pages(f"repos/{self.repo}/{spec}", "commits")}
        found, page = [], 1
        while True:
            listed = self.get("pulls?state=closed&base=develop&sort=updated&direction=desc"
                              f"&per_page=100&page={page}")
            found += [pr for pr in listed if pr["merged_at"] and pr["merge_commit_sha"] in commits]
            # A pull request merged since then was updated since then.
            if len(listed) < 100 or when(listed[-1]["updated_at"]) < since:
                return sorted(found, key=lambda pr: pr["number"])
            page += 1

    def brought_by(self, commit):
        """The pull request that brought a commit into develop, or None."""
        return next((pr for pr in self.get(f"commits/{commit}/pulls")
                     if pr["merged_at"] and pr["base"]["ref"] == "develop"), None)

    def quick_jobs(self, policy, pr):
        """The jobs of the last quick run on a pull request to develop; None
        when GitHub lists no such run, which it deletes after a while."""
        runs = [run for run in self.api.pages(f"repos/{self.repo}/actions/runs", "workflow_runs",
                                              {"head_sha": pr["head"]["sha"], "event": "pull_request"})
                if run["path"].split("@")[0] == policy["quick"]]
        if not runs:
            return None
        run = max(runs, key=lambda item: item["id"])
        return self.api.pages(f"repos/{self.repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")

    def quick_status(self, pr):
        """The state of the latest status named as the quick summary, or None."""
        # GitHub lists the latest first.
        listed = self.api.pages(f"repos/{self.repo}/commits/{pr['head']['sha']}/statuses")
        return next((item["state"] for item in listed if item["context"] == QUICK_SUMMARY), None)

    def require_quick(self, policy, pr):
        """Stop unless what is left of the quick summary on a pull request is
        green. True when nothing is left of it: GitHub no longer keeps the run.
        The full run of the promotion tests the commit either way. Only a
        complete, successful read says that nothing is there."""
        jobs = self.retry("read its quick run", lambda: self.quick_jobs(policy, pr))
        if jobs is None:
            state = self.retry("read its statuses", lambda: self.quick_status(pr))
            if state is None:
                return True
            green = state == "success"
        else:
            green = [job["conclusion"] for job in jobs if job["name"] == QUICK_SUMMARY] == ["success"]
        if not green:
            raise Stop(f"the last pull request merged into develop has no green {QUICK_SUMMARY}", f"#{pr['number']}")
        return False

    def recently_merged(self, other_than=None):
        """The promotions whose report may still be due, leaving out one number:
        the last one merged, and those merged since REPORTED_FOR."""
        since = self.now() - REPORTED_FOR
        found, page = [], 1
        while True:
            listed = self.get(f"pulls?state=closed&base={quote(self.trunk, safe='')}&sort=updated&direction=desc"
                              f"&per_page=100&page={page}")
            found += [pr for pr in listed if pr["merged_at"] and pr["number"] != other_than
                      and is_promotion(self.repo, self.trunk, pr)]
            found.sort(key=lambda pr: when(pr["merged_at"]), reverse=True)
            # A pull request merged since then was updated since then.
            if len(listed) < 100 or (found and when(listed[-1]["updated_at"]) < min(since, when(found[0]["merged_at"]))):
                return found[:1] + [pr for pr in found[1:] if when(pr["merged_at"]) >= since]
            page += 1

    def push_runs(self, pr):
        """The runs that the push of a merged promotion started on the trunk,
        without those a later run of the same workflow cancelled.

        A release or a deployment is often chained to them (workflow_run). Such
        a run does not say what started it, and its commit is the tip of the
        trunk when it starts, which a later promotion may have moved: it counts
        when it starts right after one ends, whatever its commit. Two promotions
        merged within CHAINED_WITHIN may each count a release of the other.
        """
        endpoint = f"repos/{self.repo}/actions/runs"
        kept = [run for run in self.api.pages(endpoint, "workflow_runs", {
            "head_sha": pr["merge_commit_sha"], "event": "push"}) if run["head_branch"] == self.trunk]
        chained = sorted(self.api.pages(endpoint, "workflow_runs", {
            "event": "workflow_run", "branch": self.trunk, "created": ">=" + pr["merged_at"]}) if kept else (),
            key=lambda run: run["created_at"])
        for run in chained:
            if any(parent["status"] == "completed"
                   and timedelta(0) <= when(run["created_at"]) - when(parent["updated_at"]) <= CHAINED_WITHIN
                   for parent in kept):
                kept.append(run)
        last = {run["path"]: run["id"] for run in sorted(kept, key=lambda run: run["id"])}
        return [run for run in kept if run["conclusion"] != "cancelled" or run["id"] == last[run["path"]]]

    # --- a person's command ---

    def require_administrator(self, login):
        if not LOGIN.fullmatch(login):
            raise Stop("the person who started this run has no usable login")
        found = self.retry("read the person's permission", lambda: self.absent(f"collaborators/{login}/permission"))
        if (found or {}).get("permission") != "admin":
            raise Stop(f"{login} is not an administrator of {self.repo}: nothing was done")

    def order(self, logins):
        """The number of the promotion to follow, opened when there is none."""
        for login in dict.fromkeys(logins):
            self.require_administrator(login)
        # This run replaced the one that followed the open promotion, and those
        # whose report is due. Whatever it ends on, it follows one of them, which
        # reports the others, or hands it over.
        self.left = None
        try:
            return self.promote(logins[-1])
        except Stop as error:
            error.due = self.left
            raise

    def open_promotions(self):
        return self.retry("list the open promotions", lambda: open_promotions(self.api, self.repo, self.trunk))

    def due(self, merged):
        """Those whose report has to wait; the others are reported."""
        return [pr for pr in merged if self.report(pr) is None]

    def promote(self, login):
        opened, dead = self.open_promotions(), []
        self.left = opened[0]["number"] if opened else None
        due = self.due(self.retry("read the last promotions", self.recently_merged))
        for pr in opened:
            facts, decision = self.retry("judge the open promotion",
                                         lambda number=pr["number"]: judge(self.api, self.repo, number))
            if unless_stalled(facts, decision, self.now()).outcome not in (RED, REFUSED):
                self.say("a promotion is already open: following it", f"#{pr['number']}")
                return pr["number"]
            dead.append(pr)
        self.left = due[0]["number"] if due else None
        try:
            commit, trunk_sha, policy, enrolling, unkept = self.check_develop()
        except NothingToPromote:
            if not due:
                raise
            self.say("nothing new to promote: following the last promotion", f"#{self.left}")
            return self.left
        # Before the former one is closed: what stops here leaves it as it is.
        if enrolling:
            self.install(commit, policy, login)
        else:
            self.keep_rules()
        for pr in dead:
            self.abandon(pr)
        return self.open(commit, trunk_sha, login, dead, unkept)

    def check_develop(self):
        """(tip of develop, tip of the trunk, policy, whether the trunk still
        has no version 2, the pull request whose quick run is no longer kept or
        None), when that tip can be promoted."""
        develop = self.retry("read develop", lambda: self.absent("branches/develop"))
        if develop is None:
            raise Stop("this repository has no develop")
        commit = develop["commit"]["sha"]
        trunk_sha = self.retry("read the trunk", lambda: self.get(f"branches/{quote(self.trunk, safe='')}"))["commit"]["sha"]
        raw = self.retry("read the policy", lambda: read_file(self.api, self.repo, POLICY_PATH, commit))
        if policy_version(raw) != 2:
            raise Stop("develop holds no version 2 policy: this command does not apply to this repository")
        try:
            policy = policy_for(raw, self.trunk)
        except ValueError as error:
            raise Stop("the policy on develop is not valid (promotion.py check-policy says why)", str(error)) from error
        ahead = self.retry("compare develop with the trunk",
                           lambda: self.get(f"compare/{trunk_sha}...{commit}?per_page=1"))["ahead_by"]
        if not ahead:
            raise NothingToPromote("nothing to promote: the trunk holds every commit of develop")
        unkept = None
        if "quick" in policy:
            last = self.retry("read the last pull request of develop", lambda: self.brought_by(commit))
            if last and self.require_quick(policy, last):
                unkept = last["number"]
                self.say(f"::warning::the quick run of the last pull request merged into develop is no longer kept "
                         f"(or never ran): nothing says {QUICK_SUMMARY} was green, the full run will test it",
                         f"#{unkept}")
        current = self.retry("read the policy", lambda: read_file(self.api, self.repo, POLICY_PATH, trunk_sha))
        # As in promotion.effective_policy: anything else there is judged as it is.
        return commit, trunk_sha, policy, current is None or policy_version(current) == 1, unkept

    def install(self, commit, policy, login):
        """The first promotion: the branch rules go on before it is opened."""
        number = self.retry("find the pull request that brought the policy", lambda: self.policy_brought_by(commit))
        if number is None:
            raise Stop("no pull request to develop brought the version 2 policy: the former rules have no place to be saved")
        try:
            self.retry("install the branch rules", lambda: install_rules(self.api, self.repo, self.trunk, policy, number))
        except (Stop, ValueError) as error:
            detail = getattr(error, "detail", "") or str(error)
            self.comment(number, f"<!-- promote:rules {commit} -->",
                         f"@{login} the branch rules could not be installed, so no promotion was opened: {code(detail)}")
            raise Stop("the branch rules could not be installed; the reason is on the pull request that brought the policy",
                       detail) from error
        self.say("branch rules installed")

    def keep_rules(self):
        try:
            self.retry("read the branch rules", lambda: install_rules(self.api, self.repo, self.trunk))
        except (Stop, ValueError) as error:
            raise Stop("the branch rules would refuse this promotion (flow/rules.py --repository says why)",
                       getattr(error, "detail", "") or str(error)) from error

    def policy_brought_by(self, commit):
        origin = None
        for item in self.api.pages(f"repos/{self.repo}/commits", parameters={"sha": commit, "path": POLICY_PATH}):
            if policy_version(read_file(self.api, self.repo, POLICY_PATH, item["sha"])) != 2:
                break
            origin = item["sha"]
        found = self.brought_by(origin) if origin else None
        return found and found["number"]

    def open(self, commit, trunk_sha, login, replaced, unkept=None):
        merged = self.retry("list the pull requests to promote", lambda: self.merged_since(trunk_sha, commit))
        files = self.retry("compare the workflows", lambda: changed_ci_files(self.api, self.repo, trunk_sha, commit))
        body = "\n\n".join(filter(None, (
            f"Promotion of `develop` at {commit} to `{self.trunk}`, ordered by @{login}.",
            "Replaces " + ", ".join(f"#{pr['number']}" for pr in replaced) + "." if replaced else "",
            "It merges by itself once its checks are green. Its head never moves; closing it abandons it.",
            f"**Warning:** the quick run of #{unkept}, the last pull request merged into develop, is no longer kept "
            f"by GitHub (or never ran): nothing says its `{QUICK_SUMMARY}` was green. The full run of this promotion "
            "tests the commit." if unkept else "",
            "### Pull requests since the last promotion", bullets([f"#{pr['number']}" for pr in merged]),
            "### Workflows and policy it changes", bullets([code(path) for path in files]),
            f"<!-- promote:by={login} -->")))
        branch = branch_name(commit)

        def create_branch():
            found = self.absent(f"git/ref/heads/{branch}")
            if found is None:
                self.api.request("POST", f"repos/{self.repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
            elif found["object"]["sha"] != commit:
                raise Stop("the branch of this promotion exists on another commit: delete it", branch)

        def create_pull_request():
            for pr in open_promotions(self.api, self.repo, self.trunk):
                if pr["head"]["ref"] == branch:
                    return pr["number"]
            return self.api.request("POST", f"repos/{self.repo}/pulls", {
                "title": f"chore(flow): promote develop to {self.trunk} ({commit[:12]})",
                "head": branch, "base": self.trunk, "body": body})["number"]

        self.retry("create the branch of the promotion, which a branch rule may refuse", create_branch)
        number = self.retry("open the promotion", create_pull_request)
        self.say("promotion opened", f"#{number}")
        return number

    def abandon(self, pr):
        self.retry("close the former promotion", lambda: self.api.request(
            "PATCH", f"repos/{self.repo}/pulls/{pr['number']}", {"state": "closed"}))
        self.delete_branch(pr)
        self.say("former promotion closed", f"#{pr['number']}")

    def delete_branch(self, pr):
        if any(other["head"]["ref"] == pr["head"]["ref"] for other in self.open_promotions()):
            # Another promotion of the same commit: GitHub would close it.
            return

        def delete():
            try:
                self.api.request("DELETE", f"repos/{self.repo}/git/refs/heads/{pr['head']['ref']}")
            except APIError as error:
                # 422 too when the branch is already gone.
                if error.status not in (404, 422):
                    raise
        self.retry("delete the branch of the promotion", delete)

    # --- following ---

    def follow(self, number):
        """0 merged and published, 1 not; None when the time is up."""
        pr = self.retry("read the promotion", lambda: self.get(f"pulls/{number}"))
        if not is_promotion(self.repo, self.trunk, pr):
            raise Stop("the App did not open this pull request as a promotion: it is not followed")
        try:
            return self.watch(number, self.author(pr))
        except Exception as error:
            # The run that follows may be nobody's: GitHub would tell no one.
            detail = f"{error} {getattr(error, 'detail', '')}".strip() if isinstance(error, Stop) else type(error).__name__
            try:
                self.comment(number, f"<!-- promote:stopped {self.now().isoformat()} -->",
                             f"{self.author(pr)} nobody follows this promotion any more: {code(detail)}. "
                             "Give the same command again.")
            except Stop:
                self.log("the pull request could not be told either")
            raise

    @staticmethod
    def author(pr):
        found = ORDERED_BY.search(pr.get("body") or "")
        return f"@{found[1]}" if found else "To the person who ordered it:"

    def watch(self, number, author):
        until = self.now() + timedelta(seconds=FOLLOW_FOR)
        previous = self.retry("read the last promotions", lambda: self.recently_merged(other_than=number))
        # ended: None until this promotion has nothing left to wait for, then
        # whether it went well. The run ends when nothing it knows of is due.
        merged, ended = None, None
        while True:
            previous = self.due(previous)
            if merged is None and ended is None:
                facts, decision = self.retry("look at the promotion",
                                             lambda: settle(self.api, self.repo, number))
                judged, decision = decision, unless_stalled(facts, decision, self.now())
                if decision is not judged:
                    # settle() has just posted that it waits.
                    self.retry("post the refusal", lambda: post_status(self.api, facts, decision))
                self.say(f"promotion {decision.outcome}", "" if decision.reason == decision.outcome else decision.reason)
                if decision.outcome == MERGED:
                    # Read again: facts was read before the merge.
                    merged = self.retry("read the merge", lambda: self.get(f"pulls/{number}"))
                    self.delete_branch(merged)
                elif decision.outcome in (RED, REFUSED):
                    if any(item.reason == "pull-request-closed" for item in decision.findings):
                        self.say("closed without a merge: this promotion is abandoned")
                        self.delete_branch(facts.pr)
                    else:
                        self.explain(facts, decision, author)
                    ended = False
            if merged and ended is None:
                ended = self.report(merged)
                if ended is not None:
                    self.say("published" if ended else "merged, but not all is green after it")
            if ended is not None and not previous:
                return 0 if ended else 1
            if self.now() >= until:
                self.say("still going on: another run takes over")
                return None
            self.sleep(LOOK_EVERY)

    def explain(self, facts, decision, author):
        """The one comment on a promotion that did not merge."""
        pr, policy = facts.pr, facts.policy or {}
        merged = self.retry("list its pull requests",
                            lambda: self.merged_since(pr["base"]["sha"], pr["head"]["sha"]))
        red = [job for run in facts.runs.values() for job in run["jobs"]
               if job["name"] in decision.red_jobs and job["conclusion"] in RED_CONCLUSIONS]
        lines = [f"{author} this promotion is **{decision.outcome}**, nothing was merged: {code(decision.reason)}"]
        if red:
            lines += ["### Red jobs", bullets([f"[{code(job['name'])}]({job['html_url']}): {job['conclusion']}"
                                               for job in red])]
        if any(item.reason in ("full-not-started", "check-not-started") for item in decision.findings):
            message = self.retry("read the promoted commit", lambda: self.get(f"git/commits/{pr['head']['sha']}"))
            if SKIPS_CI.search(message["message"]):
                lines.append("The message of the promoted commit tells GitHub to skip the CI (`[skip ci]` or the "
                             "like), so no workflow will ever start on it. Merge a pull request whose title and "
                             "commits hold no such instruction into `develop`, then give the same command.")
        own = {*policy.get("promotion_checks", ()), GATE_JOB}
        names = list(dict.fromkeys(job["name"] for job in red if job["name"] not in own))
        if names and "quick" in policy:
            ran, gone = set(), []
            for item in merged:
                jobs = self.retry("read a quick run", lambda item=item: self.quick_jobs(policy, item))
                if jobs is None:
                    gone.append(f"#{item['number']}")
                ran |= {job["name"] for job in jobs or () if job["conclusion"] not in (None, "skipped")}
            unseen = [name for name in names if name not in ran]
            if unseen:
                lines += ["### Not seen in the quick runs still kept" if gone else
                          "### Never run by the quick lane on these pull requests",
                          bullets([code(name) for name in unseen])]
                if gone:
                    lines.append(f"GitHub keeps no quick run of {', '.join(gone[:MAX_LISTED])} any more: "
                                 "these jobs may have run there.")
        lines += ["### Pull requests since the last promotion", bullets([f"#{item['number']}" for item in merged])]
        scans = [run for run in facts.scans if run["status"] == "completed" and run["conclusion"] in RED_CONCLUSIONS]
        if scans:
            lines += ["### Secret scan", bullets([f"[{code(run['name'])}]({run['html_url']}): {run['conclusion']}"
                                                  for run in scans]),
                      "A secret it found must be revoked: it is in the history already. Running the jobs again does "
                      "not clear it: settle it with the scanner, then give the same command."]
        if decision.outcome != RED:
            lines.append("No new run clears this. Once its cause is gone, the same command closes this one "
                         "and takes the tip of `develop`.")
        elif red or not scans:
            lines.append("If a machine failed: \"Re-run failed jobs\", then the same command, which follows this "
                         "same commit. Otherwise correct it on `develop`, then the same command, which closes this "
                         "one and takes the new tip.")
        runs = "-".join(f"{run['id']}.{run.get('run_attempt', 1)}" for _, run in sorted(facts.runs.items()))
        self.comment(pr["number"], f"<!-- promote:{decision.outcome} {runs or 'no-run'} -->", "\n\n".join(lines))

    def report(self, pr):
        """Whether what a merged promotion started on the trunk went well; None
        while it goes on. A red is said once, on the pull request."""
        placed = self.well_placed(pr)
        runs = self.retry("read the runs of the trunk", lambda: self.push_runs(pr))
        # A run that waits for somebody's approval may do so for days.
        if any(run["status"] not in ("completed", "waiting") for run in runs):
            return None
        last = max([when(pr["merged_at"])] + [when(run["updated_at"]) for run in runs if run["status"] == "completed"])
        if self.now() - last < SETTLED_AFTER:
            return None
        red = [run for run in runs if run["conclusion"] in RED_CONCLUSIONS]
        if red:
            self.comment(pr["number"], "<!-- promote:publications -->", "\n\n".join((
                f"{self.author(pr)} this promotion is merged, but what it started on `{self.trunk}` is not all green:",
                bullets([f"[{code(run['name'])}]({run['html_url']}): {run['conclusion']}" for run in red]))))
        return placed and not red

    def well_placed(self, pr):
        """Whether the App merged it, which it does once it is proved."""
        number = pr["number"]
        if number not in self.placed:
            # A list does not say who merged.
            by = (self.retry("read the promotion", lambda: self.get(f"pulls/{number}")).get("merged_by") or {}).get("login")
            reason = "" if by == BOT_LOGIN else "merged-by-somebody-else"
            # Said again when it went well: a lost answer had left it pending.
            decision = Decision(RED, (Finding(RED, reason),)) if reason else Decision(READY)
            self.retry("post the status", lambda: post_status(self.api, Facts(self.repo, self.trunk, pr), decision))
            if reason:
                self.comment(number, f"<!-- promote:{reason} -->", f"{self.author(pr)} this promotion is **red**: @{by or 'ghost'} "
                             "merged it, not the App, so nothing says that its checks were green. "
                             "Look at them, and correct what is red on `develop`.")
            self.placed[number] = not reason
        return self.placed[number]


def overdue(api, repo, trunk, now):
    return [pr["number"] for pr in open_promotions(api, repo, trunk) if now - when(pr["created_at"]) > OVERDUE_AFTER]


def shared_file():
    return Path(os.environ["RUNNER_TEMP"], "promotion")


def number_to_follow():
    """The one order left, or the one this run was started with."""
    if not shared_file().exists():
        given = (json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()).get("inputs") or {}).get("follow") or ""
        if not re.fullmatch(r"[0-9]+", given):
            raise Stop("no number to follow")
        shared_file().write_text(given)
    return int(shared_file().read_text())


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        file.write(f"{name}={value}\n")


def main(argv=None):
    command, *arguments = (sys.argv[1:] if argv is None else argv) or [""]
    if (command, len(arguments)) not in (("follow", 1), ("overdue", 2)) and not (
            command in ("administrator", "order") and len(arguments) > 1):
        print("usage: promote.py administrator TARGET LOGIN... | order TARGET LOGIN... | follow TARGET"
              " | overdue TARGET TRUNK", file=sys.stderr)
        return 2
    promoter = None
    try:
        if command == "overdue":
            if overdue(GitHub(), repository_name(arguments[0]), arguments[1], datetime.now(timezone.utc)):
                print(f"{arguments[0]}: a promotion has been open for more than a day")
                return 1
            return 0
        promoter = Promoter(GitHub(), arguments[0])
        if command == "administrator":
            for login in arguments[1:]:
                promoter.require_administrator(login)
            return 0
        if command == "order":
            shared_file().write_text(str(promoter.order(arguments[1:])))
            return 0
        result = promoter.follow(number_to_follow())
        if result is None:
            output("restart", "true")
        return result or 0
    except (APIError, OSError) as error:
        # overdue only: the others go through retry().
        print(f"{command}: {error}", file=sys.stderr)
        return 1
    except Stop as error:
        detail = f" ({error.detail})" if error.detail and promoter and promoter.public else ""
        print(f"::error::{error}{detail}".replace("\n", " "))
        if error.due:
            shared_file().write_text(str(error.due))
            output("left", "true")
    except Exception as error:  # noqa: BLE001 - its text may hold what a private target answered
        print("".join(traceback.format_tb(error.__traceback__)), file=sys.stderr)
        print(f"::error::unexpected {type(error).__name__}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
