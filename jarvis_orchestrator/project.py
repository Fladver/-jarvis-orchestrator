"""Read-only project inspection and explicit, reviewable check suggestions.

Discovery reads tracked manifests and a bounded sample of test sources. It
never imports project modules, runs a package manager, executes build files or
downloads a toolchain. Availability means a local launcher is present, not that
dependencies, licenses or tests have already passed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys

from .context import _git_bytes, context_candidates, read_project_file, tracked_files
from . import git_workspace as git


_ADAPTER = str(Path(__file__).resolve().with_name('validation.py'))
MAX_TEST_SAMPLES = 32


def _tool(name):
    located = shutil.which(name)
    return str(Path(located).absolute()) if located else None


def _regular(root, relative):
    path = Path(root)
    for part in PurePosixPath(relative).parts:
        path /= part
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            return False
    return path.is_file()


def _read(root, path, warnings, *, required=False):
    record = read_project_file(root, path)
    if record is None or record['truncated']:
        if required:
            warnings.append(f'{path}: skipped unreadable, unsafe, binary or oversized manifest')
        return ''
    return record['bytes'].decode('utf-8', 'replace')


def _json(root, path, warnings):
    text = _read(root, path, warnings, required=True)
    if not text:
        return {}
    try:
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError('expected an object')
        return value
    except (ValueError, RecursionError):
        warnings.append(f'{path}: invalid JSON object; no commands inferred from it')
        return {}


def _check(identifier, label, kind, options, *, available=True, reason='', strength='tests', timeout=600):
    return {'id': identifier, 'label': label,
            'argv': [sys.executable, _ADAPTER, kind, *options],
            'timeout_seconds': timeout, 'available': bool(available), 'reason': reason,
            'strength': strength}


def _clean_repository(repository, budget=None):
    """Check state without listing every file in untracked generated folders."""
    budget = [16] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0:
        raise git.GitError('Submodule discovery limit reached')
    entries = _git_bytes(repository, ['ls-files', '-v', '--stage', '-z'])
    submodules = []
    for item in entries.split(b'\0'):
        if not item:
            continue
        try:
            metadata, filename = item.split(b'\t', 1)
            flag, mode, _object_id, stage = metadata.split(b' ')
        except ValueError as exc:
            raise git.GitError('Malformed project index inventory') from exc
        if flag == b'S' or flag.islower() or stage != b'0':
            return False
        if mode == b'160000':
            submodules.append(os.fsdecode(filename))
    if _git_bytes(repository, ['status', '--porcelain=v1', '--untracked-files=normal',
                               '--ignore-submodules=none', '-z'], max_bytes=262_144):
        return False
    for name in submodules:
        path = Path(repository['root']) / name
        if path.resolve() != path.absolute():
            return False
        if (path / '.git').exists():
            nested = git.inspect_repository(path, clean=False)
            if nested['root'] != str(path.resolve()) or not _clean_repository(nested, budget):
                return False
    return True


def _python(root):
    # Selecting a familiar local venv path does not execute its interpreter.
    # Its launcher may legitimately be a symlink to the base Python binary.
    names = ['.venv/Scripts/python.exe', 'venv/Scripts/python.exe'] if os.name == 'nt' else ['.venv/bin/python', 'venv/bin/python']
    for name in names:
        candidate = Path(root) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return sys.executable


def _pytest_installed(python):
    # Inspect files rather than importing pytest or running arbitrary venv code.
    binary = Path(python)
    prefix = Path(sys.prefix) if binary == Path(sys.executable) else binary.parent.parent
    candidates = [prefix / 'Lib/site-packages/pytest/__init__.py']
    libraries = prefix / 'lib'
    if libraries.is_dir():
        candidates.extend(libraries / name / 'site-packages/pytest/__init__.py'
                          for name in sorted(os.listdir(libraries))[:128] if name.startswith('python'))
        candidates.extend(libraries / name / 'dist-packages/pytest/__init__.py'
                          for name in sorted(os.listdir(libraries))[:128] if name.startswith('python'))
    return any(candidate.is_file() for candidate in candidates)


def _placeholder(script):
    if not isinstance(script, str) or not script.strip() or len(script) > 8192 or '\x00' in script:
        return True
    lowered = script.casefold().strip()
    if 'no test specified' in lowered or 'no tests specified' in lowered:
        return True
    pieces = re.split(r'\s*(?:&&|\|\||;)\s*', lowered)
    return all(re.fullmatch(r'(?:true|:|exit\s+0|echo\s+[^;&|]*|printf\s+[^;&|]*)', part.strip()) for part in pieces if part.strip())


def _unity_editor(version, explicit=None):
    if explicit is not None:
        if not isinstance(explicit, (str, os.PathLike)):
            raise ValueError('unity_editor must be an executable path')
        path = Path(explicit).expanduser().absolute()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    configured = os.environ.get('UNITY_EDITOR_PATH')
    if configured:
        return _unity_editor(version, configured)
    located = _tool('Unity') or _tool('unity')
    if located:
        return located
    if not version or not re.fullmatch(r'[0-9]{4}\.[0-9]+\.[0-9]+[abfp][0-9]+(?:c[0-9]+)?', version):
        return None
    candidates = [Path('/Applications/Unity/Hub/Editor') / version / 'Unity.app/Contents/MacOS/Unity',
                  Path.home() / 'Unity/Hub/Editor' / version / 'Editor/Unity']
    if os.name == 'nt':
        candidates.insert(0, Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Unity/Hub/Editor' / version / 'Editor/Unity.exe')
    return next((str(path) for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)


def inspect_project(repo, *, unity_editor=None):
    repository, paths, omitted = tracked_files(repo)
    root, known = repository['root'], set(paths)
    warnings, checks, technologies = [], [], []
    try:
        clean = _clean_repository(repository)
    except git.GitError:
        clean = False
    if not clean:
        warnings.append('Checkout is not verified clean: changes, submodules, hidden index state or discovery limits need attention; discovery preserved all files and execution requires a clean committed base')
    if omitted:
        warnings.append(f'{omitted} generated, credential-like or unsupported paths omitted from discovery')

    python_files = [path for path in paths if path.endswith('.py')]
    if python_files or known & {'pyproject.toml', 'setup.cfg', 'setup.py', 'requirements.txt'}:
        technologies.append('Python')
        manifests = [path for path in ('pyproject.toml', 'setup.cfg', 'pytest.ini', 'tox.ini', 'requirements.txt',
                                       'requirements-dev.txt', 'requirements-test.txt') if path in known]
        manifest_text = '\n'.join(_read(root, path, warnings, required=True) for path in manifests)
        tests = [path for path in python_files if PurePosixPath(path).name.startswith('test') or PurePosixPath(path).name.endswith('_test.py')]
        samples = [_read(root, path, warnings) for path in tests[:MAX_TEST_SAMPLES]]
        pytest = ('pytest.ini' in known or bool(re.search(r'\bpytest\b', manifest_text))
                  or any(re.search(r'^\s*(?:import pytest\b|from pytest\b)', text, re.MULTILINE) for text in samples))
        unittest = any(re.search(r'\b(?:unittest|TestCase)\b', text) for text in samples)
        python = _python(root)
        if pytest:
            installed = _pytest_installed(python)
            checks.append(_check('python-pytest', 'Python tests (pytest)', 'pytest', ['--python', python],
                                 available=installed,
                                 reason='pytest configuration or imports found; zero collected tests fail' if installed else
                                 'pytest was declared but not located in the selected Python environment; install the project test dependencies'))
        elif unittest:
            start = 'tests' if any(path.startswith('tests/') for path in tests) else 'test' if any(path.startswith('test/') for path in tests) else '.'
            checks.append(_check('python-unittest', 'Python tests (unittest)', 'unittest', ['--python', python, '--start', start],
                                 reason='unittest test sources found; zero tests and all-skipped runs fail'))
        else:
            warnings.append('Python detected without a supported test runner; no passing placeholder check was created')
        if len(tests) > MAX_TEST_SAMPLES:
            warnings.append(f'Python test discovery inspected {MAX_TEST_SAMPLES} source samples; all configured tests execute at validation time')

    if 'package.json' in known:
        technologies.append('JavaScript/TypeScript' if any(path.endswith(('.ts', '.tsx')) for path in paths) or 'tsconfig.json' in known else 'JavaScript')
        package = _json(root, 'package.json', warnings)
        configured = package.get('packageManager', '')
        manager = configured.split('@', 1)[0] if isinstance(configured, str) else ''
        lock_managers = [name for filename, name in [('pnpm-lock.yaml', 'pnpm'), ('yarn.lock', 'yarn'), ('package-lock.json', 'npm')]
                         if filename in known]
        if manager not in {'npm', 'pnpm', 'yarn'}:
            if manager:
                warnings.append(f'Unsupported package manager {manager[:80]}; no package-script command was inferred')
            manager = lock_managers[0] if len(set(lock_managers)) == 1 else 'npm' if not manager and not lock_managers else None
        if len(set(lock_managers)) > 1:
            warnings.append('Multiple package-manager lockfiles found; confirm the selected toolchain before running checks')
        tool = _tool(manager) if manager else None
        scripts = package.get('scripts', {})
        if not isinstance(scripts, dict):
            warnings.append('package.json scripts must be an object; no package-script commands inferred')
            scripts = {}
        for name, label, strength in [('test', 'JavaScript tests', 'tests'), ('typecheck', 'TypeScript type check', 'static'),
                                       ('lint', 'JavaScript lint', 'static'), ('build', 'JavaScript build', 'build')]:
            if name not in scripts:
                continue
            script = scripts[name]
            if _placeholder(script):
                warnings.append(f'package.json script {name!r} is empty or a placeholder; it cannot verify a change')
                continue
            watches = bool(re.search(r'--watch(?:All)?(?:\s|$|=(?:true|1)(?:\s|$))', script))
            available = tool is not None and not watches
            reason = ('Script requests watch mode; provide a finite CI check before selecting it' if watches else
                      f'{manager or "Package manager"} is not installed or could not be selected' if tool is None else
                      f'Runs the project-provided {manager} script with CI=true; dependencies must already be installed')
            checks.append(_check(f'javascript-{name}', label, 'script', ['--tool', tool or manager or 'npm', '--name', name],
                                 available=available, reason=reason, strength=strength))

    if 'Cargo.toml' in known and _read(root, 'Cargo.toml', warnings, required=True):
        technologies.append('Rust')
        tool = _tool('cargo')
        sources = [path for path in paths if path.endswith('.rs')]
        samples = [_read(root, path, warnings) for path in sources[:MAX_TEST_SAMPLES]]
        has_tests = any(re.search(r'#\s*\[\s*(?:test|(?:tokio|async_std)::test)\s*\]', text) for text in samples)
        has_tests = has_tests or any('tests' in PurePosixPath(path).parts[:-1] for path in sources)
        if has_tests:
            checks.append(_check('rust-tests', 'Rust workspace tests', 'cargo', ['--tool', tool or 'cargo'], available=tool is not None,
                                 reason='Cargo test sources found; a positive executed test count is required' if tool else 'Cargo is not installed'))
        checks.append(_check('rust-check', 'Rust workspace compilation', 'cargo', ['--tool', tool or 'cargo', '--build'],
                             available=tool is not None, reason='Type-checks all workspace targets; this is not a test run' if tool else 'Cargo is not installed', strength='build'))

    is_unity = ('ProjectSettings/ProjectVersion.txt' in known
                and _regular(root, 'ProjectSettings/ProjectVersion.txt')
                and any(path.startswith('Assets/') for path in paths))
    if is_unity:
        technologies.append('Unity/C#')
        version_text = _read(root, 'ProjectSettings/ProjectVersion.txt', warnings, required=True)
        match = re.search(r'^m_EditorVersion:\s*(\S+)', version_text, re.MULTILINE)
        version = match.group(1) if match else None
        editor = _unity_editor(version, unity_editor)
        packages = _json(root, 'Packages/manifest.json', warnings) if 'Packages/manifest.json' in known else {}
        dependencies = packages.get('dependencies', {})
        framework = isinstance(dependencies, dict) and 'com.unity.test-framework' in dependencies
        framework = framework or any('TestAssemblies' in _read(root, path, warnings)
                                     for path in [p for p in paths if p.endswith('.asmdef')][:MAX_TEST_SAMPLES])
        for platform in ('EditMode', 'PlayMode'):
            missing = []
            if not editor:
                missing.append(f'Unity Editor {version or "for this project"} was not found; set UNITY_EDITOR_PATH or choose the editor during setup')
            if not framework:
                missing.append('Unity Test Framework dependency or a test assembly was not detected')
            checks.append(_check(f'unity-{platform.lower()}', f'Unity {platform} tests', 'unity',
                                 ['--editor', editor or 'Unity', '--platform', platform], available=bool(editor and framework),
                                 reason='; '.join(missing) if missing else 'NUnit XML must contain executed passing tests; editor exit status alone is insufficient', timeout=1200))
        warnings.append('Unity license activation, project imports and graphics requirements are checked only when the selected Editor runs')

    dotnet_projects = [path for path in paths if path.endswith(('.csproj', '.fsproj', '.vbproj'))]
    solutions = [path for path in paths if path.endswith(('.sln', '.slnx')) and len(PurePosixPath(path).parts) <= 3]
    if (dotnet_projects or solutions) and not is_unity:
        technologies.append('.NET')
        tool = _tool('dotnet')
        test_projects = [path for path in dotnet_projects[:32] if re.search(r'Microsoft\.NET\.Test\.Sdk|<IsTestProject>\s*true\s*</IsTestProject>',
                                                                         _read(root, path, warnings), re.IGNORECASE)]
        selected = sorted(solutions, key=lambda path: (len(PurePosixPath(path).parts), path))[:1] if solutions else test_projects[:8]
        if test_projects:
            for index, target in enumerate(selected):
                identifier = 'dotnet-tests' if len(selected) == 1 else f'dotnet-tests-{index + 1}'
                checks.append(_check(identifier, f'.NET tests ({target})', 'dotnet', ['--tool', tool or 'dotnet', '--target', target],
                                     available=tool is not None, reason='All produced TRX reports must contain passing executed tests' if tool else '.NET SDK is not installed'))
        build_target = selected[:1] or dotnet_projects[:1] or solutions[:1]
        if build_target:
            checks.append(_check('dotnet-build', '.NET build', 'dotnet', ['--tool', tool or 'dotnet', '--target', build_target[0], '--build'],
                                 available=tool is not None, reason='Compiles the selected solution/project; this is not a test run' if tool else '.NET SDK is not installed', strength='build'))
        if len(solutions) > 1 or len(test_projects) > 8 or len(dotnet_projects) > 32:
            warnings.append('.NET discovery selected a bounded subset; confirm the displayed solution/test projects during setup')

    gradle_files = [path for path in paths if PurePosixPath(path).name in {'build.gradle', 'build.gradle.kts', 'settings.gradle', 'settings.gradle.kts'}
                    and _regular(root, path)]
    if gradle_files:
        technologies.append('Gradle')
        text = '\n'.join(_read(root, path, warnings) for path in gradle_files[:32])
        android = ('com.android.' in text or 'libs.plugins.android' in text
                   or any(PurePosixPath(path).name == 'AndroidManifest.xml' for path in paths))
        if android:
            technologies.append('Android')
        java = _tool('java')
        wrapper = all(path in known and _regular(root, path) for path in ('gradle/wrapper/gradle-wrapper.jar', 'gradle/wrapper/gradle-wrapper.properties'))
        available = bool(java and wrapper)
        reason = ('A tracked Gradle wrapper JAR and properties are required' if not wrapper else
                  'Java is not installed' if not java else
                  'Runs the Gradle wrapper through Java; fresh JUnit XML with executed tests is required')
        checks.append(_check('gradle-tests', 'Gradle local unit tests', 'gradle', ['--java', java or 'java'],
                             available=available, reason=reason, timeout=900))
        if android:
            checks.append(_check('android-build', 'Android debug build', 'gradle', ['--java', java or 'java', '--build'],
                                 available=available, reason=reason if not available else 'Runs assembleDebug; Android SDK and project dependencies must already be installed', strength='build', timeout=1200))
            warnings.append('Android local unit tests and builds do not replace device/emulator instrumentation tests')

    if not checks:
        warnings.append('No supported executable checks were found; configure a real project check before execution')
    elif not any(check['available'] for check in checks):
        warnings.append('Discovered checks require unavailable toolchains or dependencies; execution is not ready')
    docs = context_candidates(paths)
    return {'repository': repository, 'technologies': technologies, 'suggested_checks': checks,
            'context_files': docs[:128], 'working_tree_clean': clean,
            'ready': clean and any(check['available'] for check in checks),
            'warnings': warnings}
