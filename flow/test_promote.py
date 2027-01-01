"""The promotion command: what it opens, follows, closes, reports, and never does."""

import base64
import contextlib
import io
import json
import re
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote

import yaml

import promote
from flow_api import APIError, GitHub
from flow_controller import blob_sha
from promote import Promoter, Stop, main, overdue
from promotion import BOT_LOGIN, SCAN_CHECK, branch_name
from test_flow_policy_v2 import FULL, QUICK, policy_v2

GATE = ".github/workflows/post-commit.yml"
POLICY = ".github/flow-policy.json"
V1 = {"version": 1}
START = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)


def sha(name):
    return blob_sha(name.encode())


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    """A repository with its commits, pull requests and runs, and a clock.

    main holds m0; develop was cut from it and holds the merges of #1 and #2.
    A read or a write it does not know fails the test.
    """

    def __init__(self, private=False):
        self.now, self.private = START, private
        self.admins, self.calls, self.failures = {"owner"}, [], []
        self.commits, self.refs, self.files = {}, {}, {}
        self.pulls, self.runs, self.jobs = {}, [], {}
        self.comments, self.statuses, self.events, self.on_sleep = {}, {}, {}, []
        self.messages = {}
        self.checks = {}
        self.locked, self.policy = True, policy_v2()
        base = self.commit("m0", policy=self.policy)
        self.refs = {"main": base, "develop": base}
        self.feature(1)
        self.feature(2)

    # --- building ---

    def commit(self, name, *parents, policy=None):
        value = sha(name)
        self.commits[value] = {"parents": list(parents), "date": self.now, "policy": policy}
        return value

    def feature(self, number, policy=None, quick=(("ci-develop", "success"), ("unit", "success"), ("e2e", "skipped"))):
        """A pull request merged into develop, with its quick run."""
        self.now += timedelta(minutes=1)
        tip = self.refs["develop"]
        policy = policy or self.commits[tip]["policy"]
        head = self.commit(f"f{number}", tip, policy=policy)
        merge = self.commit(f"d{number}", tip, head, policy=policy)
        self.refs["develop"] = merge
        self.pulls[number] = self.pull(number, "someone", f"feat/{number}", head, "develop", tip, state="closed",
                                       merged=True, merged_at=stamp(self.now), merge_commit_sha=merge)
        if quick:
            self.run(QUICK, head, dict(quick), branch=f"feat/{number}")
        return merge

    def pull(self, number, login, ref, head, base, base_sha, **changes):
        return {"number": number, "state": "open", "merged": False, "merged_at": None, "merge_commit_sha": None,
                "draft": False, "mergeable": True, "created_at": stamp(self.now), "updated_at": stamp(self.now),
                "user": {"login": login}, "body": "", "base": {"ref": base, "sha": base_sha, "repo": {"node_id": "R"}},
                "head": {"ref": ref, "sha": head, "repo": {"full_name": "a/b"}}, **changes}

    def run(self, path, head, jobs, *, event="pull_request", branch=None, status="completed", conclusion=None):
        number = len(self.runs) + 100
        self.runs.append({"id": number, "path": path, "name": Path(path).stem, "head_sha": head, "event": event,
                          "head_branch": branch, "head_repository": {"full_name": "a/b"}, "run_attempt": 1,
                          "status": status, "html_url": f"https://github.test/runs/{number}",
                          "conclusion": conclusion or ("failure" if "failure" in jobs.values() else "success")
                          if status == "completed" else None,
                          "created_at": stamp(self.now), "updated_at": stamp(self.now)})
        self.jobs[number] = [{"name": name, "status": "completed" if result else "in_progress", "conclusion": result,
                              "html_url": f"https://github.test/jobs/{number}/{name}"} for name, result in jobs.items()]
        return self.runs[-1]

    def prove(self, number=None, **jobs):
        """The runs of a promotion: green unless a job says otherwise."""
        pr = self.pulls[number or max(self.pulls)]
        where = {"branch": pr["head"]["ref"]}
        self.run(GATE, pr["head"]["sha"], {"post-commit": "success"}, **where)
        return self.run(FULL, pr["head"]["sha"], {"ci-main": "success", "unit": "success", **jobs}, **where)

    def promotion(self, **changes):
        """An open promotion of the tip of develop, by the App."""
        commit, number = self.refs["develop"], max(self.pulls) + 1
        self.refs[branch_name(commit)] = commit
        self.pulls[number] = self.pull(number, BOT_LOGIN, branch_name(commit), commit, "main", self.refs["main"],
                                       body="<!-- promote:by=owner -->", **changes)
        return number

    # --- answering ---

    def reachable(self, tip):
        found, left = set(), [tip]
        while left:
            item = left.pop()
            if item not in found:
                found.add(item)
                left += self.commits[item]["parents"]
        return found

    def resolve(self, ref):
        return self.refs.get(ref, ref)

    def pages(self, endpoint, field=None, parameters=None):
        path, _, query = endpoint.partition("?")
        assert not query
        response = self.request("GET", path + "?" + "&".join(f"{k}={v}" for k, v in (parameters or {}).items()))
        return response[field] if field else response

    def request(self, method, endpoint, payload=None):
        self.calls.append((method, endpoint, payload))
        for index, (pattern, error, after) in enumerate(self.failures):
            if re.search(pattern, f"{method} {endpoint}"):
                del self.failures[index]
                if after:
                    self.answer(method, endpoint, payload)
                raise error
        return self.answer(method, endpoint, payload)

    def answer(self, method, endpoint, payload):
        path, _, query = endpoint.partition("?")
        query = {key: values[0] for key, values in parse_qs(query).items()}
        path = unquote(path.removeprefix("repos/a/b").removeprefix("repos/A/B").strip("/"))
        for pattern, handler in (
                (r"GET ", lambda: {"full_name": "a/b", "default_branch": "main", "private": self.private}),
                (r"GET collaborators/(.+)/permission", self.permission),
                (r"GET branches/(.+)", self.branch),
                (r"GET git/ref/heads/(.+)", self.ref),
                (r"POST git/refs", lambda: self.create_ref(payload)),
                (r"DELETE git/refs/heads/(.+)", self.delete_ref),
                (r"GET rules/branches/main", self.rules),
                (r"POST git/commits", lambda: {"sha": self.commit(payload["message"], *payload["parents"],
                                                                  policy=self.commits[payload["parents"][1]]["policy"])}),
                (r"POST graphql", lambda: self.move_trunk(payload["variables"]["input"]["refUpdates"][0])),
                (r"GET compare/(\w+)\.\.\.(\w+)", self.compare),
                (r"GET contents/(.+)", lambda name: self.content(name, query["ref"], endpoint)),
                (r"GET commits", lambda: self.history(query)),
                (r"GET commits/(\w+)/pulls", self.pulls_of),
                (r"GET git/commits/(\w+)", lambda commit: {
                    "message": self.messages.get(commit, "feat: change"),
                    "parents": [{"sha": item} for item in self.commits[commit]["parents"]], "tree": {"sha": "tree"}}),
                (r"GET commits/(\w+)/statuses", lambda commit: self.statuses.get(commit, [])),
                (r"GET commits/(\w+)/check-runs", lambda commit: {"check_runs": self.checks.get(commit, [])}),
                (r"POST statuses/(\w+)", lambda commit: self.post_status(commit, payload)),
                (r"GET pulls", lambda: self.list_pulls(query)),
                (r"POST pulls", lambda: self.open(payload)),
                (r"GET pulls/(\d+)", lambda number: dict(self.pulls[int(number)])),
                (r"PATCH pulls/(\d+)", lambda number: self.change(int(number), payload)),
                (r"PUT pulls/(\d+)/merge", lambda number: self.merge(int(number), payload)),
                (r"GET issues/(\d+)/events", lambda number: self.events.get(int(number), [])),
                (r"GET issues/(\d+)/comments", lambda number: self.comments.get(int(number), [])),
                (r"POST issues/(\d+)/comments", lambda number: self.comments.setdefault(int(number), []).append(
                    {"user": {"login": BOT_LOGIN}, "body": payload["body"]})),
                (r"GET actions/runs", lambda: {"workflow_runs": [
                    run for run in self.runs if run["head_sha"] == query.get("head_sha", run["head_sha"])
                    and run["head_branch"] == query.get("branch", run["head_branch"])
                    and run["created_at"] >= query.get("created", "").removeprefix(">=")
                    and run["event"] == query.get("event", run["event"])]}),
                (r"GET actions/runs/(\d+)/attempts/\d+/jobs", lambda number: {"jobs": self.jobs[int(number)]})):
            match = re.fullmatch(pattern, f"{method} {path}")
            if match:
                return handler(*match.groups())
        raise AssertionError(f"unexpected call: {method} {endpoint}")

    def permission(self, login):
        if login.endswith("[bot]"):
            raise APIError("permission", 404)
        return {"permission": "admin" if login in self.admins else "write"}

    def branch(self, name):
        if name not in self.refs:
            raise APIError("branch", 404)
        value = self.refs[name]
        return {"commit": {"sha": value}}

    def ref(self, name):
        if name not in self.refs:
            raise APIError("ref", 404)
        return {"object": {"sha": self.refs[name]}}

    def create_ref(self, payload):
        name = payload["ref"].removeprefix("refs/heads/")
        if name in self.refs:
            raise APIError("ref", 422, message="Reference already exists")
        self.refs[name] = payload["sha"]

    def delete_ref(self, name):
        if self.refs.pop(name, None) is None:
            raise APIError("ref", 422, message="Reference does not exist")

    def compare(self, base, head):
        base, head = self.resolve(base), self.resolve(head)
        before, after = self.reachable(base), self.reachable(head)
        ahead, behind = after - before, before - after
        shared = max(before & after, key=lambda item: self.commits[item]["date"])
        return {"status": "diverged" if ahead and behind else "ahead" if ahead else "behind" if behind else "identical",
                "ahead_by": len(ahead), "commits": [{"sha": item} for item in ahead],
                "merge_base_commit": {"commit": {"committer": {"date": stamp(self.commits[shared]["date"])}}}}

    def content(self, name, ref, endpoint):
        policy = self.commits[self.resolve(ref)]["policy"]
        if name != POLICY or policy is None:
            raise APIError(endpoint, 404)
        data = policy if isinstance(policy, bytes) else json.dumps(policy).encode()
        return {"path": name, "encoding": "base64", "content": base64.b64encode(data), "sha": blob_sha(data)}

    def history(self, query):
        """The commits that changed the policy, the latest first, as GitHub
        simplifies it: the commit of the branch, not its merge."""
        found = [item for item in self.reachable(query["sha"]) if len(self.commits[item]["parents"]) < 2
                 and self.commits[item]["policy"] != next(
                     (self.commits[up]["policy"] for up in self.commits[item]["parents"]), None)]
        return [{"sha": item} for item in sorted(found, key=lambda item: self.commits[item]["date"], reverse=True)]

    def pulls_of(self, commit):
        return [pr for pr in self.pulls.values() if commit in (pr["head"]["sha"], pr["merge_commit_sha"])]

    def post_status(self, commit, payload):
        self.statuses.setdefault(commit, []).insert(0, {**payload, "creator": {"login": BOT_LOGIN}})

    def list_pulls(self, query):
        # GitHub names who merged on the pull request itself only.
        found = [{key: value for key, value in pr.items() if key != "merged_by"} for pr in self.pulls.values()
                 if pr["state"] == query["state"] and pr["base"]["ref"] == query["base"]]
        return sorted(found, key=lambda pr: pr["updated_at"], reverse=True)

    def open(self, payload):
        number = max(self.pulls) + 1
        self.pulls[number] = self.pull(number, BOT_LOGIN, payload["head"], self.refs[payload["head"]], payload["base"],
                                       self.refs[payload["base"]], body=payload["body"], title=payload["title"])
        return self.pulls[number]

    def change(self, number, payload):
        self.pulls[number].update(payload, updated_at=stamp(self.now))
        return self.pulls[number]

    def rules(self):
        if not self.locked:
            raise APIError("rules", 403, message="Upgrade to GitHub Pro or make this repository public")
        return []

    def move_trunk(self, payload):
        assert (payload["name"], payload["force"]) == ("refs/heads/main", False)
        if self.refs["main"] != payload["beforeOid"]:
            raise APIError("graphql")
        self.refs["main"] = payload["afterOid"]
        # GitHub finds out by itself, a moment later.
        self.on_sleep.insert(0, lambda: [pr.update(
            state="closed", merged=True, merged_at=stamp(self.now), updated_at=stamp(self.now),
            merged_by={"login": BOT_LOGIN}, merge_commit_sha=payload["afterOid"]) for pr in self.pulls.values() if pr["head"]["sha"] == self.commits[
                payload["afterOid"]]["parents"][1] and pr["base"]["ref"] == "main"])

    def merge(self, number, payload, by=BOT_LOGIN):
        pr = self.pulls[number]
        assert payload["sha"] == pr["head"]["sha"]
        parents = [self.refs["main"]] + ([payload["sha"]] if payload["merge_method"] == "merge" else [])
        merged = self.commit(f"p{number}", *parents, policy=self.commits[payload["sha"]]["policy"])
        self.refs["main"] = merged
        pr.update(state="closed", merged=True, merged_at=stamp(self.now), updated_at=stamp(self.now), merge_commit_sha=merged,
                  merged_by={"login": by})
        return {"merged": True, "sha": merged}

    # --- looking at what happened ---

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        if self.on_sleep:
            self.on_sleep.pop(0)()

    def writes(self, pattern):
        return [call for call in self.calls if call[0] != "GET" and re.fullmatch(pattern, f"{call[0]} {call[1]}")]

    def said(self, number):
        return [item["body"] for item in self.comments.get(number, [])]


