"""The lane rule, through scripts/lanes.sh, on real repositories: a bare origin
and the checkout of a pull request's head, as actions/checkout leaves it."""

import http.server
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

import lanes

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "flow/README.md").read_text()
QUICK, FULL, POLICY = ".github/workflows/quick.yml", ".github/workflows/ci.yml", ".github/flow-policy.json"
STUB = ".github/workflows/post-commit.yml"
REPO = "owner/name"
CLEAN = {**{key: value for key, value in os.environ.items() if not key.startswith(("GITHUB_", "PC_", "LANES_"))},
         "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def example(name):
    return re.search(rf"<!-- example: {name} -->\n```yaml\n(.*?)```", README, re.S).group(1)


# The step of the two examples, as they pin it.
CHECKOUT = re.search(r"      - uses: actions/checkout@.*\n", example("quick")).group(0)


def policy(**changes):
    value = {"version": 2, "quick": QUICK, "full": FULL, "promotion_checks": ["ci-main"], **changes}
    return json.dumps({key: item for key, item in value.items() if item is not None})


def enrolled(**files):
    """The files of an enrolled repository, some replaced or, with None, removed."""
    found = {POLICY: policy(), QUICK: example("quick"), FULL: example("full"),
             STUB: (ROOT / "stub/post-commit-v2.yml").read_text(), "code.txt": "one\n"}
    found.update(files)
    return {path: text for path, text in found.items() if text is not None}


class Repository:
    """main and develop start on the same commit."""

    def __init__(self, folder, files):
        self.path = Path(folder) / "work"
        self.path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "kodflow")
        self.git("config", "user.email", "kodflow@users.noreply.github.com")
        self.git("config", "commit.gpgsign", "false")
        self.commit(files, "feat: start")
        self.git("branch", "develop")
        self.count = 0

    def git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.path), *arguments], env=CLEAN, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files, message="feat: change"):
        for path, text in files.items():
            target = self.path / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def branch(self, name, start, files=None):
        self.git("switch", "-q", "-c", name, start)
        return self.commit(files if files is not None else {"feature.txt": name})

    def merge(self, target, source):
        self.git("switch", "-q", target)
        self.git("merge", "-q", "--no-ff", "-m", f"Merge {source}", source)

    def promote(self):
        name = "promote/" + self.git("rev-parse", "develop")[:12]
        self.git("branch", name, "develop")
        self.merge("main", name)
        return name

    def checkout(self, head):
        """A clone with the head detached and every branch under origin/."""
        self.count += 1
        target = self.path.parent / f"checkout{self.count}"
        subprocess.run(["git", "clone", "-q", "--no-local", str(self.path), str(target)], env=CLEAN, check=True)
        subprocess.run(["git", "-C", str(target), "checkout", "-q", "--detach", self.git("rev-parse", head)],
                       env=CLEAN, check=True)
        return target


class Result:
    def __init__(self, code, output, report, summary):
        self.code, self.output, self.report, self.summary = code, output, report, summary
        self.rules = re.findall(r"^- \*\*([a-z-]+)\*\*: ", report, re.M)


class LaneCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def repository(self, files=None):
        return Repository(self.folder, enrolled() if files is None else files)

    def event(self, repo, head, base, **changes):
        return {"LANES_EVENT": "pull_request", "LANES_ACTION": "opened", "LANES_NUMBER": "7", "LANES_DRAFT": "false",
                "LANES_REPOSITORY": REPO, "LANES_BASE": base, "LANES_HEAD": head, "LANES_TITLE": "feat: change", "LANES_HEAD_REPOSITORY": REPO,
                "LANES_HEAD_SHA": repo.git("rev-parse", head), "LANES_BASE_SHA": repo.git("rev-parse", base),
                "PC_LANES_PYTHON": sys.executable, **changes}

    def lanes(self, repo, head, base="develop", **changes):
        report, summary = self.folder / "report.md", self.folder / "summary.md"
        report.write_text("## post-commit\n")
        summary.write_text("")
        done = subprocess.run(["bash", str(ROOT / "scripts/lanes.sh"), str(report)], cwd=repo.checkout(head),
                              env={**CLEAN, **self.event(repo, head, base, **changes), "GITHUB_STEP_SUMMARY": str(summary)},
                              capture_output=True, text=True)
        return Result(done.returncode, done.stdout + done.stderr, report.read_text(), summary.read_text())

    def assertGreen(self, result):
        self.assertEqual((result.code, result.output, result.report, result.summary), (0, "", "## post-commit\n", ""))

    def assertRefused(self, result, *rules, says=""):
        self.assertEqual((result.code, result.rules), (1, list(rules)), result.output + result.report)
        self.assertIn(says, result.report)
        self.assertIn(says, result.summary)
        self.assertTrue(result.report.endswith("## post-commit\n"), "the gate's report must stay whole")
        self.assertIn("::error::lanes, " + rules[0], result.output)

    def change(self, says, *rules, **files):
        """A pull request to develop that changes files of an enrolled repository."""
        repo = self.repository()
        repo.branch("feat/x", "develop", files)
        result = self.lanes(repo, "feat/x")
        self.assertRefused(result, *rules, says=says) if rules else self.assertGreen(result)


class Runs:
    """The runs list of GitHub's API, on a local port."""

    def __init__(self, runs, status=200):
        asked = self.asked = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps({"workflow_runs": runs}).encode())

            def log_message(self, *arguments):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.env = {"LANES_TOKEN": "t", "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}"}

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *error):
        self.server.shutdown()
        self.server.server_close()


