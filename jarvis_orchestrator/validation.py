"""Check adapters with evidence beyond a tool's successful exit status.

This module is also a standalone script: discovered checks invoke it by its
absolute installed path, from the candidate checkout, using sys.executable.
The engine owns timeouts, output limits and the process tree. Child processes
inherit that tree; adapters do not create a competing session or shell.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


MAX_REPORT_BYTES = 8_388_608
MAX_REPORTS = 512


class CheckError(RuntimeError):
    """A check did not produce sufficient, trustworthy test evidence."""


def _tag(element):
    return element.tag.rsplit('}', 1)[-1]


def _count(attributes, key, default=0):
    value = attributes.get(key)
    if value is None:
        return default
    if not re.fullmatch(r'[0-9]{1,12}', value):
        raise CheckError(f'Invalid {key} counter in test report')
    return int(value)


def _xml(path):
    path = Path(path)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_REPORT_BYTES:
            raise CheckError('Test report is not a bounded regular file')
        with path.open('rb') as stream:
            data = stream.read(MAX_REPORT_BYTES + 1)
    except OSError as exc:
        raise CheckError(f'Test report was not produced: {path.name}') from exc
    if len(data) > MAX_REPORT_BYTES or b'\x00' in data or re.search(br'<!\s*(DOCTYPE|ENTITY)', data, re.IGNORECASE):
        raise CheckError('Test report is oversized or contains unsupported XML entities/encoding')
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise CheckError(f'Malformed XML test report: {path.name}') from exc


def parse_nunit_report(path):
    """Validate Unity's NUnit 2/3 results, including rc=0 failure reports."""
    root = _xml(path)
    name = _tag(root)
    if name not in {'test-run', 'test-results'}:
        raise CheckError('Expected a Unity NUnit test-run or test-results report')
    counters = root.attrib
    if name == 'test-results':
        # NUnit 2's total counts executed cases. not-run is an aggregate of
        # ignored + skipped + invalid, not an additional disjoint category.
        # Normalize to the same all-selected-cases count returned for NUnit 3.
        executed = _count(counters, 'total')
        invalid = _count(counters, 'invalid')
        ignored = _count(counters, 'ignored') + _count(counters, 'skipped')
        not_run = _count(counters, 'not-run', ignored + invalid)
        inconclusive = _count(counters, 'inconclusive')
        errors = _count(counters, 'errors') + _count(counters, 'failures')
        if not_run < ignored + invalid:
            raise CheckError('NUnit 2 not-run counters are inconsistent')
        total = executed + not_run
        failed = errors + invalid
        skipped = not_run - invalid + inconclusive
        passed = executed - errors - inconclusive
    else:
        total = _count(counters, 'total')
        failed = _count(counters, 'failed')
        skipped = _count(counters, 'skipped') + _count(counters, 'inconclusive')
        passed = _count(counters, 'passed', total - failed - skipped)
    result = counters.get('result', '').lower()
    bad_results = {'failed', 'failure', 'error', 'cancelled', 'invalid', 'notrunnable'}
    if failed or result in bad_results or counters.get('success', '').lower() == 'false':
        raise CheckError('Unity test report contains failed tests')
    cases = [node for node in root.iter() if _tag(node) in {'test-case', 'test-suite'}]
    for case in cases:
        outcome = case.attrib.get('result', '').lower()
        if (outcome in bad_results or (case.attrib.get('success', '').lower() == 'false'
                                      and outcome not in {'ignored', 'skipped', 'inconclusive', 'explicit'})):
            raise CheckError('Unity test report contains a failed test case')
    if total <= 0 or passed <= 0 or passed + failed + skipped > total:
        raise CheckError('Unity did not execute a passing test; empty/all-skipped reports are not acceptance')
    return {'total': total, 'passed': passed, 'failed': failed, 'skipped': skipped}


