"""Regression checks for fast release gates (no live VPS or network)."""
import importlib.util
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("verify_ci",ROOT/"deploy/verify-ci.py")
ci=importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)

class ReleaseGateTests(unittest.TestCase):
    def test_ci_requires_exact_successful_main_push(self):
        sha="a"*40
        repo={"full_name":"dilshadshahsyed883-cmd/clipcutter"}
        run={"head_sha":sha,"head_branch":"main","event":"push","status":"completed",
             "conclusion":"success","path":".github/workflows/clipcutter-web-source.yml",
             "repository":repo,"head_repository":repo}
        self.assertTrue(ci.verified({"workflow_runs":[run]},sha))
        for changed in ({"head_sha":"b"*40},{"head_branch":"feature"},{"event":"pull_request"},
                        {"status":"in_progress"},{"conclusion":"failure"},{"conclusion":"cancelled"},
                        {"path":".github/workflows/other.yml"},{"repository":{"full_name":"other/repo"}},
                        {"head_repository":{"full_name":"other/repo"}}):
            self.assertFalse(ci.verified({"workflow_runs":[{**run,**changed}]},sha))
        for payload in ({},{"workflow_runs":[]},{"workflow_runs":[None]},None):
            self.assertFalse(ci.verified(payload,sha))

    def test_host_safety_and_runtime_reuse_remain(self):
        source=(ROOT/"deploy/guarded-release.sh").read_text()
        self.assertNotIn("-m unittest discover",source)
        for gate in ("remote_main","verify-ci.py","DEPENDENCIES=REUSED","DEPENDENCIES=INSTALLED",
                     "VPS_RUNTIME_SMOKE=PASS","SQLITE_BACKUP=PASS","Anonymous access check failed",
                     "CLIPCUTTER_ONLY_ROLLBACK_ATTEMPTED","PUBLIC_NGINX=UNCHANGED"):
            self.assertIn(gate,source)
        self.assertLess(source.index('verify-ci.py" "$SHA"'),source.index('STAGE="$ROOT/releases/$SHA"'))
        self.assertLess(source.index("VPS_RUNTIME_SMOKE=PASS"),source.index("SQLITE_BACKUP=PASS"))
        self.assertIn('ln -s "$RUNTIME" "$STAGE/.venv"',source)
        self.assertIn('sha256sum "$STAGE/requirements.txt"',source)