class PromoteCase(unittest.TestCase):
    def setUp(self):
        self.api, self.log = FakeGitHub(), []
        self.installed, self.blockers = [], []

        def install(api, repo, policy, *, saved_on=None, apply=False):
            assert apply
            self.installed.append((policy, saved_on, sorted(api.pulls)))
            return {"blockers": self.blockers}
        def reconcile(api, repo, trunk, *, apply=False):
            assert apply
            self.kept.append((trunk, [number for number, pr in api.pulls.items() if pr["state"] == "open"]))
            return {"blockers": self.blockers}
        self.kept = []
        patcher = patch.dict("sys.modules", rules=types.SimpleNamespace(install=install, reconcile=reconcile))
        patcher.start()
        self.addCleanup(patcher.stop)

    def promoter(self, repo="a/b"):
        return Promoter(self.api, repo, sleep=self.api.sleep, now=lambda: self.api.now, log=self.log.append)

    def order(self, *logins):
        return self.promoter().order(logins or ("owner",))

    def follow(self, number):
        return self.promoter().follow(number)

    def refuses(self, message, *logins):
        with self.assertRaisesRegex(Stop, message):
            self.order(*logins)
        self.assertEqual([call for call in self.api.calls if call[0] != "GET"], [])

    def nothing_opened_or_closed(self):
        self.assertEqual(self.api.writes("POST .*/(pulls|git/refs)|PATCH .*"), [])