def parse_trx_report(path):
    """Validate .NET/VSTest TRX counters and individual result outcomes."""
    root = _xml(path)
    if _tag(root) != 'TestRun':
        raise CheckError('Expected a .NET TRX TestRun report')
    summaries = [node for node in root.iter() if _tag(node) == 'ResultSummary']
    counters = [node for node in root.iter() if _tag(node) == 'Counters']
    if len(counters) != 1 or len(summaries) != 1:
        raise CheckError('TRX report is missing unambiguous summary counters')
    values = counters[0].attrib
    total, executed, passed = (_count(values, key) for key in ('total', 'executed', 'passed'))
    failed = sum(_count(values, key) for key in ('failed', 'error', 'timeout', 'aborted', 'inconclusive', 'notRunnable'))
    outcome = summaries[0].attrib.get('outcome', '').lower()
    if failed or outcome in {'failed', 'error', 'aborted', 'timeout'}:
        raise CheckError('.NET TRX report contains failed or inconclusive tests')
    for node in root.iter():
        if _tag(node) == 'UnitTestResult' and node.attrib.get('outcome', '').lower() not in {'passed', 'notexecuted'}:
            raise CheckError('.NET TRX report contains an unsuccessful test result')
    if not 0 < passed <= executed <= total:
        raise CheckError('.NET did not execute a passing test; empty/all-skipped reports are not acceptance')
    return {'total': total, 'passed': passed, 'failed': failed, 'skipped': total - executed}


def parse_junit_report(path):
    """Validate Gradle JUnit XML without counting aggregate suites twice."""
    root = _xml(path)
    if _tag(root) not in {'testsuite', 'testsuites'}:
        raise CheckError('Expected a JUnit testsuite report')
    suites = [node for node in root.iter() if _tag(node) == 'testsuite'
              and not any(_tag(child) == 'testsuite' for child in node)]
    total = passed = failed = skipped = 0
    for suite in suites:
        values = suite.attrib
        count = _count(values, 'tests')
        errors = _count(values, 'errors') + _count(values, 'failures')
        ignored = _count(values, 'skipped') + _count(values, 'disabled')
        if errors or any(_tag(node) in {'failure', 'error'} for node in suite.iter()):
            raise CheckError('JUnit test report contains failures')
        if errors + ignored > count:
            raise CheckError('JUnit report counters are inconsistent')
        total += count
        failed += errors
        skipped += ignored
        passed += count - errors - ignored
    if total <= 0 or passed <= 0:
        raise CheckError('JUnit did not execute a passing test; empty/all-skipped reports are not acceptance')
    return {'total': total, 'passed': passed, 'failed': failed, 'skipped': skipped}


def artifact_directory(kind):
    """Allocate fresh results outside the checkout; never consume stale XML."""
    configured = os.environ.get('JARVIS_CHECK_ARTIFACTS')
    parent = Path(configured) if configured else Path(tempfile.gettempdir())
    if not parent.is_absolute():
        raise CheckError('JARVIS_CHECK_ARTIFACTS must be an absolute path outside the checkout')
    root = Path.cwd().resolve()
    if parent.is_symlink():
        raise CheckError('JARVIS_CHECK_ARTIFACTS must not be a symlink')
    resolved = parent.resolve()
    if resolved == root or root in resolved.parents:
        raise CheckError('JARVIS_CHECK_ARTIFACTS must be outside the checkout')
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=f'jarvis-{kind}-', dir=parent))
    print(f'Jarvis check artifacts: {directory}', flush=True)
    return directory


def _environment():
    env = dict(os.environ)
    env.update({'CI': 'true', 'PYTHONDONTWRITEBYTECODE': '1'})
    # Source in the isolated worktree takes priority over an editable package
    # installed from the original checkout. Do not inherit a foreign PYTHONPATH.
    env['PYTHONPATH'] = os.pathsep.join((str(Path.cwd()), str(Path.cwd() / 'src')))
    return env


def _executable_argv(argv, env):
    if os.name != 'nt' or Path(argv[0]).suffix.lower() not in {'.bat', '.cmd'}:
        return argv
    launcher = Path(argv[0]).resolve()
    candidates = {
        'npm': ['node_modules/npm/bin/npm-cli.js'],
        'pnpm': ['node_modules/pnpm/bin/pnpm.cjs', 'node_modules/corepack/dist/pnpm.js'],
        'yarn': ['node_modules/yarn/bin/yarn.js', 'node_modules/corepack/dist/yarn.js'],
    }.get(launcher.stem.lower(), [])
    node = launcher.with_name('node.exe')
    node_path = str(node) if node.is_file() else shutil.which('node.exe', path=env.get('PATH'))
    for relative in candidates:
        entry = launcher.parent / relative
        if node_path and entry.is_file():
            return [node_path, str(entry), *argv[1:]]
    raise CheckError('A native package-manager executable or its installed Node entrypoint is required; batch scripts are not interpreted')


