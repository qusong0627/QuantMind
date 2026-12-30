"""Execute one Strategy Lab request from the sandbox's read-only input."""

import json
import subprocess
import sys
from pathlib import Path


def main() -> int:
    if sys.argv[1:] != ["lab"]:
        raise ValueError("Unsupported OSS sandbox operation")
    result = subprocess.run(
        [sys.executable, "-u", "-m", "backend.services.engine.strategy_lab.runner.worker"],
        check=False,
    )
    Path("/output/complete.json").write_text(
        json.dumps({"exit_code": result.returncode}), encoding="utf-8"
    )
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