class OrderTests(PromoteCase):
    def test_a_command_opens_a_promotion_of_the_tip_of_develop(self):
        tip = self.api.refs["develop"]
        number = self.promoter("A/B").order(("owner",))
        pr = self.api.pulls[number]
        self.assertEqual((pr["head"]["ref"], pr["head"]["sha"], pr["base"]["ref"]), ("promote/" + tip[:12], tip, "main"))
        self.assertEqual(pr["title"], f"chore(flow): promote develop to main ({tip[:12]})")
        self.assertIn("ordered by @owner", pr["body"])
        self.assertIn("- #1\n- #2", pr["body"])
        self.assertIn("### Workflows and policy it changes\n\nNone.", pr["body"])
        self.assertEqual(self.installed, [])

    def test_the_body_names_only_what_the_last_promotion_did_not_hold(self):
        first = self.order()
        self.api.prove()
        self.assertEqual(self.follow(first), 0)
        self.api.feature(8, policy=policy_v2(promotion_checks=["ci-main", "more"]))
        body = self.api.pulls[self.order()]["body"]
        self.assertIn("since the last promotion\n\n- #8\n\n", body)
        self.assertIn("it changes\n\n- `.github/flow-policy.json`", body)

    def test_only_an_administrator_orders(self):
        self.refuses("writer is not an administrator", "writer")
        self.refuses("github-actions.bot. is not an administrator", "github-actions[bot]")
        # Somebody else runs the run of an administrator again.
        self.refuses("writer is not an administrator", "owner", "writer")
        self.refuses("no usable login", "")

    def test_what_develop_must_be(self):
        for change, message in (
                (lambda api: api.refs.pop("develop"), "has no develop"),
                (lambda api: api.feature(3, policy=V1), "no version 2 policy"),
                (lambda api: api.feature(3, policy=b"{"), "no version 2 policy"),
                (lambda api: api.feature(3, policy=policy_v2(more=1)), "not valid"),
                (lambda api: api.feature(3, policy=policy_v2(trunk="master")), "not valid"),
                (lambda api: api.refs.update(develop=api.refs["main"]), "nothing to promote"),
                (lambda api: api.feature(3, quick=[("ci-develop", "failure")]), "no green ci-develop"),
                (lambda api: api.feature(3, quick=[("unit", "success")]), "no green ci-develop")):
            with self.subTest(message=message):
                self.api = FakeGitHub()
                change(self.api)
                self.refuses(message)

    def test_develop_right_after_a_promotion_has_nothing_to_promote(self):
        number = self.api.promotion()
        self.api.prove()
        self.follow(number)
        self.api.calls.clear()
        with self.assertRaisesRegex(Stop, "nothing to promote"):
            self.order()
        self.nothing_opened_or_closed()

    def test_no_quick_run_is_due_without_a_pull_request_or_without_a_ci(self):
        tip = self.api.refs["develop"]
        self.api.refs["develop"] = self.api.commit("direct", tip, policy=policy_v2())
        self.assertTrue(self.order())
        self.api = FakeGitHub()
        self.api.commits[self.api.refs["main"]]["policy"] = {"version": 2}
        self.api.feature(3, policy={"version": 2}, quick=())
        self.assertTrue(self.order())

    def test_an_open_promotion_is_followed_unless_it_is_red_or_refused(self):
        for prove, reopened in ((None, False), ("success", False), ("failure", True)):
            with self.subTest(prove=prove):
                self.api = FakeGitHub()
                number = self.api.promotion()
                if prove:
                    self.api.prove(unit=prove, **{"ci-main": prove})
                self.api.feature(8)
                self.api.calls.clear()
                given = self.order()
                if not reopened:
                    self.assertEqual(given, number)
                    self.nothing_opened_or_closed()
                    continue
                self.assertGreater(given, number)
                self.assertEqual(self.api.pulls[number]["state"], "closed")
                self.assertNotIn(self.api.pulls[number]["head"]["ref"], self.api.refs)
                self.assertEqual(self.api.pulls[given]["head"]["sha"], self.api.refs["develop"])
                self.assertIn(f"Replaces #{number}.", self.api.pulls[given]["body"])

    def test_a_refused_promotion_of_the_same_commit_is_opened_again(self):
        number = self.api.promotion()
        self.api.refs["main"] = self.api.commit("hotfix", self.api.refs["main"], policy=policy_v2())
        given = self.order()
        self.assertEqual(self.api.pulls[number]["state"], "closed")
        self.assertEqual(self.api.pulls[given]["head"], self.api.pulls[number]["head"])
        self.assertEqual(self.api.refs[branch_name(self.api.refs["develop"])], self.api.refs["develop"])

    def test_failed_jobs_run_again_are_followed(self):
        number = self.api.promotion()
        run = self.api.prove(**{"ci-main": "failure"})
        self.assertEqual(self.follow(number), 1)
        run.update(status="in_progress", conclusion=None, run_attempt=2)
        self.assertEqual(self.order(), number)
        run.update(status="completed", conclusion="success")
        for job in self.api.jobs[run["id"]]:
            job["conclusion"] = "success"
        self.assertEqual(self.follow(number), 0)

    def test_a_red_promotion_stays_when_develop_cannot_be_promoted(self):
        number = self.api.promotion()
        self.api.prove(**{"ci-main": "failure"})
        self.api.feature(8, quick=[("ci-develop", "failure")])
        self.refuses("no green ci-develop")
        self.assertEqual(self.api.pulls[number]["state"], "open")

    def test_pull_requests_of_others_are_left_alone(self):
        self.api.pulls[5] = self.api.pull(5, "someone", "promote/" + "a" * 12, "a" * 40, "main", self.api.refs["main"])
        number = self.order()
        self.assertEqual(number, 6)
        self.assertEqual(self.api.pulls[5]["state"], "open")

    def test_a_branch_on_another_commit_stops_the_command(self):
        self.api.refs[branch_name(self.api.refs["develop"])] = self.api.refs["main"]
        self.refuses("exists on another commit")

    def test_a_branch_a_rule_refuses_stops_the_command_and_says_so(self):
        self.api.failures = [("POST .*/git/refs", APIError("refs", 422, message="Repository rule violations found"), False)] * 5
        with self.assertRaisesRegex(Stop, "promotion, which a branch rule may refuse: HTTP 422") as raised:
            self.order()
        self.assertEqual(raised.exception.detail, "Repository rule violations found")
        self.assertEqual(self.api.writes("POST .*/pulls"), [])

    def test_the_rules_of_the_trunk_are_put_back_before_anything_is_closed(self):
        # The former promotion may have changed the policy they come from.
        red = self.api.promotion()
        self.api.prove(**{"ci-main": "failure"})
        self.order()
        self.assertEqual((self.kept, self.installed), ([("main", [red])], []))

    def test_rules_that_would_refuse_it_stop_the_command(self):
        self.blockers = ["ruleset main (main: check required: old)"]
        self.refuses("the branch rules would refuse this promotion")