def _run(argv):
    env = _environment()
    try:
        return subprocess.run(_executable_argv(argv, env), env=env, stdin=subprocess.DEVNULL, check=False).returncode
    except OSError as exc:
        raise CheckError(f'Cannot start check executable {Path(argv[0]).name}: {exc}') from exc


def _relative(value):
    path = Path(value)
    if path.is_absolute() or '..' in path.parts or '\x00' in value or value.startswith('-'):
        raise CheckError('Check target must be a relative path inside the checkout')
    root = Path.cwd().resolve()
    candidate = root / path
    for parent in (candidate, *candidate.parents):
        if parent == root:
            break
        if parent.is_symlink() or (hasattr(parent, 'is_junction') and parent.is_junction()):
            raise CheckError('Check targets must not use symlinks or junctions')
    if candidate.resolve() != root and root not in candidate.resolve().parents:
        raise CheckError('Check target escapes the checkout')
    return value


_UNITTEST_RUNNER = '''import sys, unittest
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test*.py")
if suite.countTestCases() == 0:
    print("No unittest tests discovered; this check cannot accept the result", file=sys.stderr)
    raise SystemExit(2)
result = unittest.TextTestRunner(verbosity=2).run(suite)
if result.testsRun <= len(result.skipped):
    print("All unittest tests were skipped; this check cannot accept the result", file=sys.stderr)
    raise SystemExit(2)
raise SystemExit(0 if result.wasSuccessful() else 1)
'''


def _reports(directory, suffix, *, gradle=False):
    found, walked = [], 0
    for base, directories, files in os.walk(directory, followlinks=False):
        walked += 1
        if walked > 8192:
            raise CheckError('Test-result search exceeds the directory limit')
        directories[:] = [name for name in directories
                           if name.lower() not in {'.git', '.gradle', 'node_modules', '.venv', 'library', 'temp'}
                           and not (Path(base) / name).is_symlink()
                           and not (hasattr(Path(base) / name, 'is_junction') and (Path(base) / name).is_junction())]
        for name in files:
            path = Path(base) / name
            if path.suffix.lower() != suffix or path.is_symlink():
                continue
            if gradle and not ('test-results' in path.relative_to(directory).parts and name.startswith('TEST-')):
                continue
            found.append(path)
            if len(found) > MAX_REPORTS:
                raise CheckError('Test-result search exceeds the report limit')
    return sorted(found)


def _signature(path):
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _report_summary(reports, parser):
    if not reports:
        raise CheckError('No test-result reports were produced; a successful process exit alone is insufficient')
    counts = {'total': 0, 'passed': 0, 'failed': 0, 'skipped': 0}
    for report in reports:
        result = parser(report)
        for key in counts:
            counts[key] += result[key]
    print(f"Verified test reports: {counts['passed']} passed, {counts['skipped']} skipped, {len(reports)} reports", flush=True)
    return 0