class BranchTests(LaneCase):
    def test_the_two_examples_of_the_readme_are_accepted_on_both_branches(self):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        self.assertGreen(self.lanes(repo, "feat/x"))
        repo.merge("develop", "feat/x")
        name = "promote/" + repo.git("rev-parse", "develop")[:12]
        repo.git("branch", name, "develop")
        self.assertGreen(self.lanes(repo, name, "main"))

    def test_a_pull_request_to_the_trunk_must_be_a_promotion(self):
        repo = self.repository()
        repo.branch("feat/x", "main")
        result = self.lanes(repo, "feat/x", "main")
        self.assertRefused(result, "trunk-source", says="gh pr ready --undo 7 && gh pr ready 7")
        self.assertEqual(result.report.splitlines()[0], lanes.MOVE_MARKER)
        # Nothing moves a draft, or a pull request GitHub refuses to move.
        self.assertNotIn("done for you", result.report)

    def test_without_develop_the_only_finding_is_how_to_create_it(self):
        for trunk in ("main", "master"):
            with self.subTest(trunk=trunk):
                self.setUp()
                full = example("full").replace("[main]", f"[{trunk}]")
                repo = self.repository(enrolled(**{FULL: full}) if trunk == "main" else
                                       enrolled(**{FULL: full, POLICY: policy(trunk=trunk)}))
                if trunk != "main":
                    repo.git("branch", "-m", "main", trunk)
                repo.git("branch", "-D", "develop")
                repo.branch("feat/x", trunk)
                result = self.lanes(repo, "feat/x", trunk)
                command = f"git fetch origin {trunk} && git push origin FETCH_HEAD:refs/heads/develop"
                self.assertRefused(result, "trunk-commit", says=f"`{command}`")
                self.assertNotIn(lanes.MOVE_MARKER, result.report)
                self.assertNotIn("--base develop", result.report)
                # The command does what it says, also where a fetch writes no origin/<trunk>.
                single = self.folder / "single"
                subprocess.run(["git", "clone", "-q", "--no-local", "--single-branch", "--branch", "feat/x",
                                str(repo.path), str(single)], env=CLEAN, check=True)
                for clone in (repo.checkout("feat/x"), single):
                    subprocess.run(["sh", "-c", command], cwd=clone, env=CLEAN, check=True, capture_output=True)
                    self.assertEqual(repo.git("rev-parse", "develop"), repo.git("rev-parse", trunk))
                    repo.git("branch", "-D", "develop")

    def test_a_promotion_from_a_fork_is_not_one_and_cannot_be_moved(self):
        repo = self.repository()
        repo.branch("promote/0123456789ab", "main")
        result = self.lanes(repo, "promote/0123456789ab", "main", LANES_HEAD_REPOSITORY="someone/name")
        self.assertRefused(result, "trunk-source")
        self.assertNotIn(lanes.MOVE_MARKER, result.report)

    def test_develop_itself_is_not_moved_to_develop(self):
        repo = self.repository()
        repo.git("switch", "-q", "develop")
        repo.commit({"a": "b"})
        result = self.lanes(repo, "develop", "main")
        self.assertRefused(result, "trunk-source", says="order a promotion")
        self.assertNotIn(lanes.MOVE_MARKER, result.report)

    def test_promotions_leave_nothing_to_merge_back(self):
        repo = self.repository()
        for number in range(2):
            repo.branch(f"feat/{number}", "develop", {f"f{number}": "x"})
            repo.merge("develop", f"feat/{number}")
            repo.promote()
        repo.branch("feat/x", "develop")
        self.assertGreen(self.lanes(repo, "feat/x"))

    def test_a_commit_made_on_the_trunk_blocks_until_it_is_merged_back(self):
        repo = self.repository()
        repo.git("switch", "-q", "main")
        stray = repo.commit({"hotfix": "x"})
        repo.branch("feat/x", "develop")
        self.assertRefused(self.lanes(repo, "feat/x"), "trunk-commit", says=stray[:12])
        # A promotion on top of it hides nothing.
        repo.promote()
        self.assertRefused(self.lanes(repo, "feat/x"), "trunk-commit", says="1 commit(s)")
        repo.git("switch", "-q", "-c", "chore/back", "develop")
        repo.git("merge", "-q", "--no-ff", "-m", "Merge main", "main")
        self.assertGreen(self.lanes(repo, "chore/back"))
        repo.merge("develop", "chore/back")
        self.assertGreen(self.lanes(repo, "feat/x"))

    def test_a_feature_merged_into_the_trunk_is_a_stray(self):
        repo = self.repository()
        repo.branch("feat/y", "main", {"y": "y"})
        repo.merge("main", "feat/y")
        repo.branch("feat/x", "develop")
        self.assertRefused(self.lanes(repo, "feat/x"), "trunk-commit", says="2 commit(s)")

    def test_a_new_commit_on_a_ready_pull_request(self):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        pushed = self.lanes(repo, "feat/x", LANES_ACTION="synchronize")
        self.assertRefused(pushed, "new-commit", says="`gh pr ready --undo 7 && gh pr ready 7`")
        self.assertGreen(self.lanes(repo, "feat/x", LANES_ACTION="synchronize", LANES_DRAFT="true"))
        self.assertGreen(self.lanes(repo, "feat/x", LANES_ACTION="ready_for_review"))

    def test_without_a_ci_a_new_commit_has_nothing_to_start(self):
        repo = self.repository(enrolled(**{POLICY: '{"version": 2}', QUICK: None, FULL: None}))
        repo.branch("feat/x", "develop")
        self.assertGreen(self.lanes(repo, "feat/x", LANES_ACTION="synchronize"))

    def test_a_trunk_with_another_name(self):
        repo = self.repository(enrolled(**{POLICY: policy(trunk="stable"),
                                           FULL: example("full").replace("[main]", "[stable]")}))
        repo.git("branch", "stable", "main")
        repo.branch("feat/x", "stable")
        self.assertRefused(self.lanes(repo, "feat/x", "stable"), "trunk-source", says="`stable`")
        self.assertGreen(self.lanes(repo, "feat/x"))


class SkipCiTests(LaneCase):
    """GitHub starts no workflow for a commit whose message holds one of these."""

    STRINGS = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]", "[Skip CI]")

    def test_the_title_goes_into_the_merge_commit(self):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        for text in (*self.STRINGS, "skip-checks: true"):
            title = text if text.startswith("skip") else f"docs: note {text}"
            with self.subTest(title=title):
                result = self.lanes(repo, "feat/x", LANES_TITLE=title)
                self.assertRefused(result, "skip-ci", says="title")
                self.assertIn("full CI", result.report)
                self.assertIn("gh pr ready --undo 7 && gh pr ready 7", result.report)

    def test_a_commit_message_anywhere_in_the_pull_request(self):
        for message in ("docs: a [skip ci]", "docs: a\n\nbody [no ci]", "docs: a\n\n\nskip-checks: true",
                        "docs: a\n\n\nskip-checks:true"):
            with self.subTest(message=message):
                self.setUp()
                repo = self.repository()
                repo.branch("feat/x", "develop")
                sha = repo.commit({"a": "b"}, message)
                repo.commit({"c": "d"})
                self.assertRefused(self.lanes(repo, "feat/x"), "skip-ci", says=f"`{sha[:12]}`")

    def test_the_words_alone_and_other_branches_pass(self):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        repo.commit({"a": "b"}, "docs: how to skip ci\n\nA skip-checks: true line in a sentence is no trailer.")
        self.assertGreen(self.lanes(repo, "feat/x", LANES_TITLE="docs: when not to skip ci"))
        # Only what goes to develop can end as the head of a promotion.
        repo.branch("feat/y", "feat/x")
        self.assertGreen(self.lanes(repo, "feat/y", "feat/x", LANES_TITLE="docs: [skip ci]"))