class EnrolmentTests(PromoteCase):
    def enrol(self, trunk):
        self.api = FakeGitHub()
        for value in self.api.commits.values():
            value["policy"] = trunk
        self.api.feature(3, policy=policy_v2())
        self.api.feature(4)
        self.api.feature(5, policy=policy_v2(exceptions=[]))

    def test_the_first_promotion_installs_the_rules_before_it_opens(self):
        for trunk in (None, V1):
            with self.subTest(trunk=trunk):
                self.enrol(trunk)
                self.installed.clear()
                number = self.order()
                (policy, saved_on, known), = self.installed
                self.assertEqual((policy, saved_on), (policy_v2(exceptions=[]), 3))
                self.assertNotIn(number, known)

    def test_a_first_promotion_already_open_installs_nothing_more(self):
        self.enrol(None)
        number = self.order()
        self.assertEqual(self.order(), number)
        self.assertEqual(len(self.installed), 1)

    def test_a_policy_nobody_brought_by_a_pull_request_has_no_place_for_the_former_rules(self):
        self.enrol(None)
        del self.api.pulls[3]
        self.refuses("no place to be saved")
        self.assertEqual(self.installed, [])

    def test_rules_that_cannot_be_installed_stop_the_command_and_say_why_there(self):
        for error in (ValueError("duplicate ruleset secret-name"), APIError("rules", 403, message="secret-name")):
            with self.subTest(error=error):
                self.enrol(None)
                with patch.object(promote, "install_rules", side_effect=error), \
                        self.assertRaisesRegex(Stop, "could not be installed") as raised:
                    self.order()
                self.assertNotIn("secret-name", str(raised.exception))
                self.assertIn("secret-name", self.api.said(3)[0])
                self.nothing_opened_or_closed()

    def test_a_rule_the_app_cannot_lift_stops_the_command_before_a_full_run(self):
        self.enrol(None)
        self.blockers = ["organization ruleset x (main: approval required)"]
        with self.assertRaisesRegex(Stop, "could not be installed"):
            self.order()
        self.assertIn("a person must first settle organization ruleset x", self.api.said(3)[0])
        self.nothing_opened_or_closed()


