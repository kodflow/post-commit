import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parent.parent / "scripts/enforce.sh"


@unittest.skipUnless(SCRIPT.exists(), "requires repository scripts")
class EnforceFlowTests(unittest.TestCase):
    def test_guarantee_failure_is_not_hidden_and_the_generator_is_never_called(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gh").write_text('''#!/bin/bash
case "$*" in
  "repo view "*) echo main ;;
  *" --input -"*) cat > /dev/null ;;
  *contents/.coderabbit*|*flow-policy.json*) echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;;
  "pr list "*) ;;
  *rulesets/1*) echo 0 ;;
  *rulesets*) echo '[{"name":"post-commit","id":1}]' ;;
  *) echo public ;;
esac
''')
            (root / "python3").write_text('''#!/bin/bash
if [ "$1" = -c ] || [ "$2" = check-policy ]; then exit 0; fi
printf '%s\\n' "$*" >> "$FLOW_LOG"
case "$1" in
  */flow/promote.py) [ -z "$OVERDUE" ] || { echo "$OVERDUE"; exit 1; } ;;
  */flow/*) exit "$FLOW_RESULT" ;;
  *coderabbit.py) echo present > "${10}/kind"; : > "${10}/note"; : > "${10}/delete" ;;
esac
''')
            for name in ("gh", "python3"):
                (root / name).chmod(0o755)
            log = root / "calls"
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                       FLOW_LOG=str(log), FLOW_RESULT="0", OVERDUE="")
            for flag, mode, message in (("--audit", "--check", "flow guarantee drift"),
                                        ("--apply", "--apply", "flow guarantee failed")):
                with self.subTest(flag):
                    command = ["bash", str(SCRIPT), flag, "--flow", "kodflow/post-commit"]
                    log.write_text("")
                    failed = subprocess.run(command, env=env | {"FLOW_RESULT": "1"}, capture_output=True, text=True)
                    self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                    self.assertIn(message, failed.stdout)
                    calls = [line for line in log.read_text().splitlines() if "/flow/" in line.split()[0]]
                    # The daily run also asks for forgotten promotions.
                    if flag == "--apply":
                        self.assertTrue(calls.pop().endswith("/flow/promote.py overdue kodflow/post-commit main"))
                    self.assertEqual(len(calls), 1, calls)
                    self.assertIn("flow_guarantee.py", calls[0])
                    self.assertTrue(calls[0].endswith(f"{mode} -- kodflow/post-commit"), calls[0])
                    passed = subprocess.run(command, env=env, capture_output=True, text=True)
                    self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
            late = subprocess.run(["bash", str(SCRIPT), "--apply", "--flow", "kodflow/post-commit"],
                                  env=env | {"OVERDUE": "kodflow/post-commit: open for more than a day"},
                                  capture_output=True, text=True)
            self.assertEqual(late.returncode, 1, late.stdout + late.stderr)
            self.assertIn("  kodflow/post-commit: open for more than a day", late.stdout)
            # An error of its own names no repository: the run says which one.
            broken = subprocess.run(["bash", str(SCRIPT), "--apply", "--flow", "kodflow/post-commit"],
                                    env=env | {"OVERDUE": "::error::unexpected ValueError"}, capture_output=True, text=True)
            self.assertEqual(broken.returncode, 1, broken.stdout + broken.stderr)
            self.assertIn("  kodflow/post-commit: open promotions unreadable", broken.stdout)
            self.assertNotIn("::error::", broken.stdout)

    def test_a_version_2_policy_needs_no_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "gh").write_text('''#!/bin/bash
case "$*" in
  "repo view "*) echo main ;;
  *flow-policy.json*)
    [ "$FLOW_POLICY" = absent ] && { echo 'gh: Not Found (HTTP 404)' >&2; exit 1; }
    [ "$FLOW_POLICY" = broken ] && { echo 'gh: Bad gateway (HTTP 502)' >&2; exit 1; }
    content="$(printf '%s' "$FLOW_POLICY" | base64)"
    case "$*" in *" --jq .content"*) echo "$content" ;; *) printf '{"content":"%s"}' "$content" ;; esac ;;
  *" --input -"*) cat > /dev/null ;;
  *contents/.coderabbit*) echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;;
  "pr list "*) ;;
  *rulesets/1*) echo 0 ;;
  *rulesets*) echo '[{"name":"post-commit","id":1}]' ;;
  *) echo public ;;
esac
''')
            (root / "python3").write_text('''#!/bin/bash
if [ "$1" = -c ]; then case "$2" in *projects*) exit 1 ;; *) exit 0 ;; esac; fi
printf '%s\\n' "$*" >> "$FLOW_LOG"
case "$1" in *coderabbit.py) echo present > "${10}/kind"; : > "${10}/note"; : > "${10}/delete" ;; esac
''')
            for name in ("gh", "python3"):
                (root / name).chmod(0o755)
            log = root / "calls"
            for policy, called, status in (('{"version": 2}', True, 0), ('{"version": 1}', False, 0),
                                           ("absent", False, 0), ("broken", False, 1)):
                with self.subTest(policy=policy):
                    log.write_text("")
                    env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                               FLOW_LOG=str(log), FLOW_POLICY=policy)
                    done = subprocess.run(["bash", str(SCRIPT), "--apply", "--flow", "kodflow/post-commit"],
                                          env=env, capture_output=True, text=True)
                    self.assertEqual(done.returncode, status, done.stdout + done.stderr)
                    self.assertEqual("flow_guarantee.py" in log.read_text(), called)
                    self.assertEqual("flow policy unreadable" in done.stdout, bool(status))
