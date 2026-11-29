"""Private bounded stdio client; always launched inside run_process ownership.

Only initialize, initialized, model/list and account/rateLimits/read are sent.
No thread, turn, login, command, approval or configuration request is available.
The parent owns this process and all its descendants, including Codex.
"""
from __future__ import annotations

import json
import math
import queue
import subprocess
import sys
import threading
import time


MAX_BYTES = 1024 * 1024
MAX_MODELS = 512
MAX_PAGES = 16


def _text(value, maximum=200):
    return isinstance(value, str) and 0 < len(value) <= maximum and not any(
        ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in value)


def sanitize_models(models):
    """Return the reported routing metadata, excluding arbitrary server fields."""
    if not isinstance(models, list) or len(models) > MAX_MODELS:
        raise ValueError("Invalid bounded model catalog")
    result, seen = [], set()
    for raw in models:
        if not isinstance(raw, dict) or not _text(raw.get("model") or raw.get("id")):
            raise ValueError("Invalid model identifier")
        identifier = raw.get("model") or raw["id"]
        if identifier in seen:
            raise ValueError("Duplicate model identifier")
        seen.add(identifier)
        item = {"model": identifier, "id": identifier}
        if "id" in raw and _text(raw["id"]):
            item["id"] = raw["id"]
        for name in ("displayName", "defaultReasoningEffort"):
            if name in raw:
                if not _text(raw[name]):
                    raise ValueError("Invalid model metadata")
                item[name] = raw[name]
        for name in ("isDefault", "hidden"):
            if name in raw:
                if type(raw[name]) is not bool:
                    raise ValueError("Invalid model flag")
                item[name] = raw[name]
        if "supportedReasoningEfforts" in raw:
            efforts = raw["supportedReasoningEfforts"]
            if not isinstance(efforts, list) or len(efforts) > 32:
                raise ValueError("Invalid model reasoning efforts")
            item["supportedReasoningEfforts"] = []
            for effort in efforts:
                value = effort.get("reasoningEffort") if isinstance(effort, dict) else effort
                if not _text(value, 40):
                    raise ValueError("Invalid reasoning effort")
                item["supportedReasoningEfforts"].append({"reasoningEffort": value})
        result.append(item)
    return result


def _number(value, *, integer=False):
    return (type(value) in ({int} if integer else {int, float})
            and 0 <= value <= 10**15 and math.isfinite(value))