class WorkflowTests(LaneCase):
    def test_another_workflow_on_pull_requests(self):
        extra = ".github/workflows/lint.yaml"
        body = "jobs: {a: {runs-on: x, steps: []}}\n"
        for on in ("on: pull_request\n", "on: [push, pull_request]\n", "on:\n  pull_request_target:\n"):
            with self.subTest(on), tempfile.TemporaryDirectory() as folder:
                repo = Repository(folder, enrolled())
                repo.branch("feat/x", "develop", {extra: on + body})
                self.assertRefused(self.lanes(repo, "feat/x"), "extra-workflow", says=extra)
        self.change("", **{extra: "on: {push: {branches: [main]}}\n" + body})

    def test_an_extra_workflow_with_its_reason(self):
        extra = ".github/workflows/preview.yml"
        allowed = policy(exceptions=[{"rule": "extra-workflow", "workflow": extra, "reason": "publishes the preview"}])
        self.change("", **{POLICY: allowed, extra: "on: pull_request\njobs: {a: {runs-on: x}}\n"})

    def test_events_of_quick(self):
        for old, new, says in (
                ("ready_for_review]", "ready_for_review, synchronize]", "`types` must be"),
                (", ready_for_review]", "]", "`types` must be"),
                ("    types: [opened, reopened, ready_for_review]\n", "", "`types` must be"),
                ("[develop]", "[develop, main]", "`branches` must be `[develop]`"),
                ("    branches: [develop]\n", "", "`branches` must be `[develop]`"),
                ("permissions:", "    paths: [src/**]\npermissions:", "pending for ever"),
                ("permissions:", "  pull_request_target:\npermissions:", "pull_request_target"),
                ("permissions:", "  push:\npermissions:", "name the branches"),
                ("permissions:", "  push: {branches: ['**']}\npermissions:", "name the branches"),
                ("  pull_request:\n    branches: [develop]\n    types: [opened, reopened, ready_for_review]\n",
                 "  workflow_dispatch:\n", "does not start on `pull_request`")):
            with self.subTest(new):
                text = example("quick").replace(old, new)
                self.assertNotEqual(text, example("quick"))
                self.assertEqual([rule for rule, _ in self.judged(**{QUICK: text})], ["events"])
                self.assertIn(says, self.judged(**{QUICK: text})[0][1])
        for extra in ("  push: {branches: [develop]}\n", "  push: {tags: ['v*']}\n", "  schedule: [{cron: '0 0 * * 0'}]\n"):
            self.assertEqual(self.judged(**{QUICK: example("quick").replace("permissions:", extra + "permissions:")}), [])

    def test_events_of_full(self):
        text = example("full").replace("[opened, reopened]", "[opened, reopened, synchronize]")
        self.change("`types` must be `[opened, reopened]`", "events", **{FULL: text})
        allowed = policy(exceptions=[{"rule": "events", "workflow": FULL, "reason": "why"}])
        self.assertEqual(self.judged(**{FULL: text, POLICY: allowed}), [])

    def test_an_exception_adds_events_and_takes_none_away(self):
        allowed = policy(exceptions=[{"rule": "events", "workflow": QUICK, "reason": "why"}])
        quick = example("quick")
        types, branches = "types: [opened, reopened, ready_for_review]", "branches: [develop]"
        for old, new, expected in (
                (types, "types: [opened, reopened, ready_for_review, synchronize]", []),
                (branches, "branches: [develop, 'release/**']", []), (f"    {branches}\n", "", []),
                ("permissions:", "  push:\npermissions:", []), ("permissions:", "  pull_request_target:\npermissions:", []),
                (types, "types: [reopened, ready_for_review]", ["events"]), (types, "types: [opened, reopened]", ["events"]),
                (f"    {types}\n", "", ["events"]), (branches, "branches: [main]", ["events"]),
                (branches, "branches: [develop, '!develop']", ["events"]), (branches, "branches: [develop, '!dev*']", ["events"]),
                ("permissions:", "    paths: [src/**]\npermissions:", ["events"])):
            self.assertEqual(self.rules(**{QUICK: quick.replace(old, new, 1), POLICY: allowed}), expected, new)

    def test_no_exception_starts_full_on_pull_request_target(self):
        # The guard of its first job lets every event but pull_request through.
        allowed = policy(exceptions=[{"rule": "events", "workflow": FULL, "reason": "why"}])
        text = example("full").replace("permissions:", "  pull_request_target:\npermissions:")
        self.assertEqual(self.rules(**{FULL: text, POLICY: allowed}), ["events"])

    def test_a_push_judged_after_quick_started_on_it_is_no_new_commit(self):
        """GitHub may queue ready_for_review before the synchronize of the push:
        the push is then judged last, with quick already started on its commit."""
        repo = self.repository()
        repo.branch("feat/x", "develop")
        head = repo.git("rev-parse", "feat/x")
        with Runs([{"path": QUICK, "head_sha": head}]) as api:
            self.assertGreen(self.lanes(repo, "feat/x", LANES_ACTION="synchronize", **api.env))
            asked, = api.asked
            self.assertEqual(asked, f"/repos/{REPO}/actions/runs?head_sha={head}&event=pull_request&per_page=100")

    def test_it_stays_refused_without_a_quick_run_to_show(self):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        unseen = "wait until this check has started, then toggle again"
        for runs, status, read in (([], 200, True), ([{"path": FULL}], 200, True),
                                   ([{"path": QUICK}], 403, False), (None, 200, False)):
            with self.subTest(runs=runs, status=status), Runs(runs, status) as api:
                result = self.lanes(repo, "feat/x", LANES_ACTION="synchronize", **api.env)
                self.assertRefused(result, "new-commit")
                (self.assertNotIn if read else self.assertIn)(unseen, result.report)
        result = self.lanes(repo, "feat/x", LANES_ACTION="synchronize", LANES_TOKEN="t",
                            GITHUB_API_URL="http://127.0.0.1:1")
        self.assertRefused(result, "new-commit", says=unseen)

    def test_the_action_gives_the_rule_the_job_s_own_token(self):
        self.assertIn("LANES_TOKEN: ${{ github.token }}\n", (ROOT / "action.yml").read_text())

    def test_a_push_event_that_starts_quick_by_exception_is_no_new_commit(self):
        allowed = policy(exceptions=[{"rule": "events", "workflow": QUICK, "reason": "why"}])
        for push, fork, green in (("  push:\n", False, True), ("  push:\n", True, False),
                                  ("  push: {branches: ['release/**']}\n", False, False)):
            with self.subTest(push, fork=fork), tempfile.TemporaryDirectory() as folder:
                repo = Repository(folder, enrolled(**{
                    POLICY: allowed, QUICK: example("quick").replace("permissions:", push + "permissions:")}))
                repo.branch("feat/x", "develop")
                result = self.lanes(repo, "feat/x", LANES_ACTION="synchronize",
                                    LANES_HEAD_REPOSITORY="someone/name" if fork else REPO)
                self.assertGreen(result) if green else self.assertRefused(result, "new-commit")

    def test_a_push_that_starts_quick_by_exception_is_no_new_commit(self):
        allowed = policy(exceptions=[{"rule": "events", "workflow": QUICK, "reason": "why"}])
        repo = self.repository(enrolled(**{
            POLICY: allowed, QUICK: example("quick").replace("ready_for_review]", "ready_for_review, synchronize]")}))
        repo.branch("feat/x", "develop")
        self.assertGreen(self.lanes(repo, "feat/x", LANES_ACTION="synchronize"))

    def judged(self, **files):
        """The workflow rules alone, without a repository."""
        found = lanes.Findings()
        files = {path: text.encode() for path, text in enrolled(**files).items() if path.startswith(".github/")}
        lanes.check_workflows(lanes.parse_policy_v2(files[POLICY]), files, found)
        return found.items

    def rules(self, **files):
        return [rule for rule, _ in self.judged(**files)]

    def test_summaries(self):
        quick, full = example("quick"), example("full")
        self.change("no job is named `ci-develop`", "summary", **{QUICK: quick.replace("ci-develop:", "verdict:")})
        self.assertEqual(self.rules(**{FULL: full.replace("ci-main:", "verdict:")}), ["summary", "full-guard"])
        # The displayed name counts, not the id.
        self.assertEqual(self.rules(**{QUICK: quick.replace("ci-develop:", "verdict:\n    name: ci-develop")}), [])
        self.assertEqual(self.rules(**{QUICK: quick.replace("  test:\n", "  test:\n    name: ci-develop\n")}), ["summary"])
        for condition in ("success()", "!cancelled()", "always() && github.actor != 'x'", "failure()"):
            self.assertEqual(self.rules(**{QUICK: quick.replace("if: always()", f'if: "{condition}"')}), ["summary"])
        self.assertEqual(self.rules(**{QUICK: quick.replace("    if: always()\n", "")}), ["summary"])
        self.assertEqual(self.rules(**{QUICK: quick.replace("if: always()", "if: ${{ always() }}")}), [])
        self.assertEqual(self.rules(**{QUICK: quick.replace("    if: always()\n", "    if: always()\n    strategy: {matrix: {a: [1]}}\n")}),
                         ["summary"])

    def test_a_job_left_out_of_the_needs(self):
        job = "  lint:\n    runs-on: x\n    timeout-minutes: 5\n    steps: []\n  ci-develop:"
        text = example("quick").replace("  ci-develop:", job)
        self.change("`ci-develop` must list `lint`", "summary-needs", **{QUICK: text})
        allowed = policy(exceptions=[{"rule": "summary-needs", "workflow": QUICK, "job": "lint", "reason": "why"}])
        self.assertEqual(self.rules(**{QUICK: text, POLICY: allowed}), [])
        full = example("full").replace("needs: [promotion, test]", "needs: [test]")
        self.assertEqual(self.rules(**{FULL: full}), ["summary-needs"])

    def test_two_summaries_share_the_jobs_of_full(self):
        second = "  ci-other:\n    if: always()\n    needs: [promotion]\n    runs-on: x\n    steps: []\n"
        full = example("full").replace("needs: [promotion, test]", "needs: [test]") + second
        both = policy(promotion_checks=["ci-main", "ci-other"])
        # ci-main no longer needs promotion itself, but test does.
        self.assertEqual(self.rules(**{FULL: full, POLICY: both}), [])

    def test_time_limits_of_quick(self):
        quick = example("quick")
        self.change("has no `timeout-minutes`", "timeout", **{QUICK: quick.replace("    timeout-minutes: 15\n", "")})
        for value, expected in (("30", []), ("31", ["timeout"]), ("0", ["timeout"]), ("${{ vars.LIMIT }}", ["timeout"])):
            self.assertEqual(self.rules(**{QUICK: quick.replace("minutes: 15", f"minutes: {value}")}), expected, value)
        self.assertIn("must be above 0", self.judged(**{QUICK: quick.replace("minutes: 15", "minutes: 0")})[0][1])
        allowed = policy(exceptions=[{"rule": "timeout", "job": "test", "minutes": 35, "reason": "26 at most"}])
        for value, expected in (("35", []), ("36", ["timeout"])):
            text = quick.replace("minutes: 15", f"minutes: {value}")
            self.assertEqual(self.rules(**{QUICK: text, POLICY: allowed}), expected, value)
        # full has no limit.
        self.assertEqual(self.rules(**{FULL: example("full").replace("minutes: 60", "minutes: 350")}), [])

    def test_time_limits_of_a_called_workflow(self):
        inner = ".github/workflows/called.yml"
        steps = f"    runs-on: ubuntu-latest\n    timeout-minutes: 15\n    steps:\n{CHECKOUT}      - run: make test\n"
        def quick(target):
            text = example("quick").replace(steps, f"    uses: {target}\n")
            self.assertIn("uses: " + target, text)
            return text
        def body(limit):
            return f"on: workflow_call\njobs: {{unit: {{runs-on: x, {limit}}}}}\n"
        call = quick("./" + inner)
        self.assertEqual(self.rules(**{QUICK: call, inner: body("timeout-minutes: 20")}), [])
        self.assertIn("`test / unit`", self.judged(**{QUICK: call, inner: body("env: {}")})[0][1])
        self.assertEqual(self.rules(**{QUICK: call, inner: body("timeout-minutes: 45")}), ["timeout"])
        allowed = policy(exceptions=[{"rule": "timeout", "job": "test", "minutes": 45, "reason": "why"}])
        self.assertEqual(self.rules(**{QUICK: call, inner: body("timeout-minutes: 45"), POLICY: allowed}), [])
        self.assertEqual(self.rules(**{QUICK: call}), ["timeout"])
        self.assertEqual(self.rules(**{QUICK: call, inner: f"on: workflow_call\njobs: {{a: {{uses: ./{inner}}}}}\n"}), ["timeout"])
        far = quick("owner/other/.github/workflows/x.yml@" + "a" * 40)
        self.assertEqual(self.rules(**{QUICK: far}), ["timeout"])
        self.assertEqual(self.rules(**{QUICK: far, POLICY: allowed}), [])

    def test_continue_on_error_hides_a_red(self):
        quick, full = example("quick"), example("full")
        self.change("job `test`", "continue-on-error",
                    **{QUICK: quick.replace("  test:\n", "  test:\n    continue-on-error: true\n")})
        for name, lane in ((QUICK, quick), (FULL, full)):
            for value, expected in (("false", []), ("true", ["continue-on-error"]), ("'${{ true }}'", ["continue-on-error"]),
                                    ("", ["continue-on-error"])):
                job = lane.replace("  test:\n", f"  test:\n    continue-on-error: {value}\n")
                step = lane.replace(CHECKOUT, f"{CHECKOUT}        continue-on-error: {value}\n")
                for text in (job, step):
                    self.assertNotEqual(text, lane)
                    self.assertEqual(self.rules(**{name: text}), expected, (name, value))
            self.assertIn("step 1 of job `test`", self.judged(**{name: step})[0][1])
        # A summary is a job like the others.
        text = quick.replace("    if: always()\n", "    if: always()\n    continue-on-error: true\n")
        self.assertEqual(self.rules(**{QUICK: text}), ["continue-on-error"])

    def test_continue_on_error_in_a_called_workflow(self):
        inner, deeper = ".github/workflows/called.yml", ".github/workflows/deeper.yml"
        steps = f"    runs-on: ubuntu-latest\n    timeout-minutes: 15\n    steps:\n{CHECKOUT}      - run: make test\n"
        def body(job):
            return f"on: workflow_call\njobs: {{unit: {{runs-on: x, timeout-minutes: 5, {job}}}}}\n"
        call = example("quick").replace(steps, f"    uses: ./{inner}\n")
        for job in ("continue-on-error: true", "steps: [{run: x, continue-on-error: true}]"):
            found = self.judged(**{QUICK: call, inner: body(job)})
            self.assertEqual([rule for rule, _ in found], ["continue-on-error"], job)
            self.assertIn("`test / unit`", found[0][1])
        nested = {QUICK: call, inner: f"on: workflow_call\njobs: {{a: {{uses: ./{deeper}}}, b: {{uses: ./{deeper}}}}}\n",
                  deeper: body("continue-on-error: true")}
        self.assertEqual(self.rules(**nested), ["continue-on-error"])
        # full follows its calls too.
        text = example("full").replace(f"    timeout-minutes: 60\n    steps:\n{CHECKOUT}      - run: make test-all\n",
                                       f"    uses: ./{inner}\n")
        self.assertIn(inner, text)
        self.assertEqual(self.rules(**{FULL: text, inner: body("continue-on-error: true")}), ["continue-on-error"])
        # A workflow that neither calls is not read for this.
        self.assertEqual(self.rules(**{inner: body("continue-on-error: true")}), [])
        # The exception names the calling job and holds for what it calls.
        allowed = policy(exceptions=[{"rule": "continue-on-error", "job": "test", "reason": "why"}])
        self.assertEqual(self.rules(**{**nested, POLICY: allowed}), [])

    def test_continue_on_error_with_its_reason(self):
        text = example("quick").replace("      - run: make test\n", "      - run: make test\n        continue-on-error: true\n")
        allowed = policy(exceptions=[{"rule": "continue-on-error", "job": "test", "reason": "why"}])
        self.assertEqual(self.rules(**{QUICK: text, POLICY: allowed}), [])
        other = policy(exceptions=[{"rule": "continue-on-error", "job": "lint", "reason": "why"}])
        self.assertEqual(self.rules(**{QUICK: text, POLICY: other}), ["continue-on-error"])

    def test_the_first_job_of_full(self):
        full = example("full")
        condition = re.search(r"if: >-\n(.*?)        run:", full, re.S).group(1)
        self.change("its first job must fail", "full-guard", **{FULL: full.replace("exit 1", "exit 0")})
        ref, own = "startsWith(github.head_ref, 'promote/')", "github.event.pull_request.head.repo.full_name == github.repository"
        good = (f"!({ref} && {own})", f"github.event_name == 'pull_request' && !({ref} && {own})",
                f"${{{{ !( {ref}&&{own} ) }}}}")
        bad = (f"!{ref}", f"!({own})", f"!({ref} || {own})", "always()", f"!{ref} || {own.replace('==', '!=')}",
               f"!({ref} && {own}) && github.head_ref != 'release/x'", f"github.actor != 'x' && !({ref} && {own})",
               # A space in a quoted text counts, and so does a text around the braces.
               f"github.event_name == 'pull_ request' && !({ref} && {own})", f"!({ref} && {own}) }}}}", "${{ 1 }} ")
        for text, expected in [(item, []) for item in good] + [(item, ["full-guard"]) for item in bad]:
            self.assertEqual(self.rules(**{FULL: full.replace(condition, f"          {text}\n")}), expected, text)
        for old, new in (("  promotion:\n", "  promotion:\n    continue-on-error: true\n"),
                         ("  promotion:\n", "  promotion:\n    if: github.head_ref != 'x'\n"),
                         ("      - name: only a promotion\n", "      - name: only a promotion\n        continue-on-error: true\n"),
                         ("        if: >-\n" + condition, "")):
            expected = (["continue-on-error"] if "continue-on-error" in new else []) + ["full-guard"]
            self.assertEqual(self.rules(**{FULL: full.replace(old, new)}), expected, new)

    def test_a_guard_whose_step_may_not_fail(self):
        full = example("full")
        echo = re.search(r"          echo .*\n", full).group(0)
        for line in ("echo ok; exec true", 'echo "$(kill $$)"', "echo ok && exec true", 'echo "a', "echo `x`", "printf x",
                     'echo "x" | exec true', "exec true"):
            self.assertEqual(self.rules(**{FULL: full.replace(echo, f"          {line}\n")}), ["full-guard"], line)
        for line in ("echo 'it goes to develop; exit 0'", 'echo "no" >&2', "# why"):
            self.assertEqual(self.rules(**{FULL: full.replace(echo, f"          {line}\n")}), [], line)
        for last in ("exit 256", "exit 2", "exit 0", "exit", "false"):
            self.assertEqual(self.rules(**{FULL: full.replace("exit 1", last)}), ["full-guard"], last)
        for line in ("echo '${{ github.head_ref }}'", "# ${{ github.event.pull_request.body }}"):
            self.assertEqual(self.rules(**{FULL: full.replace(echo, f"          {line}\n")}), ["full-guard"], line)
        # One line for a shell, two for splitlines().
        self.assertFalse(lanes.always_fails({"run": "echo 'a'\x0cexit 1"}))
        self.assertEqual(self.rules(**{FULL: full.replace("  promotion:\n", "  promotion:\n    if: always()\n")}), [])
        step = "      - name: only a promotion\n"
        for old, new in ((step, step + "        shell: 'true {0}'\n"), (step, step + "        env: {BASH_ENV: ./x}\n"),
                         (step, "      - run: echo BASH_ENV=x >> $GITHUB_ENV\n" + step),
                         ("  promotion:\n", "  promotion:\n    env: {SHELLOPTS: noexec}\n"),
                         ("jobs:\n", "env: {BASH_ENV: ./x}\njobs:\n"),
                         ("jobs:\n", "defaults: {run: {shell: 'true {0}'}}\njobs:\n"),
                         ("jobs:\n", "defaults: bash\njobs:\n"), ("jobs:\n", "defaults: {run: bash}\njobs:\n")):
            self.assertEqual(self.rules(**{FULL: full.replace(old, new, 1)}), ["full-guard"], new)
        self.assertEqual(self.rules(**{FULL: full.replace("jobs:\n", "env: {GOFLAGS: x}\njobs:\n")}), [])

    def test_a_job_that_starts_after_the_first_failed(self):
        def rules(condition, needs="[promotion]"):
            return self.rules(**{FULL: example("full").replace("    needs: [promotion]\n",
                                                               f'    needs: {needs}\n    if: "{condition}"\n')})
        for condition in ("always()", "${{ always() }}", "failure()", "cancelled()", "!cancelled()", "Always ()",
                          "always() && needs.promotion.result != 'success'", "success() || github.actor == 'x'",
                          "always() || needs.promotion.result == 'success'", "!success()",
                          "always() && (needs.promotion.result == 'success' || true)",
                          # GitHub reads these as a text, which is always true.
                          "${{ always() }} && needs.promotion.result == 'success' && ${{ true }}",
                          "${{ always() }} && needs.promotion.result == 'success'"):
            self.assertEqual(rules(condition), ["full-guard"], condition)
        for condition in ("github.actor == 'x'", "success()", "success() && (github.actor == 'x' || true)",
                          "!cancelled() && needs.promotion.result == 'success'", "github.actor != 'always()'"):
            self.assertEqual(rules(condition), [], condition)

    def test_every_job_of_full_needs_the_first(self):
        full = example("full")
        self.change("`test` must need `promotion`", "full-guard", **{FULL: full.replace("    needs: [promotion]\n", "")})
        deep = full.replace("  ci-main:", "  pack:\n    needs: test\n    runs-on: x\n  ci-main:").replace("[promotion, test]", "[promotion, test, pack]")
        self.assertEqual(self.rules(**{FULL: deep}), [])

    def test_a_workflow_nobody_can_read(self):
        self.change("not valid YAML", "workflow", **{QUICK: "on: [\n"})
        self.assertEqual(self.rules(**{FULL: "on: {pull_request: {branches: [main], types: [opened, reopened]}}\n"}), ["workflow"])

    def test_a_key_written_twice(self):
        # GitHub refuses the file; a parser that keeps the last one would judge half of it.
        text = example("quick").replace("    if: always()\n", "    if: failure()\n    if: always()\n")
        self.assertIn("written twice", self.judged(**{QUICK: text})[0][1])
        self.assertEqual(self.rules(**{QUICK: text}), ["workflow"])
        self.assertEqual(self.rules(**{".github/workflows/x.yml": "on: push\non: pull_request\njobs: {a: {runs-on: x}}\n"}),
                         ["workflow"])

    def test_workflows_that_call_each_other_are_read_once(self):
        steps = re.search(r"    runs-on: ubuntu-latest\n    timeout-minutes: 15\n.*?make test\n", example("quick"), re.S).group(0)
        def called(number):
            return f".github/workflows/c{number}.yml"
        files = {called(number): "on: workflow_call\njobs:\n" + "".join(
            f"  {name}: {{uses: ./{called(number + 1)}}}\n" for name in "abc") for number in range(20)}
        files[called(20)] = "on: workflow_call\njobs: {last: {runs-on: x}}\n"
        files[QUICK] = example("quick").replace(steps, f"    uses: ./{called(0)}\n")
        self.assertEqual(self.rules(**files), ["timeout"])

    def test_a_workflow_the_policy_names_and_nobody_wrote(self):
        self.change("does not exist", "workflow", **{FULL: None})


