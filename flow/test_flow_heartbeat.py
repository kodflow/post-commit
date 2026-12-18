"""The central heartbeat, the flow-control watchdog and their workflows."""

import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import flow_fleet
import flow_heartbeat as hb
from flow_api import APIError


ROOT = Path(__file__).parent.parent
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def pr(number=1, head="h1", labels=("flow:merge",), updated="2026-12-18T11:00:00Z", contexts=()):
    return {"number": number, "headRefOid": head, "updatedAt": updated, "isDraft": False, "baseRefName": "develop",
            "labels": {"nodes": [{"name": name} for name in labels]},
            "commits": {"nodes": [{"commit": {"status": {"contexts": list(contexts)} if contexts else None}}]}}


def repo(prs=(), main="m1", develop="d1"):
    return {"main": {"target": {"oid": main}}, "develop": {"target": {"oid": develop}},
            "pullRequests": {"nodes": list(prs)}}


def waiting(created):
    return {"context": "flow-admission", "state": "PENDING", "description": "review-wait", "createdAt": created}


class FingerprintTests(unittest.TestCase):
    def test_stable_whatever_the_order(self):
        a = repo([pr(1), pr(2, head="h2", labels=("b", "a"))])
        b = repo([pr(2, head="h2", labels=("a", "b")), pr(1)])
        self.assertEqual(hb.fingerprint(a), hb.fingerprint(b))

    def test_every_admission_input_changes_it(self):
        base = hb.fingerprint(repo([pr()]))
        for changed in (repo([pr(head="h9")]), repo([pr(labels=())]), repo([pr(updated="2026-12-18T11:01:00Z")]),
                        repo([pr(contexts=[waiting("2026-12-18T11:00:00Z")])]), repo([pr()], main="m2"),
                        repo([pr()], develop="d2"), repo([pr(), pr(2)]), repo([])):
            self.assertNotEqual(hb.fingerprint(changed), base, changed)

    def test_absent_repository_or_branch_is_a_value_not_a_crash(self):
        self.assertNotEqual(hb.fingerprint(None), hb.fingerprint(repo()))
        self.assertIsInstance(hb.fingerprint(repo() | {"develop": None}), str)


class DueTests(unittest.TestCase):
    def test_review_wait_older_than_the_wait_is_due(self):
        self.assertTrue(hb.wait_due(repo([pr(contexts=[waiting("2026-12-18T11:39:00Z")])]), NOW, 20))
        self.assertFalse(hb.wait_due(repo([pr(contexts=[waiting("2026-12-18T11:41:00Z")])]), NOW, 20))

    def test_only_the_review_wait_verdict_is_timed(self):
        other = dict(waiting("2026-12-18T10:00:00Z"), description="soft-limit")
        self.assertFalse(hb.wait_due(repo([pr(contexts=[other])]), NOW, 20))
        foreign = dict(waiting("2026-12-18T10:00:00Z"), context="ci")
        self.assertFalse(hb.wait_due(repo([pr(contexts=[foreign])]), NOW, 20))
        self.assertFalse(hb.wait_due(repo([pr()]), NOW, 20))
        self.assertFalse(hb.wait_due(None, NOW, 20))


class QueryTests(unittest.TestCase):
    def test_one_query_per_owner_with_one_alias_per_repository(self):
        query, aliases = hb.owner_query(["kodflow/a", "kodflow/b-c"])
        self.assertEqual(aliases, {"r0": "kodflow/a", "r1": "kodflow/b-c"})
        self.assertIn('r1: repository(owner: "kodflow", name: "b-c")', query)
        self.assertIn("pullRequests(states: OPEN, first: 100)", query)

    def test_names_are_validated_before_entering_the_query(self):
        with self.assertRaises(ValueError):
            hb.owner_query(['kodflow/a") { x } #'])
        with self.assertRaises(ValueError):
            hb.owner_query(["kodflow/a", "other/b"])

    def test_groups_by_owner(self):
        self.assertEqual(hb.by_owner(["b/x", "a/y", "b/z"]), {"a": ["a/y"], "b": ["b/x", "b/z"]})


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def now(self):
        return NOW + timedelta(seconds=self.t)

    def sleep(self, seconds):
        self.t += seconds