class FollowTests(PromoteCase):
    def test_a_green_promotion_merges_and_is_published(self):
        number = self.order()
        commit = self.api.pulls[number]["head"]["sha"]
        self.api.on_sleep = [
            lambda: self.api.prove(),
            lambda: self.api.run(".github/workflows/release.yml", self.api.refs["main"], {"publish": None},
                                 event="push", branch="main", status="in_progress"),
            lambda: self.api.runs[-1].update(status="completed", conclusion="success", updated_at=stamp(self.api.now))]
        self.assertEqual(self.follow(number), 0)
        # What the repositories read to prove a tree: the promoted commit is the
        # second parent of the commit of the trunk.
        self.assertEqual(self.api.commits[self.api.refs["main"]]["parents"][1], commit)
        self.assertNotIn(branch_name(commit), self.api.refs)
        self.assertEqual(self.api.said(number), [])
        self.assertEqual(self.log, [f"promotion opened: #{number}", "promotion waiting: full-not-started; "
                                    "check-not-started: post-commit", "promotion merged", "published"])

    def test_a_red_promotion_says_why_once(self):
        number = self.api.promotion()
        self.api.prove(unit="failure", e2e="failure", windows="failure", **{"ci-main": "failure"})
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(self.follow(number), 1)
        body, = self.api.said(number)
        self.assertTrue(body.startswith("@owner this promotion is **red**, nothing was merged: `check-failure: ci-main`"))
        self.assertRegex(body, r"- \[`windows`\]\(https://github.test/jobs/\d+/windows\): failure")
        # unit ran in the quick lane, e2e was skipped there, windows is unknown to it.
        self.assertIn("Never run by the quick lane on these pull requests\n\n- `e2e`\n- `windows`\n\n", body)
        self.assertIn("since the last promotion\n\n- #1\n- #2\n\n", body)
        self.assertIn("Re-run failed jobs", body)
        self.assertEqual(self.api.writes("PUT .*|PATCH .*|DELETE .*"), [])

    def test_a_second_red_attempt_is_said_again(self):
        number = self.api.promotion()
        run = self.api.prove(**{"ci-main": "failure"})
        self.follow(number)
        run["run_attempt"] = 2
        self.follow(number)
        self.assertEqual(len(self.api.said(number)), 2)

    def test_a_refused_promotion_says_why(self):
        number = self.api.promotion()
        self.api.prove(**{"ci-main": "skipped"})
        self.assertEqual(self.follow(number), 1)
        self.assertIn("**refused**, nothing was merged: `check-skipped: ci-main`", self.api.said(number)[0])
        number = self.api.promotion()
        self.api.prove()
        self.api.failures = [(r"PUT .*/merge", APIError("merge", 405, message="Not allowed"), False)]
        self.assertEqual(self.follow(number), 1)
        self.assertIn("merge-refused-405: Not allowed", self.api.said(number)[0])

    def test_closing_it_stops_the_run_without_a_comment(self):
        number = self.api.promotion()
        self.api.on_sleep = [lambda: self.api.pulls[number].update(state="closed")]
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(self.api.said(number), [])
        self.assertIn("closed without a merge: this promotion is abandoned", self.log)
        self.nothing_opened_or_closed()

    def test_checks_that_never_start_are_refused_after_half_an_hour(self):
        number = self.api.promotion()
        started = self.api.now
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(self.api.now - started, timedelta(minutes=30))
        self.assertIn("**refused**, nothing was merged: `full-not-started; check-not-started: post-commit`",
                      self.api.said(number)[0])
        self.assertEqual(self.api.statuses[self.api.pulls[number]["head"]["sha"]][0], {
            "context": "flow-promotion", "state": "failure", "creator": {"login": BOT_LOGIN},
            "description": "full-not-started; check-not-started: post-commit"})
        # The next command does not follow it again for nothing.
        self.assertNotEqual(self.order(), number)
        self.assertEqual(self.api.pulls[number]["state"], "closed")

    def test_the_half_hour_counts_from_the_last_opening(self):
        number = self.api.promotion()
        self.api.now += timedelta(hours=2)
        self.api.events[number] = [{"event": "reopened", "created_at": stamp(self.api.now)}]
        self.assertEqual(self.order(), number)
        reopened = self.api.now
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(self.api.now - reopened, timedelta(minutes=30))

    def test_a_check_still_going_on_is_not_a_check_that_never_started(self):
        number = self.api.promotion()
        gate = self.api.run(GATE, self.api.pulls[number]["head"]["sha"], {"post-commit": None}, status="queued",
                            branch=self.api.pulls[number]["head"]["ref"])
        self.assertIsNone(self.follow(number))
        gate.update(status="completed", conclusion="success")
        self.api.jobs[gate["id"]][0].update(status="completed", conclusion="success")
        self.assertEqual(self.follow(number), 1)
        self.assertIn("nothing was merged: `full-not-started`", self.api.said(number)[0])

    def test_when_the_time_is_up_another_run_takes_over(self):
        number = self.api.promotion()
        full = self.api.prove()
        full.update(status="in_progress", conclusion=None)
        started = self.api.now
        self.assertIsNone(self.follow(number))
        self.assertEqual(self.api.now - started, timedelta(minutes=50))
        full.update(status="completed", conclusion="success")
        self.assertEqual(self.follow(number), 0)

    def test_a_restart_on_a_merged_promotion_reports_it_and_opens_nothing(self):
        number = self.api.promotion()
        self.api.prove()
        self.api.merge(number, {"sha": self.api.refs["develop"], "merge_method": "merge"})
        self.api.feature(9)
        self.api.run(".github/workflows/release.yml", self.api.refs["main"], {"publish": "failure"}, event="push", branch="main")
        self.api.calls.clear()
        self.assertEqual(self.follow(number), 1)
        self.nothing_opened_or_closed()
        body, = self.api.said(number)
        self.assertRegex(body, r"^@owner this promotion is merged, but .* `main` .*\n\n- \[`release`\]\(.*\): failure")

    def test_only_a_promotion_of_the_app_is_followed(self):
        for number in (2, 5):
            self.api.pulls[5] = self.api.pull(5, "someone", "promote/" + "a" * 12, "a" * 40, "main", self.api.refs["main"])
            with self.assertRaisesRegex(Stop, "did not open"):
                self.follow(number)
        self.assertEqual([call for call in self.api.calls if call[0] != "GET"], [])


    def test_a_merge_whose_answer_was_lost_ends_with_a_green_status(self):
        number = self.api.promotion()
        self.api.prove()
        self.api.failures = [(r"PUT .*/merge", APIError("merge", 502), True)]
        self.assertEqual(self.follow(number), 0)
        states = [item["state"] for item in self.api.statuses[self.api.pulls[number]["head"]["sha"]]]
        self.assertEqual(states, ["success", "pending", "success"])

    def test_without_rules_the_trunk_is_moved_and_the_promotion_followed(self):
        self.api.locked = False
        number = self.api.promotion()
        pr = self.api.pulls[number]
        pr["merge_commit_sha"] = self.api.commit("trial", pr["base"]["sha"], pr["head"]["sha"])
        self.api.prove()
        self.assertEqual(self.follow(number), 0)
        self.assertEqual(self.api.writes("PUT .*"), [])
        self.assertEqual(self.api.refs["main"], pr["merge_commit_sha"])
        self.assertEqual(self.api.commits[self.api.refs["main"]]["parents"], [pr["base"]["sha"], pr["head"]["sha"]])
        self.assertEqual([item["state"] for item in self.api.statuses[pr["head"]["sha"]]], ["success"])
        self.assertNotIn(pr["head"]["ref"], self.api.refs)

    def test_a_promotion_somebody_else_merged_is_never_said_green(self):
        for method in ("merge", "squash"):
            self.api = FakeGitHub()
            number = self.api.promotion()
            self.api.prove(**{"ci-main": "failure"})
            self.assertEqual(self.follow(number), 1)
            self.api.merge(number, {"sha": self.api.pulls[number]["head"]["sha"], "merge_method": method}, by="someone")
            for _ in range(2):
                self.assertEqual(self.follow(number), 1)
            states = [item["state"] for item in self.api.statuses[self.api.pulls[number]["head"]["sha"]]]
            self.assertEqual(set(states), {"failure"})
            self.assertEqual(len(self.api.said(number)), 2)
            self.assertIn("**red**: @someone merged it, not the App", self.api.said(number)[1].replace("`", ""))

    def test_a_rate_limit_on_the_merge_is_waited_for(self):
        number = self.api.promotion()
        self.api.prove()
        self.api.failures = [(r"PUT .*/merge", APIError(
            "merge", 403, message="You have exceeded a secondary rate limit. Please wait"), False)]
        self.assertEqual(self.follow(number), 0)
        self.assertEqual(self.api.said(number), [])

    def test_a_closed_promotion_leaves_the_branch_another_one_uses(self):
        number = self.api.promotion()
        self.api.pulls[number]["state"] = "closed"
        newer = self.api.promotion()
        branch = self.api.pulls[newer]["head"]["ref"]
        self.assertEqual(self.follow(number), 1)
        self.assertIn(branch, self.api.refs)
        self.api.pulls[newer]["state"] = "closed"
        self.assertEqual(self.follow(newer), 1)
        self.assertNotIn(branch, self.api.refs)