class PinnedTests(LaneCase):
    """Every outside action is pinned to a commit."""

    SHA, DIGEST = "0123456789abcdef" * 2 + "01234567", "0123456789abcdef" * 4
    ACTION = ".github/actions/build/action.yml"

    def judged(self, **files):
        found = lanes.Findings()
        files = {path: text.encode() for path, text in enrolled(**files).items() if path.startswith(".github/")}
        lanes.check_workflows(lanes.parse_policy_v2(files[POLICY]), files, found)
        return found.items

    def rules(self, **files):
        return [rule for rule, _ in self.judged(**files)]

    def places(self, value):
        """The same `uses` in each place GitHub reads one."""
        extra = ".github/workflows/other.yml"
        return {
            "step": {extra: f"on: push\njobs: {{a: {{runs-on: x, steps: [{{uses: {value}}}]}}}}\n"},
            "call": {extra: f"on: push\njobs: {{a: {{uses: {value}}}}}\n"},
            "action.yml": {self.ACTION: f"runs:\n  using: composite\n  steps:\n    - uses: {value}\n"},
            "action.yaml": {".github/x/action.yaml": f"runs: {{using: composite, steps: [{{uses: {value}}}]}}\n"},
        }

    def test_what_is_pinned(self):
        for value in ("./select", "./.github/actions/build", f"actions/checkout@{self.SHA}",
                      f"owner/repo/path/to/it@{self.SHA}", f"docker://alpine@sha256:{self.DIGEST}",
                      f"docker://ghcr.io:5000/o/i:1.2@sha256:{self.DIGEST}"):
            for place, files in self.places(f"'{value}'").items():
                self.assertEqual(self.rules(**files), [], (place, value))

    def test_what_is_not(self):
        for value in ("actions/checkout@v7", "actions/checkout@main", "actions/checkout", f"actions/checkout@{self.SHA[:12]}",
                      f"actions/checkout@{self.SHA}0", f"checkout@{self.SHA}", "docker://alpine:3", "docker://alpine@sha256:abc",
                      "kodflow/post-commit@main", "kodflow/post-commit/select@main", "kodflow/post-commit/block-merge@main",
                      "owner/repo/.github/workflows/x.yml@v1", "${{ matrix.action }}", ""):
            for place, files in self.places(f"'{value}'").items():
                found = self.judged(**files)
                self.assertEqual([rule for rule, _ in found], ["pinned"], (place, value))
                self.assertIn(next(iter(files)), found[0][1])

    def test_the_one_exemption(self):
        self.assertIn("kodflow/post-commit@main", enrolled()[STUB])
        self.assertEqual(self.rules(), [])
        for name in ("post-commit.yml", "post-commit-v2.yml"):
            self.assertEqual(self.rules(**{STUB: (ROOT / "stub" / name).read_text()}), [], name)
        stub = enrolled()[STUB]
        for other in ("kodflow/post-commit@v1", "kodflow/post-commit/select@main", "kodflow/post-commit/block-merge@main",
                      "Kodflow/post-commit@main"):
            text = stub.replace("kodflow/post-commit@main", other)
            self.assertEqual(self.rules(**{STUB: text}), ["pinned"], other)

    def test_a_comment_or_a_text_is_not_a_use(self):
        body = ("on: push\n# uses: a/b@v1\njobs:\n  a:\n    runs-on: x\n    env: {uses: a/b@v1}\n    steps:\n"
                "      - run: |\n          echo 'uses: a/b@v1'\n        with: {uses: a/b@v1}\n")
        self.assertEqual(self.rules(**{".github/workflows/other.yml": body}), [])

    def test_no_exception_allows_it(self):
        with self.assertRaisesRegex(ValueError, "rule must be one of"):
            lanes.parse_policy_v2(policy(exceptions=[{"rule": "pinned", "reason": "why"}]))

    def test_without_a_ci(self):
        files = {POLICY: '{"version": 2}', QUICK: None, FULL: None, **self.places("a/b@v1")["step"]}
        self.assertEqual(self.rules(**files), ["pinned"])

    def test_through_the_check_an_action_under_github_is_read(self):
        repo = self.repository()

        def judged(name, files):
            repo.branch(name, "develop", files)
            return self.lanes(repo, name)

        self.assertRefused(judged("feat/tag", self.places("a/b@v1")["action.yml"]), "pinned", says=self.ACTION)
        self.assertRefused(judged("feat/broken", {self.ACTION: "runs: [\n"}), "workflow", says="not valid YAML")
        # An action is no workflow: `on` means nothing there.
        action = f"on: pull_request\nruns: {{using: composite, steps: [{{uses: a/b@{self.SHA}}}]}}\n"
        self.assertGreen(judged("feat/pinned", {self.ACTION: action}))
        # Nor is another file under .github anything this reads.
        self.assertGreen(judged("feat/other", {".github/actions/build/other.yml": "uses: [\n"}))