class LoopTests(unittest.TestCase):
    def run_loop(self, states, deadline=900, interval=180, fallback=1200, dispatch_errors=()):
        clock, dispatched, rounds = Clock(), [], iter(states)
        errors = list(dispatch_errors)
        def fetch():
            return next(rounds)
        def dispatch():
            if errors and errors.pop(0):
                raise APIError("repos/o/r/actions/workflows/flow-control.yml/dispatches", 502)
            dispatched.append(clock.t)
        report = hb.loop(fetch, dispatch, clock=clock.monotonic, now=clock.now, sleep=clock.sleep,
                         deadline=deadline, interval=interval, fallback=fallback, wait_minutes=20)
        return dispatched, report

    def test_first_round_dispatches_then_only_changes_do(self):
        same = {"o/r": repo([pr()])}
        changed = {"o/r": repo([pr(head="h2")])}
        dispatched, report = self.run_loop([same, same, changed, changed, changed])
        self.assertEqual(dispatched, [0.0, 360.0])
        self.assertEqual(report["rounds"], 5)
        self.assertEqual([r["reason"] for r in report["dispatches"]], ["changed", "changed"])

    def test_fallback_dispatches_without_change(self):
        same = {"o/r": repo([pr()])}
        dispatched, report = self.run_loop([same] * 10, deadline=1500, interval=300, fallback=1200)
        self.assertEqual(dispatched, [0.0, 1200.0])
        self.assertEqual(report["dispatches"][1]["reason"], "fallback")

    def test_due_wait_dispatches_once(self):
        state = {"o/r": repo([pr(contexts=[waiting("2026-12-18T11:41:00Z")])])}
        dispatched, report = self.run_loop([state] * 5)
        # Due from 12:01 (round at 180 s): one dispatch, then nothing until it changes.
        self.assertEqual(dispatched, [0.0, 180.0])
        self.assertEqual(report["dispatches"][1]["reason"], "wait-due")

    def test_never_starts_a_round_past_the_deadline(self):
        same = {"o/r": repo([pr()])}
        _, report = self.run_loop([same] * 100, deadline=1000, interval=180)
        self.assertEqual(report["rounds"], 6)  # 0, 180, ..., 900

    def test_failed_dispatch_is_retried_next_round(self):
        same = {"o/r": repo([pr()])}
        dispatched, report = self.run_loop([same] * 3, deadline=400, dispatch_errors=[True])
        self.assertEqual(dispatched, [180.0])
        self.assertEqual(report["dispatch_errors"], 1)

    def test_failed_read_is_counted_and_the_loop_goes_on(self):
        clock, calls = Clock(), []
        def fetch():
            calls.append(clock.t)
            if len(calls) == 1:
                raise APIError("graphql", 502)
            return {"o/r": repo()}
        report = hb.loop(fetch, lambda: None, clock=clock.monotonic, now=clock.now, sleep=clock.sleep,
                         deadline=400, interval=180, fallback=1200, wait_minutes=20)
        self.assertEqual(report["read_errors"], 1)
        self.assertEqual(report["rounds"], 3)


class WatchdogTests(unittest.TestCase):
    def api(self, runs, dispatched):
        class API:
            def pages(self, endpoint, field=None, parameters=None):
                if endpoint != "repos/o/p/actions/workflows/flow-heartbeat.yml/runs":
                    raise AssertionError(endpoint)
                return [run for run in runs if run["status"] == parameters["status"]]
            def request(self, method, endpoint, payload=None, **kwargs):
                if (method, endpoint) != ("POST", "repos/o/p/actions/workflows/flow-heartbeat.yml/dispatches"):
                    raise AssertionError(endpoint)
                dispatched.append(payload)
        return API()

    def test_relaunches_a_missing_heartbeat(self):
        dispatched = []
        self.assertEqual(hb.watchdog(self.api([{"status": "completed"}], dispatched), "o/p", "main"), "relaunched")
        self.assertEqual(dispatched, [{"ref": "main"}])

    def test_leaves_a_live_heartbeat_alone(self):
        for status in ("queued", "in_progress", "waiting", "pending"):
            dispatched = []
            self.assertEqual(hb.watchdog(self.api([{"status": status}], dispatched), "o/p", "main"), "alive")
            self.assertEqual(dispatched, [])

    def test_a_heartbeat_does_not_count_itself(self):
        dispatched = []
        api = self.api([{"status": "in_progress", "id": 7}], dispatched)
        self.assertEqual(hb.watchdog(api, "o/p", "main", exclude=7), "relaunched")
        self.assertEqual(hb.watchdog(api, "o/p", "main", exclude=8), "alive")

    def test_retries_three_times_then_reports(self):
        attempts = []
        class Failing:
            def pages(self, endpoint, field=None, parameters=None):
                return []
            def request(self, method, endpoint, payload=None, **kwargs):
                attempts.append(1)
                raise APIError(endpoint, 502)
        with patch("flow_heartbeat.time.sleep"):
            self.assertEqual(hb.relaunch(Failing(), "o/p", "main"), False)
        self.assertEqual(len(attempts), 3)

    def test_manual_dispatches_are_counted_heartbeat_ones_are_not(self):
        runs = [{"event": "workflow_dispatch", "triggering_actor": {"login": "github-actions[bot]"}},
                {"event": "workflow_dispatch", "triggering_actor": {"login": "kodflow"}},
                {"event": "schedule", "triggering_actor": {"login": "kodflow"}}]
        self.assertEqual(hb.manual_dispatches(runs), 1)


