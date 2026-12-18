"""On-demand wake-up: short flow-tick runs while something resolves on its own."""

import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import flow_fleet
import flow_tick as tick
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


RUNS = [{"id": 5, "status": "in_progress", "conclusion": None, "head_sha": "h1"}]


class TickNeededTests(unittest.TestCase):
    def test_states_that_resolve_on_their_own(self):
        for reason in ("review-wait", "required-checks-pending", "validation-running", "promotion-frozen",
                       "draft-conflicting-or-mergeability-pending"):
            self.assertTrue(tick.tick_needed([{"pr": 1, "reason": reason, "merged": False}]), reason)

    def test_a_merge_in_the_run_needs_a_follow_up(self):
        self.assertTrue(tick.tick_needed([{"pr": 1, "reason": "within-budget", "merged": True}]))

    def test_resting_states_end_the_chain(self):
        for reason in ("within-budget", "soft-limit", "hard-limit", "merge-conflict", "required-checks-failed",
                       "required-checks-unreadable", "protected-path-changed", "error:GitError",
                       "merge-refused-405", "validation-incomplete"):
            self.assertFalse(tick.tick_needed([{"pr": 1, "reason": reason, "merged": False}]), reason)
        self.assertFalse(tick.tick_needed([]))


class FingerprintTests(unittest.TestCase):
    def test_stable_whatever_the_order(self):
        a = repo([pr(1), pr(2, head="h2", labels=("b", "a"))])
        b = repo([pr(2, head="h2", labels=("a", "b")), pr(1)])
        self.assertEqual(tick.fingerprint(a, RUNS), tick.fingerprint(b, list(reversed(RUNS))))

    def test_every_admission_input_changes_it(self):
        base = tick.fingerprint(repo([pr()]), RUNS)
        for node, runs in ((repo([pr(head="h9")]), RUNS), (repo([pr(labels=())]), RUNS),
                           (repo([pr(updated="2026-12-18T11:01:00Z")]), RUNS),
                           (repo([pr(contexts=[waiting("2026-12-18T11:00:00Z")])]), RUNS),
                           (repo([pr()], main="m2"), RUNS), (repo([pr()], develop="d2"), RUNS),
                           (repo([pr(), pr(2)]), RUNS), (repo([]), RUNS),
                           # A CI run finishing is what releases required-checks-pending.
                           (repo([pr()]), [dict(RUNS[0], status="completed", conclusion="success")]),
                           (repo([pr()]), [])):
            self.assertNotEqual(tick.fingerprint(node, runs), base, (node, runs))

    def test_absent_repository_is_a_value(self):
        self.assertNotEqual(tick.fingerprint(None, []), tick.fingerprint(repo(), []))

    def test_query_validates_names(self):
        query, aliases = tick.owner_query(["kodflow/a", "kodflow/b-c"])
        self.assertEqual(aliases, {"r0": "kodflow/a", "r1": "kodflow/b-c"})
        self.assertIn('r1: repository(owner: "kodflow", name: "b-c")', query)
        for bad in (['kodflow/a") { x } #'], ["kodflow/a", "other/b"]):
            with self.assertRaises(ValueError):
                tick.owner_query(bad)


class DueTests(unittest.TestCase):
    def test_review_wait_older_than_the_wait_is_due(self):
        self.assertTrue(tick.wait_due(repo([pr(contexts=[waiting("2026-12-18T11:39:00Z")])]), NOW, 20))
        self.assertFalse(tick.wait_due(repo([pr(contexts=[waiting("2026-12-18T11:41:00Z")])]), NOW, 20))

    def test_only_the_review_wait_verdict_is_timed(self):
        self.assertFalse(tick.wait_due(repo([pr(contexts=[dict(waiting("2026-12-18T10:00:00Z"), description="soft-limit")])]), NOW, 20))
        self.assertFalse(tick.wait_due(repo([pr(contexts=[dict(waiting("2026-12-18T10:00:00Z"), context="ci")])]), NOW, 20))
        self.assertFalse(tick.wait_due(None, NOW, 20))


class MemoryTests(unittest.TestCase):
    def test_round_trip(self):
        memory = {"kodflow/a": ("0123456789abcdef", True), "kodflow/b": ("fedcba9876543210", False)}
        self.assertEqual(tick.decode(tick.encode(memory)), memory)

    def test_garbage_is_no_memory(self):
        for value in ("", "x", "a/b:zz:1", "a/b:0123456789abcdef:2", None):
            self.assertEqual(tick.decode(value), {}, value)