class PublicationTests(PromoteCase):
    def merged(self):
        number = self.api.promotion()
        self.api.prove()
        self.api.merge(number, {"sha": self.api.refs["develop"], "merge_method": "merge"})
        return number

    def publish(self, conclusion="success", name="release", event="push", **more):
        return self.api.run(f".github/workflows/{name}.yml", self.api.refs["main"], {}, event=event,
                            branch="main", conclusion=conclusion, **more)

    def test_a_release_chained_to_the_push_counts(self):
        number = self.merged()
        self.publish(name="ci")
        self.api.now += timedelta(seconds=30)
        self.publish("failure", event="workflow_run")
        self.api.now += timedelta(minutes=30)
        # Another workflow of another pull request ended: not ours.
        self.publish("failure", name="stranger", event="workflow_run")
        self.assertEqual(self.follow(number), 1)
        self.assertIn("release", self.api.said(number)[0])
        self.assertNotIn("stranger", self.api.said(number)[0])

    def test_a_release_chained_after_the_trunk_moved_still_counts(self):
        former = self.merged()
        push = self.publish(name="ci", status="in_progress")
        self.api.feature(9)
        later = self.merged()
        # It starts on the tip of the trunk, which is now the later promotion.
        push.update(status="completed", conclusion="success", updated_at=stamp(self.api.now))
        self.publish("failure", event="workflow_run")
        self.assertEqual(self.follow(later), 0)
        self.assertIn("release", self.api.said(former)[0])

    def test_a_failed_release_is_said_whatever_comes_after_it(self):
        number = self.merged()
        self.publish(name="ci")
        self.publish("failure", event="workflow_run")
        self.publish(event="workflow_run")
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(self.api.said(number)[0].count("[`release`]"), 1)

    def test_a_deployment_that_replaces_its_own_former_run_is_judged_on_the_last(self):
        number = self.merged()
        self.publish(name="ci")
        self.publish("cancelled", name="docs")
        self.publish(name="docs", event="workflow_run")
        self.assertEqual(self.follow(number), 0)
        self.assertEqual(self.api.said(number), [])

    def test_a_run_that_waits_for_an_approval_is_not_waited_for(self):
        number = self.merged()
        self.publish(status="waiting")
        self.assertEqual(self.follow(number), 0)

    def test_a_new_command_first_finishes_the_last_report(self):
        number = self.merged()
        self.publish("failure")
        self.api.now += timedelta(hours=5)
        self.api.feature(9)
        self.api.calls.clear()
        self.order()
        self.assertEqual(len(self.api.said(number)), 1)
        endpoints = [endpoint for method, endpoint, _ in self.api.calls if method == "POST" and "/statuses/" not in endpoint]
        self.assertEqual(endpoints[0], f"repos/a/b/issues/{number}/comments")
        self.assertIn("repos/a/b/pulls", endpoints)
        self.order()
        self.assertEqual(len(self.api.said(number)), 1)

    def test_the_same_command_again_follows_what_is_being_published(self):
        number = self.merged()
        run = self.publish(status="in_progress")
        self.assertEqual(self.order(), number)
        self.api.on_sleep = [lambda: run.update(status="completed", conclusion="failure", updated_at=stamp(self.api.now))]
        self.assertEqual(self.follow(number), 1)
        self.assertIn("release", self.api.said(number)[0])
        with self.assertRaisesRegex(Stop, "nothing to promote"):
            self.order()

    def test_a_command_that_stops_hands_over_the_reports_that_are_due(self):
        number = self.merged()
        self.publish(status="in_progress")
        self.api.feature(9, quick=(("ci-develop", "failure"),))
        started = self.api.now
        with self.assertRaisesRegex(Stop, "no green ci-develop") as raised:
            self.order()
        self.assertEqual((raised.exception.due, self.api.now), (number, started))
        self.api.runs[-2].update(status="completed", conclusion="success", updated_at=stamp(started))
        self.api.now += timedelta(minutes=5)
        with self.assertRaises(Stop) as raised:
            self.order()
        self.assertIsNone(raised.exception.due)

    def test_a_command_that_cannot_look_hands_over_the_open_promotion(self):
        number = self.api.promotion()
        path = f"GET repos/a/b/pulls/{number}$"
        self.api.failures = [(path, APIError("pulls", 502), False)] * 5
        with self.assertRaises(Stop) as raised:
            self.order()
        self.assertEqual(raised.exception.due, number)
        # A red one has nothing left to follow.
        self.api.prove(number, **{"ci-main": "failure"})
        self.api.feature(9, quick=(("ci-develop", "failure"),))
        with self.assertRaises(Stop) as raised:
            self.order()
        self.assertIsNone(raised.exception.due)

    def test_a_red_promotion_ends_the_run_once_the_former_one_is_reported(self):
        former = self.merged()
        run = self.publish(status="in_progress")
        self.api.feature(9)
        number = self.api.promotion()
        self.api.prove(number, **{"ci-main": "failure"})
        self.api.on_sleep = [lambda: None, lambda: run.update(
            status="completed", conclusion="failure", updated_at=stamp(self.api.now))]
        self.assertEqual(self.follow(number), 1)
        self.assertEqual((len(self.api.said(former)), len(self.api.said(number))), (1, 1))
        # Out of time, the run that takes over keeps the red.
        run.update(status="in_progress")
        self.assertIsNone(self.follow(number))
        run.update(status="completed", conclusion="success")
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(len(self.api.said(number)), 1)

    def test_a_third_command_still_reports_the_first_promotion(self):
        first = self.merged()
        run = self.publish(status="in_progress")
        for number in (9, 10):
            self.api.feature(number)
            if number == 9:
                self.merged()
        # This command replaced the run that was still watching the first one.
        number = self.order()
        self.api.prove(number)
        self.api.on_sleep = [lambda: None, lambda: run.update(
            status="completed", conclusion="failure", updated_at=stamp(self.api.now))]
        self.assertEqual(self.follow(number), 0)
        self.assertIn("release", self.api.said(first)[0])

    def test_an_old_promotion_is_not_looked_at_for_ever(self):
        old = self.merged()
        self.api.now += timedelta(days=2)
        self.api.feature(9)
        last = self.merged()
        self.api.now += timedelta(days=2)
        self.assertEqual([pr["number"] for pr in self.promoter().recently_merged()], [last])
        self.assertEqual([pr["number"] for pr in self.promoter().recently_merged(other_than=last)], [old])

    def test_a_last_report_still_going_on_does_not_hold_the_new_promotion(self):
        former = self.merged()
        run = self.publish(status="in_progress")
        self.api.feature(9)
        number = self.order()
        self.assertEqual(self.api.said(former), [])
        self.api.prove(number)
        self.api.on_sleep = [lambda: None, lambda: run.update(
            status="completed", conclusion="failure", updated_at=stamp(self.api.now))]
        self.assertEqual(self.follow(number), 0)
        self.assertEqual((len(self.api.said(former)), self.api.said(number)), (1, []))


class ErrorTests(PromoteCase):
    def test_a_lost_answer_never_does_a_thing_twice(self):
        lost = APIError("lost", 502)
        for pattern in (r"POST .*/git/refs", r"POST .*/pulls", r"PATCH .*", r"DELETE .*"):
            for done in (True, False):
                with self.subTest(pattern=pattern, done=done):
                    self.api = FakeGitHub()
                    self.api.promotion(draft=True)
                    self.api.failures = [(pattern, lost, done)]
                    number = self.order()
                    self.assertEqual(self.api.failures, [])
                    self.assertEqual([pr["number"] for pr in self.api.pulls.values() if pr["state"] == "open"], [number])
        self.api = FakeGitHub()
        number = self.api.promotion()
        self.api.prove(**{"ci-main": "failure"})
        self.api.failures = [(r"POST .*/comments", lost, True)]
        self.follow(number)
        self.assertEqual(len(self.api.said(number)), 1)

    def test_errors_are_tried_again_a_few_times_then_said(self):
        number = self.api.promotion()
        self.api.prove()
        self.api.failures = [(r"GET .*/pulls/\d+$", APIError("x", 503), False), (r"GET .*/actions/runs", OSError(), False)]
        self.assertEqual(self.follow(number), 0)
        number = self.api.promotion()
        self.api.failures = [(r"GET .*/actions/runs.*event=pull_request", APIError("x", 403, message="Resource not accessible"), False)] * 9
        with self.assertRaisesRegex(Stop, "cannot look at the promotion: HTTP 403 from GitHub, 5 times"):
            self.follow(number)
        self.assertEqual(len(self.api.failures), 4)
        self.assertIn("@owner nobody follows this promotion any more", self.api.said(number)[0])
        self.assertIn("Resource not accessible", self.api.said(number)[0])

    def test_nothing_about_a_private_target_reaches_the_log(self):
        self.api = FakeGitHub(private=True)
        number = self.order()
        self.api.prove(**{"secret-job": "failure", "ci-main": "failure"})
        self.assertEqual(self.follow(number), 1)
        self.assertEqual(self.log, ["promotion opened", "promotion red"])