class WorkflowTests(unittest.TestCase):
    heartbeat = (ROOT / ".github/workflows/flow-heartbeat.yml").read_text() \
        if (ROOT / ".github/workflows/flow-heartbeat.yml").exists() else ""
    control = (ROOT / ".github/workflows/flow-control.yml").read_text()

    def test_heartbeat_asks_for_actions_write_only(self):
        block = re.search(r"(?m)^permissions:\n((?:  .*\n)+)", self.heartbeat)
        self.assertEqual(block[1], "  actions: write\n")
        self.assertNotRegex(self.heartbeat, r"(?m)^\s+permissions:")

    def test_heartbeat_is_serialized_and_bounded(self):
        self.assertIn("group: flow-heartbeat\n  cancel-in-progress: false", self.heartbeat)
        timeout = int(re.search(r"timeout-minutes: (\d+)", self.heartbeat)[1])
        deadline = int(re.search(r"--deadline (\d+)", self.heartbeat)[1])
        self.assertLessEqual(timeout, 350)
        self.assertLess(deadline, timeout * 60)
        # Installation tokens expire after an hour: the loop must end before.
        self.assertLess(deadline, 3600)

    def test_heartbeat_dispatches_its_successor_first_and_relaunches_always(self):
        steps = re.findall(r"(?m)^    - name: (.*)$", self.heartbeat)
        self.assertEqual(steps[0], "dispatch the successor")
        self.assertIn("if: always()", self.heartbeat)

    def test_pause_is_decided_before_any_token_is_minted(self):
        steps = re.findall(r"(?m)^    - (?:name: (.*)|uses: .*)$", self.control)
        names = [s for s in steps if s]
        self.assertLess(names.index("mode"), names.index("token for kodflow"))
        self.assertIn("vars.FLOW_PAUSE", self.control)
        self.assertNotRegex(self.control, r"permission-contents: \$\{\{ \(github\.event_name")

    def test_apply_and_dry_runs_never_share_a_queue(self):
        self.assertIn("flow-control-apply", self.control)
        self.assertIn("flow-control-dry-", self.control)
        self.assertIn("cancel-in-progress: false", self.control)

    def test_rollback_ref_is_limited_to_flow_good_tags(self):
        self.assertIn("startsWith(vars.FLOW_CONTROLLER_REF, 'refs/tags/flow-good-')", self.control)

    def test_watchdog_has_actions_write(self):
        block = re.search(r"(?m)^permissions:\n((?:  .*\n)+)", self.control)
        self.assertEqual(sorted(block[1].split("\n")[:-1]), ["  actions: write", "  contents: read"])


class FleetRateTests(unittest.TestCase):
    def registry(self, directory):
        path = Path(directory) / "projects.json"
        path.write_text(json.dumps({"projects": {"o/a": {}}}))
        return str(path)

    def run_fleet(self, remaining):
        seen = []
        class Recorder:
            def __init__(self, api, repo, *, apply, token, deadline, cursor):
                seen.append(apply)
                self.results = []
            def run(self):
                return [{"pr": 1, "allowed": True, "reason": "within-budget", "merged": False}]
        with tempfile.TemporaryDirectory() as directory, \
                patch("flow_fleet.Controller", Recorder), patch("flow_fleet.GitHub") as github, \
                patch("flow_fleet.rate_remaining", return_value=remaining), \
                patch.dict("os.environ", {"GH_TOKEN": "t", "GITHUB_STEP_SUMMARY": str(Path(directory) / "s.md")}), \
                patch("builtins.print"):
            github.return_value.request.return_value = {}
            flow_fleet.main(["--registry", self.registry(directory), "--apply"])
            summary = (Path(directory) / "s.md").read_text()
        return seen, summary

    def test_apply_is_suspended_under_the_rate_floor(self):
        seen, summary = self.run_fleet(1499)
        self.assertEqual(seen, [False])
        self.assertIn("apply-suspended", summary)

    def test_apply_runs_above_the_floor_and_the_summary_names_each_repository(self):
        seen, summary = self.run_fleet(4000)
        self.assertEqual(seen, [True])
        self.assertIn("o/a", summary)
        self.assertIn("within-budget", summary)
        self.assertIn("4000", summary)


if __name__ == "__main__":
    unittest.main()