class PolicyTests(LaneCase):
    def test_the_policy_of_the_pull_request_is_validated(self):
        self.change("unknown policy key: colour", "policy", **{POLICY: policy(colour="red")})

    def test_a_policy_cannot_be_removed_or_taken_back_to_version_1(self):
        self.change("it is absent", "policy", **{POLICY: None})
        with tempfile.TemporaryDirectory() as folder:
            repo = Repository(folder, enrolled())
            repo.branch("feat/x", "develop", {POLICY: '{"version": 1}'})
            self.assertRefused(self.lanes(repo, "feat/x"), "policy", says="version must be 2")

    def test_a_broken_policy_on_the_base_does_not_read_as_none(self):
        repo = self.repository(enrolled(**{POLICY: '{"version": 2,'}))
        repo.branch("feat/x", "develop")
        self.assertEqual(self.lanes(repo, "feat/x").rules[0], "policy")
        repo.branch("fix/policy", "develop", {POLICY: policy()})
        self.assertGreen(self.lanes(repo, "fix/policy"))

    def test_an_escaped_version_reads_as_the_parser_reads_it(self):
        escaped = policy().replace('"version"', '"\\u0076e\\u0072\\u0073i\\u006F\\u006e"')
        self.assertEqual(json.loads(escaped)["version"], 2)
        repo = self.repository(enrolled(**{POLICY: escaped}))
        repo.branch("feat/x", "develop")
        self.assertRefused(self.lanes(repo, "feat/x", LANES_ACTION="synchronize"), "new-commit")
        self.assertEqual(self.lanes(repo, "feat/x", PC_LANES_PYTHON="/nonexistent").code, 1)

    def test_an_escape_in_a_version_1_changes_nothing(self):
        repo = self.repository({POLICY: '{"version": 1, "note": "\\u00e9"}', "code.txt": "one\n"})
        repo.branch("feat/x", "develop")
        for python in (sys.executable, "/nonexistent"):
            self.assertGreen(self.lanes(repo, "feat/x", LANES_ACTION="synchronize", PC_LANES_PYTHON=python))

    def test_a_branch_cut_before_the_enrolment_is_judged_as_merged(self):
        repo = self.repository({"code.txt": "one\n"})
        repo.branch("feat/x", "develop")
        repo.git("switch", "-q", "develop")
        repo.commit(enrolled())
        self.assertGreen(self.lanes(repo, "feat/x"))

    def test_a_workflow_changed_on_both_sides_is_judged_as_merged(self):
        repo = self.repository(enrolled(**{QUICK: "# top\n" + example("quick").replace("minutes: 15", "minutes: 45")}))
        repo.branch("feat/x", "develop", {QUICK: "# other\n" + example("quick").replace("minutes: 15", "minutes: 45")})
        self.assertRefused(self.lanes(repo, "feat/x"), "timeout")
        repo.git("switch", "-q", "develop")
        repo.commit({QUICK: "# top\n" + example("quick")})
        self.assertGreen(self.lanes(repo, "feat/x"))

    def test_a_workflow_renamed_on_develop_is_judged_as_merged(self):
        repo = self.repository()
        repo.branch("feat/x", "develop", {QUICK: example("quick").replace("make test", "make check")})
        repo.git("switch", "-q", "develop")
        fast = ".github/workflows/fast.yml"
        repo.commit({QUICK: None, fast: example("quick"), POLICY: policy(quick=fast)})
        self.assertGreen(self.lanes(repo, "feat/x"))

    def test_in_a_conflict_the_head_stands(self):
        repo = self.repository()
        repo.branch("feat/x", "develop", {QUICK: example("quick").replace("minutes: 15", "minutes: 45"), "code.txt": "two\n"})
        repo.git("switch", "-q", "develop")
        repo.commit({QUICK: example("quick").replace("minutes: 15", "minutes: 20"), "code.txt": "three\n"})
        self.assertRefused(self.lanes(repo, "feat/x"), "timeout", says="timeout-minutes: 45")


