from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

JOBS = Path(__file__).resolve().parent.parent / "scripts" / "delegate_jobs.py"


class InitTests(unittest.TestCase):
    def test_inits_started_together_all_succeed_and_leave_current_pointing_at_one_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            env = {**os.environ, "ORCHESTRATOR_ARTIFACT_ROOT": str(root)}
            processes = [
                subprocess.Popen(
                    [sys.executable, str(JOBS), "init", "--prefix", f"t{n}"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for n in range(8)
            ]
            results = [(process.wait(), process.stderr.read()) for process in processes]
            self.assertEqual([code for code, _ in results], [0] * 8, [err for _, err in results if err])
            runs = sorted(path.name for path in root.iterdir() if path.name.startswith("t"))
            self.assertEqual(len(runs), 8)
            self.assertIn((root / "current").readlink().name, runs)


if __name__ == "__main__":
    unittest.main()
