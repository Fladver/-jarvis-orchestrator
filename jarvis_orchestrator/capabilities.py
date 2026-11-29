"""Explicit-only Codex catalog/quota discovery with a private bounded cache.

model/list is a reported catalog, possibly cached by Codex. It cannot prove
account entitlement, request success or prices. Default reads never contact an
account or start Codex; refresh sends metadata requests but no model turns.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

from . import __version__
from ._capability_probe import MAX_BYTES, sanitize_models, sanitize_rate_limits
from .integration import _json_write
from .process import ProcessError, run_process


_CATALOG_WARNING = "Codex model/list is a reported catalog and can be cached or bundled; model access and prices have not been verified."
_CONFIG_WARNING = "This app-server catalog uses normal Codex user configuration. Jarvis workers ignore config.toml; a custom provider catalog may not match worker defaults."
_CACHE_AGE = 24 * 3600
_REFRESH_FAILURES = {
    "launch_failed": "the metadata process could not be started or safely managed",
    "timeout": "the metadata deadline elapsed",
    "cancelled": "the operation was cancelled",
    "output_limit": "the metadata output exceeded its limit",
    "process_exit": "the metadata helper exited unsuccessfully",
    "request_declined": "Codex declined metadata initialization",
    "probe_failed": "the metadata server did not complete a valid exchange",
    "invalid_response": "the metadata result was invalid",
    "cache_write_failed": "the observation could not be saved",
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("ascii")).hexdigest()


def _unknown(warning):
    return {"models": None, "rate_limits": None, "observed_at": None, "cached": False, "stale": False,
            "source": "unknown", "access_verified": False, "prices_known": False,
            "configuration_scope": "codex-user-config", "worker_provider_match_verified": False,
            "warnings": [warning, _CATALOG_WARNING, _CONFIG_WARNING]}


def _context(command, environment):
    codex_home = environment.get("CODEX_HOME") or str(Path(environment.get("HOME") or Path.home()) / ".codex")
    return _digest({"command": command, "codex_home": os.path.abspath(os.path.expanduser(codex_home))})


def _load(path, context):
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if path.is_symlink() or path.stat().st_size > MAX_BYTES:
            raise ValueError("Unsafe capability cache")
        document = json.loads(path.read_text(encoding="utf-8"))
        data = document["data"]
        if document.get("version") != 1 or document.get("context") != context or document.get("digest") != _digest(data):
            raise ValueError("Capability cache changed context or contents")
        observed = data["observed_at"]
        if type(observed) not in {float, int} or not 0 <= observed <= 10**15 or not math.isfinite(observed):
            raise ValueError("Invalid observation time")
        models = None if data["models"] is None else sanitize_models(data["models"])
        rates = sanitize_rate_limits(data["rate_limits"])
        if not isinstance(data.get("warnings"), list) or any(not isinstance(x, str) or len(x) > 1000 for x in data["warnings"]):
            raise ValueError("Invalid cached warnings")
        return {"models": models, "rate_limits": rates, "observed_at": observed, "cached": True,
                "stale": time.time() - observed > _CACHE_AGE, "source": "codex-app-server",
                "access_verified": False, "prices_known": False, "configuration_scope": "codex-user-config",
                "worker_provider_match_verified": False, "warnings": list(data["warnings"])}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def get_capabilities(state_dir, refresh=False, *, codex_command=None, home=None, codex_home=None,
                     timeout=20.0, cancel=None) -> dict:
    """Read cached/unknown metadata, or explicitly refresh with a bounded probe.

    Explicit home and command parameters isolate tests and portable installs.
    Credentials remain entirely inside Codex; Jarvis never reads auth files.
    """
    if type(refresh) is not bool:
        raise ValueError("refresh must be boolean")
    if type(timeout) not in {int, float} or not 0 < timeout <= 120 or not math.isfinite(timeout):
        raise ValueError("Metadata timeout must be a finite number between zero and 120 seconds")
    command = [codex_command] if isinstance(codex_command, str) else list(codex_command or ["codex"])
    if not command or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command):
        raise ValueError("Codex command must be a nonempty argument list")
    environment = dict(os.environ)
    if home is not None:
        selected_home = str(Path(home).expanduser().resolve())
        environment.update(HOME=selected_home, USERPROFILE=selected_home)
        environment["CODEX_HOME"] = str(Path(codex_home).expanduser().resolve()) if codex_home else str(Path(selected_home) / ".codex")
    elif codex_home is not None:
        environment["CODEX_HOME"] = str(Path(codex_home).expanduser().resolve())
    # Context uses the supplied command even if it is temporarily unavailable,
    # allowing a read-only cache lookup without requiring PATH resolution.
    context = _context(command, environment)
    state = Path(state_dir).expanduser().resolve()
    cache = state / "capabilities.json"
    previous = _load(cache, context)
    if not refresh:
        if previous:
            if previous["stale"]:
                previous["warnings"].append("Cached metadata is older than 24 hours. Refresh explicitly for a newer observation.")
            return previous
        return _unknown("No verified cached observation is available. Use an explicit capabilities refresh to ask Codex for metadata.")
    executable = shutil.which(command[0])
    if not executable:
        result = previous or _unknown("Codex was not found; metadata remains unknown.")
        result["warnings"].append("Metadata refresh could not start: Codex is not on PATH.")
        result["refresh_succeeded"] = False
        result["refresh_error"] = {"code": "codex_not_found"}
        return result
    arguments = [os.path.abspath(executable), *command[1:]]
    failure = {"code": "launch_failed"}
    try:
        if os.name == "nt":
            from .windows_process import _resolve_argv
            arguments = _resolve_argv(arguments, environment, environment.get("HOME") or Path.home())
        request = json.dumps({"command": arguments, "timeout": timeout, "version": __version__})
        with tempfile.TemporaryDirectory(prefix="jarvis-capabilities-") as directory:
            process = run_process([sys.executable, str(Path(__file__).with_name("_capability_probe.py"))],
                                  cwd=directory, env=environment, log_dir=Path(directory) / "probe",
                                  timeout=timeout + 2, cancel=cancel, stdin_text=request, max_output_bytes=MAX_BYTES)
            # Only expose supervisor facts and allowlisted helper codes, never
            # Codex stderr, response text, command arguments or account details.
            failure.update(returncode=process.returncode, duration_seconds=round(process.duration, 3))
            if process.returncode or process.timed_out or process.cancelled or process.output_limit:
                failure["code"] = ("cancelled" if process.cancelled else "timeout" if process.timed_out
                                   else "output_limit" if process.output_limit else "process_exit")
                if failure["code"] == "process_exit":
                    try:
                        diagnostic = json.loads(process.stdout_tail)
                        code = diagnostic.get("error_code") if isinstance(diagnostic, dict) else None
                        if code in {"timeout", "request_declined", "probe_failed"}:
                            failure["code"] = code
                    except (ValueError, TypeError, RecursionError):
                        pass
                raise ValueError("Metadata probe did not finish")
            failure["code"] = "invalid_response"
            value = json.loads((Path(directory) / "probe" / "stdout.log").read_text(encoding="utf-8"))
            models = None if value["models"] is None else sanitize_models(value["models"])
            rates = sanitize_rate_limits(value["rate_limits"])
            warnings = value["warnings"] + [_CATALOG_WARNING, _CONFIG_WARNING]
            observed = time.time()
            data = {"models": models, "rate_limits": rates, "observed_at": observed, "warnings": warnings}
            failure["code"] = "cache_write_failed"
            _json_write(cache, {"version": 1, "context": context, "digest": _digest(data), "data": data})
        return {**data, "cached": False, "stale": False, "source": "codex-app-server",
                "access_verified": False, "prices_known": False, "refresh_succeeded": True,
                "configuration_scope": "codex-user-config", "worker_provider_match_verified": False}
    except (OSError, ValueError, KeyError, TypeError, RecursionError, ProcessError):
        result = previous or _unknown("Codex metadata is currently unavailable.")
        result["refresh_succeeded"] = False
        result["refresh_error"] = failure
        result["warnings"].append("Metadata refresh failed: " + _REFRESH_FAILURES[failure["code"]]
                                  + ". No model task or login was requested.")
        return result