def _bucket(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Invalid rate-limit bucket")
    result = {}
    for name in ("limitId", "limitName", "planType", "rateLimitReachedType"):
        if name in raw:
            if raw[name] is not None and not _text(raw[name], 200):
                raise ValueError("Invalid rate-limit metadata")
            result[name] = raw[name]
    for name in ("primary", "secondary"):
        if name not in raw:
            continue
        window = raw[name]
        if window is None:
            result[name] = None
            continue
        if not isinstance(window, dict):
            raise ValueError("Invalid rate-limit window")
        result[name] = {}
        for field in ("usedPercent", "windowDurationMins", "resetsAt"):
            if field in window:
                value = window[field]
                if value is not None and not _number(value, integer=field != "usedPercent"):
                    raise ValueError("Invalid rate-limit observation")
                result[name][field] = value
    if isinstance(raw.get("credits"), dict):
        credits = {}
        for name in ("hasCredits", "unlimited"):
            if name in raw["credits"] and type(raw["credits"][name]) is bool:
                credits[name] = raw["credits"][name]
        balance = raw["credits"].get("balance")
        if balance is None or _text(balance, 80):
            credits["balance"] = balance
        result["credits"] = credits
    return result


def sanitize_rate_limits(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Invalid rate-limit response")
    result = {}
    if "rateLimits" in value:
        result["rateLimits"] = _bucket(value["rateLimits"])
    if "rateLimitsByLimitId" in value:
        buckets = value["rateLimitsByLimitId"]
        if buckets is None:
            result["rateLimitsByLimitId"] = None
        elif isinstance(buckets, dict) and len(buckets) <= 64 and all(_text(name, 200) for name in buckets):
            result["rateLimitsByLimitId"] = {name: _bucket(bucket) for name, bucket in buckets.items()}
        else:
            raise ValueError("Invalid rate-limit buckets")
    reset = value.get("rateLimitResetCredits")
    if isinstance(reset, dict) and _number(reset.get("availableCount"), integer=True):
        result["rateLimitResetCredits"] = {"availableCount": reset["availableCount"]}
    return result if any(entry for entry in result.values()) else None


class RPCFailure(ValueError):
    def __init__(self, code):
        self.code = code if type(code) is int else None
        super().__init__("Codex metadata request was declined")


def _decode(line):
    def unique(pairs):
        value = {}
        for key, entry in pairs:
            if key in value:
                raise ValueError("Duplicate JSON key")
            value[key] = entry
        return value

    def invalid(_):
        raise ValueError("Nonfinite JSON value")

    return json.loads(line, object_pairs_hook=unique, parse_constant=invalid)


def probe(command, timeout, version):
    if (not isinstance(command, list) or not command
            or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command)):
        raise ValueError("Invalid metadata command")
    if not _number(timeout) or not 0 < timeout <= 120:
        raise ValueError("Invalid metadata deadline")
    child = subprocess.Popen([*command, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0)
    messages = queue.Queue(maxsize=32)
    fault = threading.Event()
    deadline = time.monotonic() + timeout
    observed_bytes = 0
    byte_lock = threading.Lock()

    def account(size):
        nonlocal observed_bytes
        with byte_lock:
            observed_bytes += size
            if observed_bytes > MAX_BYTES:
                fault.set()

    def read_stdout():
        try:
            while not fault.is_set():
                line = child.stdout.readline(MAX_BYTES + 1)
                if not line:
                    messages.put_nowait(None)
                    return
                account(len(line))
                if len(line) > MAX_BYTES:
                    fault.set()
                    return
                messages.put_nowait(line)
        except (OSError, ValueError, queue.Full):
            fault.set()

    def discard_stderr():
        try:
            while not fault.is_set():
                chunk = child.stderr.read(8192)
                if not chunk:
                    return
                account(len(chunk))
        except (OSError, ValueError):
            fault.set()

    for function in (read_stdout, discard_stderr):
        threading.Thread(target=function, daemon=True).start()

    def send(value):
        if fault.is_set():
            raise ValueError("Metadata output exceeded its budget")
        child.stdin.write((json.dumps(value, ensure_ascii=True) + "\n").encode("utf-8"))
        child.stdin.flush()

    def request(identifier, method, params=None):
        value = {"id": identifier, "method": method}
        if params is not None:
            value["params"] = params
        send(value)
        while True:
            if fault.is_set():
                raise ValueError("Metadata output exceeded its budget")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Metadata request timed out")
            try:
                line = messages.get(timeout=min(remaining, 0.05))
            except queue.Empty:
                continue
            if line is None:
                raise ValueError("Metadata server closed the connection")
            message = _decode(line.decode("utf-8"))
            if not isinstance(message, dict):
                raise ValueError("Invalid metadata response")
            if "method" in message:
                # Never answer any unsolicited request or grant an approval.
                if "id" in message:
                    raise ValueError("Unexpected request from metadata server")
                continue
            if message.get("id") != identifier:
                raise ValueError("Metadata response identifier mismatch")
            if "error" in message:
                error = message["error"]
                raise RPCFailure(error.get("code") if isinstance(error, dict) else None)
            if not isinstance(message.get("result"), dict):
                raise ValueError("Invalid metadata result")
            return message["result"]

    result = {"models": None, "rate_limits": None, "warnings": []}
    try:
        request(1, "initialize", {"clientInfo": {"name": "jarvis_orchestrator", "title": "Jarvis Orchestrator", "version": version},
                                  "capabilities": {"experimentalApi": False, "explicitGatewayOauth": True}})
        send({"method": "initialized"})
        try:
            models, cursors, cursor = [], set(), None
            for page in range(MAX_PAGES):
                params = {"limit": 100, "includeHidden": False}
                if cursor is not None:
                    params["cursor"] = cursor
                response = request(2 + page, "model/list", params)
                data = response.get("data")
                if not isinstance(data, list) or len(models) + len(data) > MAX_MODELS:
                    raise ValueError("Invalid bounded model catalog")
                models.extend(data)
                cursor = response.get("nextCursor")
                if cursor is None:
                    break
                if not _text(cursor, 2000) or cursor in cursors:
                    raise ValueError("Invalid or repeated model pagination cursor")
                cursors.add(cursor)
            else:
                raise ValueError("Model catalog exceeded the pagination budget")
            result["models"] = sanitize_models(models)
        except RPCFailure:
            result["warnings"].append("Codex did not provide its model catalog; model capabilities remain unknown.")
        try:
            result["rate_limits"] = sanitize_rate_limits(request(100, "account/rateLimits/read"))
            if result["rate_limits"] is None:
                result["warnings"].append("Codex returned no rate-limit data; account quota remains unknown.")
        except RPCFailure:
            result["warnings"].append("Codex did not provide account rate limits; account quota remains unknown.")
        return result
    finally:
        # The outer managed process runner also cleans every descendant when
        # this helper exits or times out. These short waits do not own recovery.
        try:
            child.stdin.close()
        except OSError:
            pass
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=0.3)


def main():
    try:
        encoded = sys.stdin.buffer.read(65537)
        if len(encoded) > 65536:
            raise ValueError("Probe configuration is too large")
        configuration = _decode(encoded)
        result = probe(configuration["command"], configuration["timeout"], configuration["version"])
        payload = json.dumps(result, ensure_ascii=True, allow_nan=False)
        if len(payload.encode("ascii")) > MAX_BYTES:
            raise ValueError("Metadata result exceeded its budget")
        print(payload)
        return 0
    except (OSError, ValueError, KeyError, TypeError, TimeoutError, RecursionError, subprocess.SubprocessError) as error:
        # Never echo Codex error text, notifications, stderr or credentials.
        error_code = ("timeout" if isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
                      else "request_declined" if isinstance(error, RPCFailure) else "probe_failed")
        print(json.dumps({"models": None, "rate_limits": None,
                          "error_code": error_code,
                          "warnings": ["Codex metadata refresh failed or exceeded its limits. Run codex --version and retry the explicit refresh."]}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
