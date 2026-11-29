"""Strict, side-effect-free validation of operator-approved workflow definitions.

No value is evaluated as a shell command. Command arrays in a definition are
still trusted executable code: validating their shape is not an OS sandbox.
The caller must establish approval/provenance before executing a definition.
"""

from __future__ import annotations

import math
import re
from collections import deque
from typing import Any


class ValidationError(ValueError):
    """A workflow definition violates the versioned input contract."""


IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}", re.ASCII)
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
MAX_TASKS = 256
MAX_ROLES = 64
MAX_CHECKS = 64
MAX_ARGV_ITEMS = 256
MAX_ARGV_CHARS = 262_144
FINAL_REPAIR_TASK_ID = "jarvis-final-repair"

DEFAULT_LIMITS = {
    "max_concurrency": 2,
    "max_attempts": 8,
    "run_timeout_seconds": 1800,
    "worker_timeout_seconds": 600,
    "max_total_tokens": 100_000,
    "estimated_tokens_per_attempt": 10_000,
    "max_output_bytes": 8_388_608,
    "max_prompt_chars": 60_000,
}

DEFAULT_ROLES = {
    "implementer": {"model": None, "reasoning_effort": "medium"},
    "reviewer": {"model": None, "reasoning_effort": "high"},
    "researcher": {"model": None, "reasoning_effort": "low"},
}


