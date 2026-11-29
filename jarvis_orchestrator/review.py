"""Executable gate for a separate reviewer's bounded, structured report.

Invoked by absolute filename, including from an installed wheel's worktrees.
A review is qualitative evidence; it never replaces the project's checks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys


REVIEW_INSTRUCTION = '''Review the complete integrated change against the original goal.
Do not modify files. Check correctness, regressions, and whether the requested behavior is actually implemented.
Your final report MUST be a JSON object, without Markdown fences, with exactly these fields:
{"verdict":"pass" or "changes_requested", "summary":"concise evidence", "findings":["concrete blocking finding", ...]}.
Use pass only when there are no blocking findings; use changes_requested if anything important remains unverified or broken.
The orchestrator independently runs the configured project checks after this review.'''


def check_report(path: Path) -> dict:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 131072:
        raise ValueError('Review report must be a regular file of at most 128 KiB')
    with path.open('rb') as stream:
        encoded = stream.read(131073)
    if len(encoded) > 131072:
        raise ValueError('Review report exceeds 128 KiB')
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Review report contains a duplicate field')
            value[key] = item
        return value
    value = json.loads(encoded.decode('utf-8'), object_pairs_hook=unique)
    if not isinstance(value, dict) or set(value) != {'verdict', 'summary', 'findings'}:
        raise ValueError('Review report must contain verdict, summary, and findings')
    if not isinstance(value['verdict'], str) or value['verdict'] not in {'pass', 'changes_requested'}:
        raise ValueError('Unknown review verdict')
    if not isinstance(value['summary'], str) or not value['summary'].strip():
        raise ValueError('Review summary is required')
    findings = value['findings']
    if not isinstance(findings, list) or len(findings) > 100 or any(not isinstance(x, str) or not x.strip() for x in findings):
        raise ValueError('Review findings must be a bounded list of nonempty strings')
    if value['verdict'] != 'pass' or findings:
        raise ValueError('Review requested changes: ' + '; '.join(findings or [value['summary']])[:8000])
    return value


def main() -> int:
    try:
        path = os.environ.get('JARVIS_TASK_REPORT')
        if not path:
            raise ValueError('Missing durable task report path')
        report = check_report(Path(path))
        print(json.dumps({'review_passed': True, 'summary': report['summary']}, ensure_ascii=True))
        return 0
    except (OSError, ValueError, TypeError, RecursionError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