class ExpiredQuickRunTests(PromoteCase):
    """GitHub deletes old runs and their jobs: absent is not "not green"."""

    WARNING = "is no longer kept"

    def head(self, number):
        return self.api.pulls[number]["head"]["sha"]

    def status(self, number, state):
        self.api.post_status(self.head(number), {"context": "ci-develop", "state": state, "description": ""})

    def test_without_any_check_left_it_goes_on_and_says_so_twice(self):
        self.api.feature(3, quick=())
        number = self.order()
        body = self.api.pulls[number]["body"]
        self.assertIn("**Warning:** the quick run of #3, the last pull request merged into develop, " + self.WARNING, body)
        warning, = [line for line in self.log if self.WARNING in line]
        self.assertTrue(warning.startswith("::warning::"))
        self.assertTrue(warning.endswith(": #3"))

    def test_the_log_of_a_private_target_names_no_pull_request(self):
        self.api = FakeGitHub(private=True)
        self.api.feature(3, quick=())
        self.order()
        warning, = [line for line in self.log if self.WARNING in line]
        self.assertNotIn("#", warning)

    def test_a_green_run_still_kept_says_nothing(self):
        number = self.order()
        self.assertNotIn(self.WARNING, self.api.pulls[number]["body"] + " ".join(self.log))

    def test_a_check_that_is_there_and_not_green_still_refuses(self):
        for result in ("failure", "cancelled", "skipped", None):
            with self.subTest(result=result):
                self.api = FakeGitHub()
                self.api.feature(3, quick=[("ci-develop", result)])
                self.refuses("no green ci-develop")

    def test_a_run_that_lists_no_job_yet_still_refuses(self):
        self.api.feature(3)
        run = self.api.runs[-1]
        run.update(status="queued", conclusion=None)
        self.api.jobs[run["id"]] = []
        self.refuses("no green ci-develop")

    def test_a_status_left_without_its_run_counts(self):
        for state in ("failure", "error", "pending"):
            with self.subTest(state=state):
                self.api = FakeGitHub()
                self.api.feature(3, quick=())
                self.status(3, "success")
                self.status(3, state)  # the latest
                self.refuses("no green ci-develop")
        self.api = FakeGitHub()
        self.api.feature(3, quick=())
        self.status(3, "failure")
        self.status(3, "success")
        number = self.order()
        self.assertNotIn(self.WARNING, self.api.pulls[number]["body"] + " ".join(self.log))

    def test_an_error_of_github_is_not_an_absence(self):
        for pattern, quick in ((r"GET .*/actions/runs\?.*", ()), (r"GET .*/actions/runs/\d+/attempts/.*", (("ci-develop", "success"),)),
                               (r"GET .*/commits/\w+/statuses.*", ())):
            for error in (APIError("x", 502), APIError("x", 404), OSError(), json.JSONDecodeError("cut", "", 0)):
                with self.subTest(pattern=pattern, error=error):
                    self.api = FakeGitHub()
                    self.api.feature(3, quick=quick)
                    self.api.failures = [(pattern, error, False)] * 5
                    self.refuses("cannot read its (quick run|statuses)")

    def test_a_list_not_read_to_its_end_is_not_an_absence(self):
        """The pages of the real client, whose second one is never read."""
        for last, field in ((r"actions/runs\?.*head_sha", "workflow_runs"), (r"commits/\w+/statuses", None)):
            with self.subTest(list=last):
                self.api = FakeGitHub()
                self.api.feature(3, quick=())
                answer, full = self.api.request, [{"path": GATE, "context": "other", "id": 1}] * 100

                def request(method, endpoint, payload=None):
                    if not re.search(last, endpoint) or self.head(3) not in endpoint:
                        return answer(method, endpoint, payload)
                    if re.search(r"[?&]page=1$", endpoint):
                        return {field: full} if field else full
                    raise APIError(endpoint, 502)

                self.api.request = request
                self.api.pages = types.MethodType(GitHub.pages, self.api)
                with self.assertRaisesRegex(Stop, "cannot read its (quick run|statuses): HTTP 502"):
                    self.order()
                self.nothing_opened_or_closed()

    def test_a_red_promotion_does_not_call_never_run_what_is_no_longer_kept(self):
        # The quick run of #1; dropping it from the list would shift the ids.
        self.api.runs[0]["head_sha"] = "gone"
        number = self.api.promotion()
        self.api.prove(unit="failure", windows="failure", **{"ci-main": "failure"})
        self.assertEqual(self.follow(number), 1)
        body, = self.api.said(number)
        self.assertNotIn("Never run by the quick lane", body)
        self.assertIn("### Not seen in the quick runs still kept\n\n- `windows`\n\n", body)
        self.assertIn("GitHub keeps no quick run of #1 any more", body)


class SkippedCommitTests(PromoteCase):
    def test_checks_that_never_start_on_such_a_commit_name_the_cause(self):
        for message, named in (("Merge pull request #3\n\ndocs: [skip ci]", True), ("Merge pull request #3", False)):
            with self.subTest(message=message):
                self.api = FakeGitHub()
                number = self.api.promotion()
                self.api.messages[self.api.pulls[number]["head"]["sha"]] = message
                self.assertEqual(self.follow(number), 1)
                body, = self.api.said(number)
                self.assertIn("full-not-started", body)
                self.assertEqual("`[skip ci]`" in body, named)


class SecretScanTests(PromoteCase):
    def scan(self, number, conclusion, status="completed"):
        self.api.checks[self.api.pulls[number]["head"]["sha"]] = [{
            "name": SCAN_CHECK, "status": status, "conclusion": conclusion, "app": {"slug": "gitguardian"},
            "html_url": "https://github.test/scan/1"}]

    def test_the_red_comment_says_to_revoke_and_not_to_run_again(self):
        number = self.api.promotion()
        self.api.prove()
        self.scan(number, "failure")
        self.assertEqual(self.follow(number), 1)
        body, = self.api.said(number)
        self.assertIn(f"- [`{SCAN_CHECK}`](https://github.test/scan/1): failure", body)
        self.assertIn("revoke", body)
        self.assertIn("Running the jobs again does not clear it", body)
        self.assertNotIn("If a machine failed", body)
        self.assertEqual(self.api.writes("PUT .*"), [])

    def test_a_red_job_beside_it_keeps_the_advice_on_machines(self):
        number = self.api.promotion()
        self.api.prove(**{"ci-main": "failure"})
        self.scan(number, "failure")
        self.follow(number)
        body, = self.api.said(number)
        self.assertIn("revoke", body)
        self.assertIn("If a machine failed", body)

    def test_a_scanner_that_never_answers_is_refused_after_half_an_hour(self):
        number = self.api.promotion()
        self.api.prove()
        self.scan(number, None, "queued")
        start = self.api.now
        self.assertEqual(self.follow(number), 1)
        self.assertGreaterEqual(self.api.now - start, promote.STARTED_WITHIN)
        self.assertLess(self.api.now - start, promote.STARTED_WITHIN + timedelta(minutes=2))
        body, = self.api.said(number)
        self.assertIn(f"scan-not-concluded: {SCAN_CHECK}", body)
        self.assertEqual(self.api.writes("PUT .*"), [])

    def test_both_tokens_may_read_the_checks(self):
        workflow = (Path(promote.__file__).parent.parent / ".github/workflows/promote.yml").read_text()
        self.assertEqual(workflow.count("permission-checks: read"), 2)