def _object(value: Any, path: str, fields: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{path} must be an object")
    if any(not isinstance(key, str) for key in value):
        raise ValidationError(f"{path} must have string keys")
    if fields is not None:
        unknown = sorted(set(value) - fields)
        if unknown:
            raise ValidationError(f"{path} has unknown fields: {', '.join(unknown)}")
    return value


def _required(mapping: dict[str, Any], key: str, path: str) -> Any:
    if key not in mapping:
        raise ValidationError(f"{path}.{key} is required")
    return mapping[key]


def _identifier(value: Any, path: str) -> str:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise ValidationError(f"{path} must match [a-z][a-z0-9_-]{{0,63}}")
    return value


def _boolean(value: Any, path: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{path} must be a boolean")
    return value


def _integer(value: Any, path: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f"{path} must be an integer from {minimum} to {maximum}")
    return value


def _timeout(value: Any, path: str) -> int | float:
    # Genuine JSON numeric types only; bool is a subclass of int in Python.
    # Check bounds before math.isfinite so arbitrarily large ints cannot cause
    # an OverflowError during conversion to double.
    if type(value) not in (int, float) or not 0 < value <= 604_800:
        raise ValidationError(f"{path} must be a finite number greater than 0 and at most 604800")
    if not math.isfinite(value):
        raise ValidationError(f"{path} must be finite")
    return value


def _list(value: Any, path: str, minimum: int, maximum: int) -> list[Any]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValidationError(f"{path} must be an array containing {minimum} to {maximum} items")
    return value


def _valid_text(value: Any) -> bool:
    # JSON permits escaped lone surrogates syntactically, but they cannot be
    # stored in SQLite text or passed as UTF-8 process input/argv.
    return isinstance(value, str) and not any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _argv(value: Any, path: str) -> list[str]:
    args = _list(value, path, 1, MAX_ARGV_ITEMS)
    if any(not _valid_text(arg) or "\x00" in arg for arg in args):
        raise ValidationError(f"{path} must contain valid Unicode strings without NUL characters")
    if not args[0].strip() or args[0].startswith("-"):
        raise ValidationError(f"{path}[0] must name an executable, not a flag")
    if sum(len(arg) for arg in args) > MAX_ARGV_CHARS:
        raise ValidationError(f"{path} exceeds the {MAX_ARGV_CHARS}-character argument limit")
    # Empty subsequent arguments are meaningful to some programs and remain
    # valid. Shell-looking text is kept literal inside the argv array.
    return list(args)


def _checks(value: Any, path: str, required: bool = False) -> list[dict[str, Any]]:
    checks = _list(value, path, 1 if required else 0, MAX_CHECKS)
    result = []
    for index, raw in enumerate(checks):
        where = f"{path}[{index}]"
        check = _object(raw, where, {"argv", "timeout_seconds"})
        result.append({
            "argv": _argv(_required(check, "argv", where), f"{where}.argv"),
            "timeout_seconds": _timeout(check.get("timeout_seconds", 300), f"{where}.timeout_seconds"),
        })
    return result


def _roles(value: Any) -> dict[str, dict[str, Any]]:
    raw = _object(value, "roles")
    if len(raw) > MAX_ROLES:
        raise ValidationError(f"roles may contain at most {MAX_ROLES} entries")
    result = {name: dict(role) for name, role in DEFAULT_ROLES.items()}
    for name, incoming in raw.items():
        _identifier(name, f"roles.{name}")
        where = f"roles.{name}"
        role = _object(incoming, where, {"model", "reasoning_effort"})
        default = result.get(name, {"model": None, "reasoning_effort": "medium"})
        model = role.get("model", default["model"])
        if model is not None and (
            not _valid_text(model) or not model.strip() or model != model.strip()
            or len(model) > 256 or any(char in model for char in ("\x00", "\n", "\r"))
        ):
            raise ValidationError(f"{where}.model must be null or a nonempty model identifier without surrounding whitespace")
        effort = role.get("reasoning_effort", default["reasoning_effort"])
        if not isinstance(effort, str) or effort not in REASONING_EFFORTS:
            raise ValidationError(f"{where}.reasoning_effort must be one of {', '.join(sorted(REASONING_EFFORTS))}")
        result[name] = {"model": model, "reasoning_effort": effort}
    if len(result) > MAX_ROLES:
        raise ValidationError(f"roles including built-in defaults may contain at most {MAX_ROLES} entries")
    return result


def _validate_graph(tasks: list[dict[str, Any]]) -> None:
    ids = {task["id"] for task in tasks}
    incoming = {}
    dependents: dict[str, list[str]] = {name: [] for name in ids}
    for task in tasks:
        name = task["id"]
        deps = task["depends_on"]
        if name in deps:
            raise ValidationError(f"tasks.{name}.depends_on cannot contain itself")
        missing = sorted(set(deps) - ids)
        if missing:
            raise ValidationError(f"tasks.{name}.depends_on references unknown tasks: {', '.join(missing)}")
        incoming[name] = len(deps)
        for dep in deps:
            dependents[dep].append(name)
    ready = deque(task["id"] for task in tasks if incoming[task["id"]] == 0)
    visited = 0
    while ready:
        name = ready.popleft()
        visited += 1
        for child in dependents[name]:
            incoming[child] -= 1
            if incoming[child] == 0:
                ready.append(child)
    if visited != len(tasks):
        unresolved = sorted(name for name, count in incoming.items() if count)
        raise ValidationError("tasks contain a dependency cycle; unresolved tasks: " + ", ".join(unresolved))


def normalize_definition(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and return a detached, fully populated version-1 definition.

    Only trusted callers should authorize execution. In particular, arbitrary
    executable argv is not made safe by passing this structural validator.
    All errors are ValidationError, and validation never mutates its input.
    """
    definition = _object(raw, "definition", {
        "version", "name", "policy", "limits", "backend", "roles", "tasks", "checks", "repair",
    })
    _integer(definition.get("version", 1), "version", 1, 1)
    name = _identifier(_required(definition, "name", "definition"), "name")
    policy = _object(definition.get("policy", {}), "policy", {"sandbox", "inherit_auth_env"})
    sandbox = policy.get("sandbox", "read-only")
    if not isinstance(sandbox, str) or sandbox not in {"read-only", "workspace-write"}:
        raise ValidationError("policy.sandbox must be read-only or workspace-write")
    normalized_policy = {
        "sandbox": sandbox,
        "inherit_auth_env": _boolean(policy.get("inherit_auth_env", False), "policy.inherit_auth_env"),
    }

    raw_limits = _object(definition.get("limits", {}), "limits", set(DEFAULT_LIMITS))
    limits = {}
    bounds = {
        "max_concurrency": (1, 64),
        "max_attempts": (1, 10_000),
        "max_total_tokens": (1, 1_000_000_000),
        "estimated_tokens_per_attempt": (1, 1_000_000_000),
        "max_output_bytes": (1, 134_217_728),
        "max_prompt_chars": (1, 1_000_000),
    }
    for key, default in DEFAULT_LIMITS.items():
        value = raw_limits.get(key, default)
        limits[key] = (_timeout(value, f"limits.{key}") if key.endswith("_seconds")
                       else _integer(value, f"limits.{key}", *bounds[key]))

    raw_backend = _object(definition.get("backend", {}), "backend", {"kind", "argv"})
    kind = raw_backend.get("kind", "codex")
    if not isinstance(kind, str) or kind not in {"codex", "command"}:
        raise ValidationError("backend.kind must be codex or command")
    if kind == "command":
        # No silently ignored executable setting. [] is accepted so normalized
        # definitions are valid inputs to this function after persistence.
        if "argv" in raw_backend and raw_backend["argv"] != []:
            raise ValidationError("backend.argv must be omitted or [] for command backend; set task.command")
        backend = {"kind": "command", "argv": []}
    else:
        backend = {"kind": "codex", "argv": _argv(raw_backend.get("argv", ["codex"]), "backend.argv")}

    roles = _roles(definition.get("roles", {}))
    raw_repair = _object(definition.get("repair", {}), "repair", {"max_attempts", "role", "command"})
    repair_attempts = _integer(raw_repair.get("max_attempts", 0), "repair.max_attempts", 0, 5)
    repair_role = _identifier(raw_repair.get("role", "implementer"), "repair.role")
    if repair_role not in roles:
        raise ValidationError("repair.role references an unknown role")
    repair_command = raw_repair.get("command")
    if repair_command is not None:
        repair_command = _argv(repair_command, "repair.command")
        if kind != "command":
            raise ValidationError("repair.command is only supported by the command backend")
    if repair_attempts and sandbox != "workspace-write":
        raise ValidationError("repair.max_attempts greater than zero requires policy.sandbox=workspace-write")
    if repair_attempts and kind == "command" and repair_command is None:
        raise ValidationError("repair.command is required for command backend when repair.max_attempts is greater than zero")
    repair = {"max_attempts": repair_attempts, "role": repair_role, "command": repair_command}
    tasks = []
    seen = set()
    for index, incoming in enumerate(_list(_required(definition, "tasks", "definition"), "tasks", 1, MAX_TASKS)):
        where = f"tasks[{index}]"
        task = _object(incoming, where, {
            "id", "prompt", "depends_on", "role", "write", "max_attempts", "command", "checks",
        })
        task_id = _identifier(_required(task, "id", where), f"{where}.id")
        if task_id == FINAL_REPAIR_TASK_ID:
            raise ValidationError(f"{where}.id is reserved for the internal final repair task")
        if task_id in seen:
            raise ValidationError(f"{where}.id duplicates another task id")
        seen.add(task_id)
        prompt = task.get("prompt", "")
        if not _valid_text(prompt) or "\x00" in prompt or len(prompt) > limits["max_prompt_chars"]:
            raise ValidationError(f"{where}.prompt must be valid Unicode text without NUL within limits.max_prompt_chars")
        if kind == "codex" and not prompt.strip():
            raise ValidationError(f"{where}.prompt must be nonempty for the codex backend")
        depends = [_identifier(dep, f"{where}.depends_on[{j}]") for j, dep in enumerate(
            _list(task.get("depends_on", []), f"{where}.depends_on", 0, MAX_TASKS)
        )]
        if len(depends) != len(set(depends)):
            raise ValidationError(f"{where}.depends_on contains duplicates")
        role = _identifier(task.get("role", "implementer"), f"{where}.role")
        if role not in roles:
            raise ValidationError(f"{where}.role references an unknown role")
        write = _boolean(task.get("write", False), f"{where}.write")
        if write and sandbox != "workspace-write":
            raise ValidationError(f"{where}.write requires policy.sandbox=workspace-write")
        command = task.get("command")
        if kind == "command":
            command = _argv(command, f"{where}.command")
        elif command is not None:
            raise ValidationError(f"{where}.command is only supported by the command backend")
        tasks.append({
            "id": task_id,
            "prompt": prompt,
            "depends_on": depends,
            "role": role,
            "write": write,
            "max_attempts": _integer(task.get("max_attempts", 2), f"{where}.max_attempts", 1, 100),
            "command": command,
            "checks": _checks(task.get("checks", []), f"{where}.checks"),
        })
    _validate_graph(tasks)
    return {
        "version": 1, "name": name, "policy": normalized_policy, "limits": limits,
        "backend": backend, "roles": roles, "tasks": tasks,
        "checks": _checks(_required(definition, "checks", "definition"), "checks", required=True),
        "repair": repair,
    }