class DecideTests(unittest.TestCase):
    MEMORY = {"o/r": ("f" * 16, True)}

    def test_unchanged_repository_is_skipped_on_a_tick_and_keeps_waiting(self):
        self.assertEqual(tick.decide("tick", self.MEMORY, "o/r", "f" * 16, due=False), ("skip", True))

    def test_change_or_expired_wait_is_evaluated(self):
        self.assertEqual(tick.decide("tick", self.MEMORY, "o/r", "e" * 16, due=False), ("evaluate", None))
        self.assertEqual(tick.decide("tick", self.MEMORY, "o/r", "f" * 16, due=True), ("evaluate", None))

    def test_other_sources_always_evaluate(self):
        for source in ("", "schedule", "heartbeat"):
            self.assertEqual(tick.decide(source, self.MEMORY, "o/r", "f" * 16, due=False), ("evaluate", None))

    def test_unknown_or_unreadable_state_is_evaluated(self):
        self.assertEqual(tick.decide("tick", {}, "o/r", "f" * 16, due=False), ("evaluate", None))
        self.assertEqual(tick.decide("tick", self.MEMORY, "o/r", None, due=False), ("evaluate", None))

    def test_chain_continues_while_waiting_and_stops_when_idle(self):
        self.assertEqual(tick.next_tick(waiting=True, evaluated=True, idle=7), (True, 0))
        self.assertEqual(tick.next_tick(waiting=True, evaluated=False, idle=3), (True, 4))
        self.assertEqual(tick.next_tick(waiting=True, evaluated=False, idle=tick.MAX_IDLE - 1), (False, tick.MAX_IDLE))
        self.assertEqual(tick.next_tick(waiting=False, evaluated=True, idle=0), (False, 0))


class RelaunchTests(unittest.TestCase):
    def api(self, runs, dispatched):
        class API:
            def pages(self, endpoint, field=None, parameters=None):
                if endpoint != "repos/o/p/actions/workflows/flow-tick.yml/runs":
                    raise AssertionError(endpoint)
                return [run for run in runs if run["status"] == parameters["status"]]
            def request(self, method, endpoint, payload=None, **kwargs):
                if (method, endpoint) != ("POST", "repos/o/p/actions/workflows/flow-tick.yml/dispatches"):
                    raise AssertionError(endpoint)
                dispatched.append(payload)
        return API()

    def test_dispatches_a_tick_with_the_memory(self):
        dispatched = []
        self.assertEqual(tick.relaunch(self.api([], dispatched), "o/p", "main", "mem", 2), "dispatched")
        self.assertEqual(dispatched, [{"ref": "main", "inputs": {"memory": "mem", "idle": "2"}}])

    def test_a_tick_already_waiting_is_left_alone(self):
        for status in ("queued", "in_progress", "waiting", "pending"):
            dispatched = []
            self.assertEqual(tick.relaunch(self.api([{"status": status}], dispatched), "o/p", "main", "m", 0), "alive")
            self.assertEqual(dispatched, [])

    def test_three_attempts_then_failure(self):
        attempts = []
        class Failing:
            def pages(self, endpoint, field=None, parameters=None):
                return []
            def request(self, method, endpoint, payload=None, **kwargs):
                attempts.append(1)
                raise APIError(endpoint, 502)
        with patch("flow_tick.time.sleep"):
            self.assertEqual(tick.relaunch(Failing(), "o/p", "main", "m", 0), "failed")
        self.assertEqual(len(attempts), 3)

    def test_manual_dispatches_are_counted_tick_ones_are_not(self):
        runs = [{"event": "workflow_dispatch", "triggering_actor": {"login": "github-actions[bot]"}},
                {"event": "workflow_dispatch", "triggering_actor": {"login": "kodflow"}},
                {"event": "schedule", "triggering_actor": {"login": "kodflow"}}]
        self.assertEqual(tick.manual_dispatches(runs), 1)