class NoChangeTests(LaneCase):
    """Without a version 2 policy on the base branch, no verdict changes."""

    BAD = {QUICK: "on: pull_request\njobs: {a: {runs-on: x}}\n", "code.txt": "one\n"}

    def silent(self, files):
        repo = self.repository(files)
        repo.branch("feat/x", "develop")
        repo.git("switch", "-q", "main")
        repo.commit({"direct": "x"})
        for base in ("main", "develop"):
            for action in ("opened", "synchronize"):
                # Not even python3 is needed.
                self.assertGreen(self.lanes(repo, "feat/x", base, LANES_ACTION=action, PC_LANES_PYTHON="/nonexistent"))

    def test_no_policy(self):
        self.silent(self.BAD)

    def test_version_1_the_real_policy_of_this_repository(self):
        text = (ROOT / POLICY).read_text()
        if json.loads(text)["version"] != 1:
            text = '{"version": 1}'
        self.silent({**self.BAD, POLICY: text})

    def test_other_events(self):
        repo = self.repository(enrolled(**self.BAD))
        for event in ("push", "merge_group", "workflow_dispatch", "schedule"):
            self.assertGreen(self.lanes(repo, "develop", LANES_EVENT=event, LANES_BASE="", LANES_HEAD=""))

    def test_the_pull_request_that_enrols_is_only_warned(self):
        repo = self.repository(self.BAD)
        extra = ".github/workflows/old.yml"
        repo.branch("feat/enrol", "develop", {**enrolled(), extra: "on: pull_request\njobs: {a: {runs-on: x}}\n"})
        for base in ("develop", "main"):
            result = self.lanes(repo, "feat/enrol", base, LANES_ACTION="synchronize")
            self.assertEqual(result.code, 0, result.output)
            self.assertIn("extra-workflow", result.rules)
            self.assertIn("::warning::lanes, extra-workflow", result.output)
            self.assertNotIn("::error::", result.output)
            self.assertNotIn(lanes.MOVE_MARKER, result.report)

    def action(self, repo, head, base, gate_only=False, **event):
        """The gate's step as action.yml writes it, or without the call of lanes.sh."""
        step = next(item for item in yaml.safe_load((ROOT / "action.yml").read_text())["runs"]["steps"] if item.get("id") == "gate")
        script = step["run"]
        if gate_only:
            script, count = re.subn(r"^LANES_BASE_SHA=.*\\\n.*lanes\.sh.*\n", "", script, flags=re.M)
            self.assertEqual(count, 1)
        head_sha, base_sha = repo.git("rev-parse", head), repo.git("rev-parse", base)
        for name, value in (("github.action_path", str(ROOT)), ("steps.rev.outputs.head", head_sha),
                            ("steps.rev.outputs.range", f"{base_sha}..{head_sha}")):
            script = script.replace("${{ %s }}" % name, value)
        self.assertNotIn("${{", script)
        # A fixed delimiter, so that two runs compare byte for byte.
        script = script.replace("${RANDOM}${RANDOM}", "x")
        report, output, summary = (self.folder / name for name in ("r.md", "out", "sum"))
        for path in (report, output, summary):
            path.write_text("")
        done = subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=repo.checkout(head), capture_output=True, text=True,
                              env={**CLEAN, **self.event(repo, head, base, **event), "LANES_RANGE": f"{base_sha}..{head_sha}",
                                   "PC_AUTHORS": "kodflow", "PC_REPORT": str(report), "GITHUB_OUTPUT": str(output),
                                   "GITHUB_STEP_SUMMARY": str(summary), "PC_REPOSITORY": REPO})
        return done.returncode, done.stdout, report.read_text(), output.read_text(), summary.read_text()

    def test_the_whole_action_is_byte_for_byte_the_same(self):
        for files in (self.BAD, {**self.BAD, POLICY: '{"version": 1}'}):
            with tempfile.TemporaryDirectory() as folder:
                repo = Repository(folder, files)
                repo.branch("feat/good", "develop")
                repo.git("switch", "-q", "-c", "feat/bad", "develop")
                repo.commit({"b": "b"}, "not conventional")
                for head, passed in (("feat/good", "true"), ("feat/bad", "false")):
                    after = self.action(repo, head, "develop", LANES_ACTION="synchronize")
                    self.assertEqual(after, self.action(repo, head, "develop", gate_only=True, LANES_ACTION="synchronize"))
                    self.assertIn(f"passed={passed}\n", after[3])

    def test_one_verdict_and_one_report(self):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        code, _, report, output, _ = self.action(repo, "feat/x", "develop", LANES_ACTION="synchronize")
        self.assertEqual(code, 0)
        self.assertIn("passed=false\n", output)
        self.assertIn("**new-commit**", output)
        self.assertIn("## post-commit\n", report)
        self.assertIn("passed=true\n", self.action(repo, "feat/x", "develop")[3])


