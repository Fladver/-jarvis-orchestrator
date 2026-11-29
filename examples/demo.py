#!/usr/bin/env python3
"""Offline DAG, failed-check retry and patch export; all artifacts are retained.

Run from a source checkout without installing the package:
    python examples/demo.py
    python examples/demo.py --directory /tmp/my-new-jarvis-demo

The optional directory must not exist. This demo never resets an existing
repository and never calls a model. Commands run locally with the command
backend; their sandbox setting is not an operating-system sandbox.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap


SOURCE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE_ROOT))

from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.storage import Store


def command(script: str) -> list[str]:
    return [sys.executable, "-c", textwrap.dedent(script).strip()]


def definition() -> dict:
    """Two independent producers feed a consumer that must retry once."""
    check_answer = command("""
        from pathlib import Path
        left = int(Path('left.txt').read_text())
        right = int(Path('right.txt').read_text())
        actual = int(Path('answer.txt').read_text())
        assert actual == left + right == 42, f'expected 42, received {actual}'
        print('Both dependency files are visible; answer is correct.')
    """)
    return {
        "version": 1,
        "name": "offline-dag-retry-demo",
        "backend": {"kind": "command"},
        "policy": {"sandbox": "workspace-write", "inherit_auth_env": False},
        "limits": {
            "max_concurrency": 2,
            "max_attempts": 5,
            "worker_timeout_seconds": 20,
            "run_timeout_seconds": 120,
            "max_output_bytes": 1_048_576,
        },
        "tasks": [
            {
                "id": "left", "write": True, "max_attempts": 1,
                "command": command("from pathlib import Path; Path('left.txt').write_text('20\\n')"),
            },
            {
                "id": "right", "write": True, "max_attempts": 1,
                "command": command("from pathlib import Path; Path('right.txt').write_text('22\\n')"),
            },
            {
                "id": "combine", "write": True, "max_attempts": 2,
                "depends_on": ["left", "right"],
                "command": command("""
                    import os
                    from pathlib import Path
                    attempt = int(os.environ['JARVIS_ATTEMPT_NUMBER'])
                    left = int(Path('left.txt').read_text())
                    right = int(Path('right.txt').read_text())
                    # First worker exits successfully but produces a bad answer.
                    # The independent task check rejects it; attempt 2 repairs it.
                    answer = left + right - (1 if attempt == 1 else 0)
                    Path('answer.txt').write_text(str(answer) + '\\n')
                    print(f'Attempt {attempt}: dependencies={left},{right}; answer={answer}')
                """),
                "checks": [{"argv": check_answer, "timeout_seconds": 10}],
            },
            {
                "id": "review", "role": "reviewer", "write": False,
                "max_attempts": 1, "depends_on": ["combine"],
                "command": check_answer,
            },
        ],
        "checks": [{
            "argv": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            "timeout_seconds": 20,
        }],
    }


def initialize_repository(repo: Path) -> None:
    repo.mkdir()
    (repo / "tests").mkdir()
    (repo / "README.md").write_text(
        "# Jarvis offline demo fixture\n\n"
        "This source checkout stays unchanged. Worker output belongs to a separate integration branch.\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("__pycache__/\n*.py[cod]\n", encoding="utf-8")
    (repo / "tests" / "test_result.py").write_text(textwrap.dedent("""
        from pathlib import Path
        import unittest

        class ResultTests(unittest.TestCase):
            def test_integrated_dependencies_and_repaired_answer(self):
                self.assertEqual(Path('left.txt').read_text(), '20\\n')
                self.assertEqual(Path('right.txt').read_text(), '22\\n')
                self.assertEqual(Path('answer.txt').read_text(), '42\\n')

        if __name__ == '__main__':
            unittest.main()
    """).lstrip(), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    prefix = ["git", "-C", str(repo), "-c", f"core.hooksPath={os.devnull}",
              "-c", "core.fsmonitor=false", "-c", "commit.gpgSign=false",
              "-c", "user.name=Jarvis Demo", "-c", "user.email=demo@example.invalid"]
    for args in (["init", "--quiet", "-b", "main"], ["add", "--all"],
                 ["commit", "--quiet", "-m", "Create offline verification fixture"]):
        subprocess.run([*prefix, *args], env=env, check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path,
                        help="new directory for the source fixture, state and retained results")
    args = parser.parse_args(argv)
    directory: Path | None = None
    try:
        if not sys.platform.startswith("linux"):
            raise RuntimeError("This demonstration requires Linux or WSL.")
        if shutil.which("git") is None:
            raise RuntimeError("Git is required for the offline demonstration.")
        if args.directory is None:
            directory = Path(tempfile.mkdtemp(prefix="jarvis-demo-")).resolve()
        else:
            requested = args.directory.expanduser().absolute()
            if requested.exists() or requested.is_symlink():
                raise ValueError("--directory must name a new path; existing directories are never reused.")
            requested.mkdir(parents=True, exist_ok=False, mode=0o700)
            directory = requested.resolve()
        repo, state = directory / "project", directory / "state"
        initialize_repository(repo)
        workflow = definition()
        (directory / "workflow.json").write_text(json.dumps(workflow, indent=2) + "\n", encoding="utf-8")
        engine = Engine(Store(state, global_workers=2))
        run_id = engine.create(workflow, repo)
        report = engine.run(run_id)
        patch_path = engine.export(run_id, directory / "result.patch") if report["status"] == "accepted" else None
        report_path = directory / "report.json"
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        combine = sorted((a for a in report["attempts"] if a["task_id"] == "combine"), key=lambda a: a["ordinal"])
        retry_observed = [(a["ordinal"], a["status"]) for a in combine] == [(1, "failed"), (2, "completed")]
        source_preserved = all(not (repo / name).exists() for name in ("left.txt", "right.txt", "answer.txt"))
        summary = {
            "status": report["status"], "run_id": run_id,
            "directory": str(directory), "source": str(repo), "state": str(state),
            "integration": ({key: report["integration"][key] for key in ("path", "branch", "head")}
                            if report["integration"] else None),
            "report": str(report_path),
            "artifacts": report["artifacts"], "patch": patch_path,
            "retry_observed": retry_observed, "source_preserved": source_preserved,
            "attempts": [{"task": a["task_id"], "number": a["ordinal"], "status": a["status"]}
                         for a in report["attempts"]],
            "checks": [{"scope": c["scope"], "passed": c["result"]["passed"],
                        "returncode": c["result"]["returncode"]} for c in report["checks"]],
            "usage": report["usage"], "error": report["error"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if report["status"] == "accepted" and retry_observed and source_preserved else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({"status": "demo-error", "error": str(error),
                          "directory": str(directory) if directory else None,
                          "artifacts_retained": directory is not None}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
