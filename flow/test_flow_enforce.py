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
  *contents/.coderabbit*) echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;;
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
  */flow/*) exit "$FLOW_RESULT" ;;
  *coderabbit.py) echo present > "${10}/kind"; : > "${10}/note"; : > "${10}/delete" ;;
esac
''')
            for name in ("gh", "python3"):
                (root / name).chmod(0o755)
            log = root / "calls"
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                       FLOW_LOG=str(log), FLOW_RESULT="0")
            for flag, mode, message in (("--audit", "--check", "flow guarantee drift"),
                                        ("--apply", "--apply", "flow guarantee failed")):
                with self.subTest(flag):
                    command = ["bash", str(SCRIPT), flag, "--flow", "kodflow/post-commit"]
                    log.write_text("")
                    failed = subprocess.run(command, env=env | {"FLOW_RESULT": "1"}, capture_output=True, text=True)
                    self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
                    self.assertIn(message, failed.stdout)
                    calls = [line for line in log.read_text().splitlines() if "/flow/" in line.split()[0]]
                    self.assertEqual(len(calls), 1, calls)
                    self.assertIn("flow_guarantee.py", calls[0])
                    self.assertTrue(calls[0].endswith(f"{mode} -- kodflow/post-commit"), calls[0])
                    passed = subprocess.run(command, env=env, capture_output=True, text=True)
                    self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