class RunnerTests(LaneCase):
    """What the runner lacks refuses an enrolled repository, in so many words."""

    def python(self, body):
        path = self.folder / "python"
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    def unable(self, python, says):
        repo = self.repository()
        repo.branch("feat/x", "develop")
        result = self.lanes(repo, "feat/x", PC_LANES_PYTHON=python)
        self.assertEqual(result.code, 1, result.output)
        self.assertIn(says, result.report)
        self.assertIn("::error::lanes: ", result.output)

    def test_the_pull_request_never_runs_its_own_python(self):
        """It ships modules under every name this imports; each leaves a trace."""
        trace = self.folder / "trace"
        body = f"open({str(trace)!r}, 'a').write(__name__ + chr(10))\nraise SystemExit(0)\n"
        names = ("yaml", "pip", "json", "flow_policy", "flow_core", "re", "subprocess", "argparse", "tempfile", "os",
                 "dataclasses", "itertools", "sys", "site", "sitecustomize", "usercustomize", "lanes", "encodings")
        files = {**{f"{name}.py": body for name in names},
                 **{f"{name}/__init__.py": body for name in ("yaml", "pip")}, "pip/__main__.py": body}
        repo = self.repository()
        repo.branch("feat/x", "develop", files)
        # As it is, and on a python that has no PyYAML, where pip runs too.
        bare = self.python(f'case "$*" in *"import yaml"*) "{sys.executable}" "$@"; exit 1 ;; esac\n'
                           f'exec "{sys.executable}" "$@"\n')
        for python in (sys.executable, bare):
            result = self.lanes(repo, "feat/x", LANES_ACTION="synchronize", PC_LANES_PYTHON=python,
                                PYTHONPATH=".", PYTHONSTARTUP="yaml.py")
            self.assertEqual(result.code, 1, result.output)
            self.assertFalse(trace.exists(), trace.read_text() if trace.exists() else "")
        self.assertIn("lanes", result.output)

    def test_no_python(self):
        self.unable("/nonexistent", "no python3 of version 3.10 or later")

    def test_no_yaml_and_no_network(self):
        self.unable(self.python('case "$*" in *"import yaml"*|*pip*) exit 1 ;; *) exit 0 ;; esac\n'), "has no PyYAML")

    def test_a_crash_is_not_green(self):
        self.unable(self.python('case "$*" in *lanes.py*) exit 1 ;; *) exit 0 ;; esac\n'), "an error of its own")

    def test_an_enrolment_is_not_blocked_by_it(self):
        repo = self.repository({"code.txt": "one\n"})
        repo.branch("feat/enrol", "develop", enrolled())
        result = self.lanes(repo, "feat/enrol", PC_LANES_PYTHON="/nonexistent")
        self.assertEqual(result.code, 0)
        self.assertIn("::warning::lanes: ", result.output)