class WorkflowTests(unittest.TestCase):
    path = ROOT / ".github/workflows/flow-tick.yml"
    tick_yml = path.read_text() if path.exists() else ""
    control = (ROOT / ".github/workflows/flow-control.yml").read_text()

    def test_no_long_running_heartbeat(self):
        self.assertFalse((ROOT / ".github/workflows/flow-heartbeat.yml").exists())

    def test_tick_asks_for_actions_write_only(self):
        block = re.search(r"(?m)^permissions:\n((?:  .*\n)+)", self.tick_yml)
        self.assertEqual(block[1], "  actions: write\n")
        self.assertNotRegex(self.tick_yml, r"(?m)^\s+permissions:")
        self.assertNotIn("secrets.", self.tick_yml)

    def test_tick_is_short_and_replaces_itself(self):
        self.assertIn("group: flow-tick\n  cancel-in-progress: true", self.tick_yml)
        self.assertEqual(int(re.search(r"timeout-minutes: (\d+)", self.tick_yml)[1]), 6)
        self.assertIn("sleep 180", self.tick_yml)
        self.assertIn("-f source=tick", self.tick_yml)

    def test_pause_is_decided_before_any_token_is_minted(self):
        names = [n for n in re.findall(r"(?m)^    - (?:name: (.*)|uses: .*)$", self.control) if n]
        self.assertLess(names.index("mode"), names.index("token for kodflow"))
        self.assertIn("vars.FLOW_PAUSE", self.control)
        self.assertNotRegex(self.control, r"permission-contents: \$\{\{ \(github\.event_name")

    def test_apply_and_dry_runs_never_share_a_queue(self):
        self.assertIn("flow-control-apply", self.control)
        self.assertIn("flow-control-dry-", self.control)

    def test_rollback_ref_is_limited_to_flow_good_tags(self):
        self.assertIn("startsWith(vars.FLOW_CONTROLLER_REF, 'refs/tags/flow-good-')", self.control)

    def test_tick_is_only_relaunched_by_a_writing_run(self):
        self.assertIn("steps.mode.outputs.apply == 'true' && steps.fleet.outputs.tick == 'true'", self.control)

    def test_control_job_token_permissions(self):
        block = re.search(r"(?m)^permissions:\n((?:  .*\n)+)", self.control)
        self.assertEqual(sorted(block[1].split("\n")[:-1]), ["  actions: write", "  contents: read"])


class FleetTests(unittest.TestCase):
    def run_fleet(self, argv, results, state, remaining=4000):
        evaluated = []
        class Recorder:
            def __init__(self, api, repo, *, apply, token, deadline, cursor):
                evaluated.append((repo, apply))
                self.results = []
            def run(self):
                return results
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / "projects.json"
            registry.write_text(json.dumps({"projects": {"o/a": {}}}))
            output, summary = Path(directory) / "out", Path(directory) / "s.md"
            with patch("flow_fleet.Controller", Recorder), patch("flow_fleet.GitHub") as github, \
                    patch("flow_fleet.rate_remaining", return_value=remaining), \
                    patch("flow_fleet.read_state", return_value=state), \
                    patch.dict("os.environ", {"GH_TOKEN": "t", "GITHUB_OUTPUT": str(output),
                                              "GITHUB_STEP_SUMMARY": str(summary)}), \
                    patch("builtins.print"):
                github.return_value.request.return_value = {}
                flow_fleet.main(["--registry", str(registry), *argv])
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            return evaluated, outputs, summary.read_text()

    def test_waiting_result_asks_for_a_tick_with_its_memory(self):
        state = (repo([pr()]), RUNS)
        evaluated, outputs, _ = self.run_fleet(["--apply"], [{"pr": 1, "reason": "review-wait", "merged": False}], state)
        self.assertEqual(evaluated, [("o/a", True)])
        self.assertEqual(outputs["tick"], "true")
        self.assertEqual(outputs["idle"], "0")
        self.assertEqual(tick.decode(outputs["memory"]), {"o/a": (tick.fingerprint(*state), True)})

    def test_resting_fleet_ends_the_chain(self):
        _, outputs, _ = self.run_fleet(["--apply"], [{"pr": 1, "reason": "within-budget", "merged": False}],
                                       (repo([pr()]), RUNS))
        self.assertEqual(outputs["tick"], "false")

    def test_unchanged_repository_is_not_evaluated_on_a_tick(self):
        state = (repo([pr()]), RUNS)
        memory = tick.encode({"o/a": (tick.fingerprint(*state), True)})
        evaluated, outputs, summary = self.run_fleet(
            ["--apply", "--source", "tick", "--memory", memory, "--idle", "2"], [], state)
        self.assertEqual(evaluated, [])
        self.assertEqual((outputs["tick"], outputs["idle"]), ("true", "3"))
        self.assertIn("unchanged", summary)

    def test_apply_is_suspended_under_the_rate_floor(self):
        evaluated, _, summary = self.run_fleet(["--apply"], [], (repo(), []), remaining=1499)
        self.assertEqual(evaluated, [("o/a", False)])
        self.assertIn("apply-suspended", summary)

    def test_unreadable_state_still_evaluates(self):
        evaluated, outputs, _ = self.run_fleet(["--apply", "--source", "tick", "--memory", "o/a:" + "f" * 16 + ":1"],
                                                [], None)
        self.assertEqual(evaluated, [("o/a", True)])


if __name__ == "__main__":
    unittest.main()
