"""Run the repository's offline checks from any working directory."""
from pathlib import Path
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent
CHECKS = [
    ("smoke_tau_reset.py",),
    ("backtest_geometry.py", "--check"),
    ("run_lp_project.py", "--check"),
    ("run_strategy_factory.py", "--check"),
    ("run_course_factory.py", "--check"),
    ("test_submission_archive.py",),
]

if __name__ == "__main__":
    for script, *args in CHECKS:
        print(f"Running {script} {' '.join(args)}", flush=True)
        subprocess.run([sys.executable, str(SCRIPTS / script), *args],
                       cwd=SCRIPTS.parent, check=True)