def _cargo(tool):
    env = _environment()
    try:
        child = subprocess.Popen(_executable_argv([tool, 'test', '--workspace', '--all-targets'], env), env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as exc:
        raise CheckError(f'Cannot start Cargo: {exc}') from exc
    pending, passed, failed = b'', 0, 0
    expression = re.compile(br'test result: (?:ok|FAILED)\. ([0-9]+) passed; ([0-9]+) failed;')
    assert child.stdout is not None
    with child.stdout:
        while True:
            block = child.stdout.read(8192)
            if not block:
                break
            sys.stdout.buffer.write(block)
            sys.stdout.buffer.flush()
            lines = (pending + block).split(b'\n')
            pending = lines.pop()[-65_536:]
            for line in lines:
                match = expression.search(line)
                if match:
                    passed += int(match.group(1))
                    failed += int(match.group(2))
        match = expression.search(pending)
        if match:
            passed += int(match.group(1))
            failed += int(match.group(2))
    code = child.wait()
    if code:
        return code
    if failed or not passed:
        raise CheckError('Cargo did not report a passing executed test; use the build check for projects without tests')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='kind', required=True)
    unit = sub.add_parser('unittest')
    unit.add_argument('--python', default=sys.executable)
    unit.add_argument('--start', default='tests')
    pytest = sub.add_parser('pytest')
    pytest.add_argument('--python', default=sys.executable)
    script = sub.add_parser('script')
    script.add_argument('--tool', required=True)
    script.add_argument('--name', choices=['test', 'typecheck', 'lint', 'build'], required=True)
    unity = sub.add_parser('unity')
    unity.add_argument('--editor', required=True)
    unity.add_argument('--platform', choices=['EditMode', 'PlayMode'], required=True)
    dotnet = sub.add_parser('dotnet')
    dotnet.add_argument('--tool', required=True)
    dotnet.add_argument('--target', required=True)
    dotnet.add_argument('--build', action='store_true')
    gradle = sub.add_parser('gradle')
    gradle.add_argument('--java', required=True)
    gradle.add_argument('--build', action='store_true')
    cargo = sub.add_parser('cargo')
    cargo.add_argument('--tool', required=True)
    cargo.add_argument('--build', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.kind == 'unittest':
            return _run([args.python, '-c', _UNITTEST_RUNNER, _relative(args.start)])
        if args.kind == 'pytest':
            artifacts = artifact_directory('pytest')
            report = artifacts / 'results.xml'
            code = _run([args.python, '-m', 'pytest', '--junitxml', str(report)])
            return code if code else _report_summary([report], parse_junit_report)
        if args.kind == 'script':
            return _run([args.tool, 'run', args.name])
        if args.kind == 'unity':
            artifacts = artifact_directory('unity')
            report = artifacts / 'results.xml'
            code = _run([args.editor, '-batchmode', '-runTests', '-projectPath', str(Path.cwd()),
                         '-testPlatform', args.platform, '-testResults', str(report),
                         '-logFile', str(artifacts / 'editor.log'), '-forgetProjectPath'])
            return code if code else _report_summary([report], parse_nunit_report)
        if args.kind == 'dotnet':
            target = _relative(args.target)
            if args.build:
                return _run([args.tool, 'build', target, '--nologo'])
            artifacts = artifact_directory('dotnet')
            code = _run([args.tool, 'test', target, '--nologo', '--logger', 'trx;LogFilePrefix=jarvis',
                         '--results-directory', str(artifacts)])
            return code if code else _report_summary(_reports(artifacts, '.trx'), parse_trx_report)
        if args.kind == 'gradle':
            wrapper = _relative('gradle/wrapper/gradle-wrapper.jar')
            if not Path(wrapper).is_file():
                raise CheckError('The tracked Gradle wrapper JAR is required')
            artifacts = artifact_directory('gradle') if not args.build else None
            old = {path: _signature(path) for path in _reports(Path.cwd(), '.xml', gradle=True)} if not args.build else {}
            code = _run([args.java, '-Xmx64m', '-Xms64m', '-Dorg.gradle.appname=gradlew', '-classpath', wrapper,
                         'org.gradle.wrapper.GradleWrapperMain', 'assembleDebug' if args.build else 'test',
                         '--no-daemon', '--rerun-tasks'])
            if args.build or code:
                return code
            fresh = []
            for path in _reports(Path.cwd(), '.xml', gradle=True):
                if old.get(path) == _signature(path):
                    continue
                destination = artifacts / f'{len(fresh):04d}-{path.name}'
                if path.stat().st_size > MAX_REPORT_BYTES:
                    raise CheckError('Gradle test report exceeds the size limit')
                shutil.copyfile(path, destination)
                fresh.append(destination)
            return _report_summary(fresh, parse_junit_report)
        if args.kind == 'cargo':
            return _run([args.tool, 'check', '--workspace', '--all-targets']) if args.build else _cargo(args.tool)
    except (CheckError, OSError) as exc:
        print(f'Jarvis check failed: {exc}', file=sys.stderr, flush=True)
        return 2
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