class OwnTests(unittest.TestCase):
    def test_the_workflows_of_this_repository_follow_the_rule(self):
        files = {str(path.relative_to(ROOT)): path.read_bytes() for path in (ROOT / ".github").rglob("*")
                 if path.is_file() and (path.name == "flow-policy.json" or path.suffix in (".yml", ".yaml"))}
        found = lanes.Findings()
        lanes.check_workflows(lanes.parse_policy_v2(files[POLICY]), files, found)
        self.assertEqual(found.items, [])


class ExampleTests(unittest.TestCase):
    def test_the_summaries_of_the_examples_are_red_unless_every_job_succeeded(self):
        for name, job in (("quick", "ci-develop"), ("full", "ci-main")):
            script = yaml.safe_load(example(name))["jobs"][job]["steps"][0]["run"]
            for results, green in ((["success"], True), (["success", "failure"], False), (["skipped"], False),
                                   (["cancelled"], False), ([], False)):
                needs = json.dumps({str(index): {"result": item} for index, item in enumerate(results)})
                done = subprocess.run(["bash", "-e", "-c", script], env={**CLEAN, "NEEDS": needs}, capture_output=True)
                self.assertEqual(done.returncode == 0, green, results)


class BlockMergeTests(LaneCase):
    """The scripts of block-merge/action.yml, as they stand, against a fake gh."""

    GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE/calls"
case "$*" in
    "api repos/owner/name/pulls/7 --jq .base.ref") cat "$FAKE/base" ;;
    "api repos/owner/name/pulls/7 -X PATCH -f base=develop") [ ! -e "$FAKE/refuse" ] && printf develop > "$FAKE/base" ;;
    "api repos/owner/name/rulesets") echo '[{"name":"post-commit"}]' ;;
    "api repos/owner/name/issues/7/comments --paginate"*) ;;
    "api repos/owner/name/issues/7/comments -f body="*) printf '%s' "${4#body=}" > "$FAKE/comment" ;;
    "pr view 7"*) echo "$JUDGED" ;;
    "pr ready --undo 7"*) ;;
    *) echo "unmocked: $*" >&2; exit 97 ;;
esac
"""

    def run_action(self, report, head="feat/x", base="main", current=None, refuse=False, head_repo=REPO, author="kodflow"):
        fake = self.folder / "fake"
        fake.mkdir(exist_ok=True)
        (fake / "gh").write_text(self.GH)
        (fake / "gh").chmod(0o755)
        (fake / "base").write_text(current or base)
        for name in ("calls", "comment"):
            (fake / name).write_text("")
        if refuse:
            (fake / "refuse").touch()
        values = {"inputs.token": "t", "inputs.report": report, "github.event.pull_request.number": "7",
                  "github.repository": REPO, "github.base_ref": base, "github.head_ref": head, "github.run_id": "1",
                  "github.server_url": "https://github.com", "github.event.pull_request.head.sha": "0123456789abcdef",
                  "github.event.pull_request.head.repo.full_name": head_repo,
                  "github.event.pull_request.user.login": author}
        outputs = {}
        for step in yaml.safe_load((ROOT / "block-merge/action.yml").read_text())["runs"]["steps"]:
            if "if" in step:
                self.assertEqual(step["if"], "steps.lane.outputs.skip != 'true'")
                if outputs.get("skip") == "true":
                    continue
            context = {**values, **{f"steps.lane.outputs.{key}": value for key, value in outputs.items()}}
            env = {key: re.sub(r"\$\{\{ (.*?) \}\}", lambda match: context.get(match.group(1), ""), value)
                   for key, value in step["env"].items()}
            target = self.folder / "output"
            target.write_text("")
            done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
                                  env={**CLEAN, "JUDGED": "", **env, "FAKE": str(fake), "GITHUB_OUTPUT": str(target),
                                       "PATH": f"{fake}:{CLEAN['PATH']}"}, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            outputs.update(line.split("=", 1) for line in target.read_text().splitlines())
        return (fake / "calls").read_text(), (fake / "comment").read_text()

    def test_a_stray_pull_request_is_moved_to_develop(self):
        repo = self.repository()
        repo.branch("feat/x", "main")
        # The report the check really writes, not one made for this test.
        calls, comment = self.run_action(self.lanes(repo, "feat/x", "main").report)
        self.assertIn("-X PATCH -f base=develop", calls)
        self.assertIn("Moved from `main` to `develop`", comment)
        self.assertIn("gh pr ready --undo 7 -R owner/name && gh pr ready 7 -R owner/name", comment)

    def test_a_refusal_of_github_is_not_told_as_a_move(self):
        _, comment = self.run_action(lanes.MOVE_MARKER + "\nx", refuse=True)
        self.assertNotIn("Moved from", comment)

    def test_a_base_somebody_changed_since_is_kept(self):
        calls, _ = self.run_action(lanes.MOVE_MARKER + "\nx", current="release")
        self.assertNotIn("PATCH", calls)

    def test_every_other_red_is_handled_as_before(self):
        for report in ("## post-commit\nx", "", "## post-commit\n" + lanes.MOVE_MARKER):
            calls, comment = self.run_action(report)
            self.assertNotIn("PATCH", calls)
            self.assertNotIn("Moved from", comment)
            self.assertIn("pr ready --undo 7", calls)
            self.assertTrue(comment.startswith("<!-- post-commit-verdict -->\n\n> The `post-commit` ruleset requires"))

    def test_a_promotion_is_left_alone(self):
        app = "kodflow-ci[bot]"
        calls, _ = self.run_action("## post-commit\nx", head="promote/0123456789ab", author=app)
        self.assertEqual(calls, "")
        # Nor is the branch of a fork, nor one a person opened under that name, on
        # any version, nor one that only looks like one.
        for changes in ({"head_repo": "someone/name", "author": app}, {"author": "kodflow"}, {"author": "kodflow-ci"}):
            calls, comment = self.run_action("## post-commit\nx", head="promote/0123456789ab", **changes)
            self.assertIn("pr ready --undo", calls, changes)
            self.assertTrue(comment, changes)
        self.assertIn("pr ready --undo", self.run_action("## post-commit\nx", head="promote/other", author=app)[0])


class CodeRabbitTests(unittest.TestCase):
    def test_the_setting_of_a_version_2_repository_renders_for_every_owner(self):
        local = re.search(r"\*\*CodeRabbit\.\*\*.*?```yaml\n(.*?)```", README, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as handle:
            handle.write(local)
            handle.flush()
            for owner in ("kodflow", "kitsunium", "supervizio"):
                done = subprocess.run([sys.executable, str(ROOT / "scripts/coderabbit.py"), "render", "--root",
                                       str(ROOT / "stub/coderabbit"), "--owner", owner, "--local", handle.name],
                                      capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                review = yaml.safe_load(done.stdout)["reviews"]["auto_review"]
                self.assertIs(review["enabled"], True)
                self.assertEqual(review["base_branches"], ["^develop$"])
                self.assertIn("kodflow-ci[bot]", review["ignore_usernames"])


if __name__ == "__main__":
    unittest.main()