class CommandTests(unittest.TestCase):
    def run_main(self, api, *arguments, left=None, event=None):
        """(exit code, outputs, what is printed); left and self.left are the
        number in the file that the steps share, before and after."""
        api.now = datetime.now(timezone.utc)
        text = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, tempfile.NamedTemporaryFile("r") as file, patch.object(promote, "GitHub", lambda: api), \
                patch.dict("os.environ", {
                    "GITHUB_OUTPUT": file.name, "RUNNER_TEMP": folder, "GITHUB_EVENT_PATH": folder + "/event"}), patch.object(promote.time, "sleep", api.sleep), \
                contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
            shared = Path(folder, "promotion")
            if left is not None:
                shared.write_text(left)
            Path(folder, "event").write_text(json.dumps({"inputs": event}))
            code = main(arguments)
            self.left = shared.read_text() if shared.exists() else None
            return code, file.read(), text.getvalue()

    def test_order_gives_the_number(self):
        with patch.object(promote, "install_rules"):
            self.assertEqual(self.run_main(FakeGitHub(), "order", "a/b", "owner", "owner")[:2], (0, ""))
        self.assertEqual(self.left, "3")

    def test_a_stopped_order_names_what_is_left_to_follow(self):
        for due, written in ((7, "left=true\n"), (None, "")):
            stop = Stop("no")
            stop.due = due
            with patch.object(Promoter, "order", side_effect=stop):
                self.assertEqual(self.run_main(FakeGitHub(), "order", "a/b", "owner")[:2], (1, written))
            self.assertEqual(self.left, due and str(due))

    def test_only_an_administrator_passes_the_first_job(self):
        api = FakeGitHub()
        self.assertEqual(self.run_main(api, "administrator", "a/b", "owner", "owner")[0], 0)
        self.assertEqual(self.run_main(api, "administrator", "a/b", "owner", "writer")[0], 1)
        self.assertEqual([call for call in api.calls if call[0] != "GET"], [])

    def test_the_command_replaces_a_run_only_after_that_job(self):
        workflow = (Path(promote.__file__).parent.parent / ".github/workflows/promote.yml").read_text()
        before, check, promoting = re.split(r"\n  (?:check|promote):\n", workflow)
        self.assertNotIn("concurrency:", before + check)
        self.assertIn("promote.py administrator", check)
        self.assertIn("needs: check", promoting)
        # The run that takes over waits for the one that started it, and for a command.
        self.assertIn("cancel-in-progress: ${{ inputs.follow == '' }}", promoting)

    def test_the_workflow_hands_over_after_a_failed_order_too(self):
        workflow = (Path(promote.__file__).parent.parent / ".github/workflows/promote.yml").read_text()
        step = workflow.split("- name: hand over to a new run")[1]
        self.assertIn("if: (!cancelled()) && (steps.follow.outputs.restart == 'true' || steps.order.outputs.left == 'true')", step)
        self.assertIn('$RUNNER_TEMP/promotion', step)

    def test_the_restart_is_asked_only_when_the_time_is_up(self):
        for result, expected in ((None, (0, "restart=true\n")), (0, (0, "")), (1, (1, ""))):
            with patch.object(Promoter, "follow", return_value=result) as follow:
                self.assertEqual(self.run_main(FakeGitHub(), "follow", "a/b", left="3")[:2], expected)
                follow.assert_called_once_with(3)

    def test_the_run_that_takes_over_reads_the_number_in_its_event(self):
        with patch.object(Promoter, "follow", return_value=None) as follow:
            self.assertEqual(self.run_main(FakeGitHub(), "follow", "a/b", event={"follow": "12"})[0], 0)
            follow.assert_called_once_with(12)
        # The step that hands over reads the file, in every run.
        self.assertEqual(self.left, "12")
        for event in (None, {}, {"follow": ""}, {"follow": "1; x"}, {"follow": "-1"}):
            code, _, text = self.run_main(FakeGitHub(), "follow", "a/b", event=event)
            self.assertEqual((code, self.left), (1, None))
            self.assertIn("no number to follow", text)
            self.assertNotIn("; x", text)

    def test_the_workflow_never_prints_the_number(self):
        # GitHub prints the env, the inputs and the script of each step.
        workflow = yaml.safe_load((Path(promote.__file__).parent.parent / ".github/workflows/promote.yml").read_text())
        self.assertNotIn("follow", workflow["run-name"])
        for job in workflow["jobs"].values():
            for step in [{"env": job.get("env"), "with": job.get("outputs"), "run": workflow.get("env")}, *job["steps"]]:
                printed = json.dumps([step.get("env"), step.get("with"), step.get("run"), step.get("name")])
                for secret in ("inputs.follow", "event.inputs", "toJSON", "outputs.number", "outputs.due", "echo $", "cat "):
                    self.assertNotIn(secret, printed)

    def test_an_error_is_a_red_run_that_says_what_it_may(self):
        api = FakeGitHub(private=True)
        api.feature(3, policy=policy_v2(secret_key=1))
        code, _, text = self.run_main(api, "order", "a/b", "owner")
        self.assertEqual(code, 1)
        self.assertIn("::error::the policy on develop is not valid", text)
        self.assertNotIn("secret_key", text)
        api.private = False
        self.assertIn("secret_key", self.run_main(api, "order", "a/b", "owner")[2])
        with patch.object(Promoter, "order", side_effect=KeyError("secret")):
            code, _, text = self.run_main(api, "order", "a/b", "owner")
        self.assertEqual(code, 1)
        self.assertIn("::error::unexpected KeyError", text)
        self.assertNotIn("secret", text)

    def test_usage(self):
        for arguments in ((), ("order", "a/b"), ("follow",), ("follow", "a/b", "3"), ("overdue", "a/b"), ("administrator", "a/b"), ("other", "a/b", "1")):
            self.assertEqual(self.run_main(FakeGitHub(), *arguments)[0], 2)

    def test_a_promotion_open_for_more_than_a_day_is_overdue(self):
        api = FakeGitHub()
        number = api.promotion()
        self.assertEqual(overdue(api, "a/b", "main", api.now + timedelta(hours=23)), [])
        self.assertEqual(overdue(api, "a/b", "main", api.now + timedelta(hours=25)), [number])
        opened = datetime.fromisoformat(api.pulls[number]["created_at"])
        with patch.object(promote, "datetime", wraps=datetime) as clock:
            for age, code in ((timedelta(days=1), 0), (timedelta(days=1, seconds=1), 1)):
                clock.now.return_value = opened + age
                self.assertEqual(self.run_main(api, "overdue", "a/b", "main")[0], code)
            api.pulls[number]["state"] = "closed"
            self.assertEqual(self.run_main(api, "overdue", "a/b", "main")[0], 0)


if __name__ == "__main__":
    unittest.main()
