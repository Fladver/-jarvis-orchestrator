from __future__ import annotations

import copy
import json
import math
import unittest

from jarvis_orchestrator.models import DEFAULT_LIMITS, ValidationError, normalize_definition


def definition():
    return {
        "name": "example",
        "tasks": [{"id": "inspect", "prompt": "Inspect the project and report the cause."}],
        "checks": [{"argv": ["python", "-m", "unittest"]}],
    }


class DefinitionTests(unittest.TestCase):
    def test_defaults_preserve_permission_boundary_and_role_effort(self):
        normalized = normalize_definition(definition())
        self.assertEqual(normalized["version"], 1)
        self.assertEqual(normalized["policy"], {"sandbox": "read-only", "inherit_auth_env": False})
        self.assertFalse(normalized["tasks"][0]["write"])
        self.assertEqual(normalized["limits"], DEFAULT_LIMITS)
        self.assertEqual(normalized["backend"], {"kind": "codex", "argv": ["codex"]})
        self.assertEqual(normalized["roles"]["reviewer"]["reasoning_effort"], "high")
        self.assertEqual(normalized["roles"]["researcher"]["reasoning_effort"], "low")
        self.assertEqual(normalized["checks"][0]["timeout_seconds"], 300)
        self.assertEqual(normalized["repair"], {"max_attempts": 0, "role": "implementer", "command": None})

    def test_normalization_is_detached_and_idempotent_after_json_round_trip(self):
        original = definition()
        before = copy.deepcopy(original)
        normalized = normalize_definition(original)
        self.assertEqual(original, before)
        self.assertEqual(normalize_definition(json.loads(json.dumps(normalized))), normalized)
        normalized["checks"][0]["argv"].append("modified")
        normalized["tasks"][0]["depends_on"].append("modified")
        self.assertEqual(original, before)

    def test_valid_unicode_round_trips_but_lone_surrogates_are_rejected(self):
        raw = definition()
        raw["tasks"][0]["prompt"] = "Проверь проект 🔎"
        self.assertEqual(normalize_definition(raw)["tasks"][0]["prompt"], "Проверь проект 🔎")
        mutations = [
            lambda value: value["tasks"][0].update(prompt="bad\ud800"),
            lambda value: value["checks"][0].update(argv=["python", "\udfff"]),
            lambda value: value.update(roles={"reviewer": {"model": "bad\ud800"}}),
        ]
        for mutation in mutations:
            raw = definition()
            mutation(raw)
            with self.assertRaises(ValidationError):
                normalize_definition(raw)

    def test_role_override_keeps_effort_and_custom_model_identifier(self):
        raw = definition()
        raw["roles"] = {
            "reviewer": {"model": "my-provider/custom-review-model"},
            "specialist": {"model": "future-custom-model", "reasoning_effort": "xhigh"},
        }
        raw["tasks"][0]["role"] = "specialist"
        normalized = normalize_definition(raw)
        self.assertEqual(normalized["roles"]["reviewer"]["reasoning_effort"], "high")
        self.assertEqual(normalized["roles"]["specialist"]["model"], "future-custom-model")

    def test_unknown_fields_never_silently_disappear(self):
        mutations = [
            lambda raw: raw.update(max_concurrent_agents=2),
            lambda raw: raw.update(policy={"sandbox": "read-only", "allow_writes": True}),
            lambda raw: raw.update(limits={"agent_timeout_seconds": 10}),
            lambda raw: raw.update(backend={"kind": "codex", "args": ["--yolo"]}),
            lambda raw: raw.update(roles={"reviewer": {"effort": "low"}}),
            lambda raw: raw["tasks"][0].update(checklist=["must pass"]),
            lambda raw: raw["checks"][0].update(required=False),
            lambda raw: raw["tasks"][0].update(checks=[{"argv": ["true"], "shell": True}]),
            lambda raw: raw.update(repair={"auto": True}),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                raw = definition()
                mutation(raw)
                with self.assertRaisesRegex(ValidationError, "unknown fields"):
                    normalize_definition(raw)

    def test_boolean_and_integer_fields_do_not_coerce(self):
        for field in ("max_concurrency", "max_attempts", "max_total_tokens", "max_output_bytes", "max_prompt_chars"):
            for value in (True, False, "2", 2.0, 0, -1, 10**1000):
                with self.subTest(field=field, value=str(value)[:30]):
                    raw = definition()
                    raw["limits"] = {field: value}
                    with self.assertRaises(ValidationError):
                        normalize_definition(raw)
        for field, value in (("write", 1), ("write", "false"), ("max_attempts", True)):
            raw = definition()
            raw["tasks"][0][field] = value
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["policy"] = {"inherit_auth_env": 1}
        with self.assertRaises(ValidationError):
            normalize_definition(raw)

    def test_timeouts_are_finite_positive_and_can_be_small_for_fixtures(self):
        for value in (True, False, None, "1", 0, -1, math.inf, -math.inf, math.nan, 604_801, 10**1000):
            with self.subTest(value=str(value)[:30]):
                raw = definition()
                raw["limits"] = {"worker_timeout_seconds": value}
                with self.assertRaises(ValidationError):
                    normalize_definition(raw)
                raw = definition()
                raw["checks"][0]["timeout_seconds"] = value
                with self.assertRaises(ValidationError):
                    normalize_definition(raw)
        raw = definition()
        raw["limits"] = {"run_timeout_seconds": 0.1, "worker_timeout_seconds": 0.01, "max_total_tokens": 1}
        raw["checks"][0]["timeout_seconds"] = 0.025
        normalized = normalize_definition(raw)
        self.assertEqual(normalized["limits"]["max_total_tokens"], 1)
        self.assertEqual(normalized["checks"][0]["timeout_seconds"], 0.025)

    def test_final_verification_cannot_be_omitted_or_empty(self):
        raw = definition()
        del raw["checks"]
        with self.assertRaisesRegex(ValidationError, "checks is required"):
            normalize_definition(raw)
        for checks in ([], None, False, "python -m unittest"):
            raw = definition()
            raw["checks"] = checks
            with self.assertRaises(ValidationError):
                normalize_definition(raw)

    def test_permission_escalation_and_unknown_sandbox_are_rejected(self):
        raw = definition()
        raw["tasks"][0]["write"] = True
        with self.assertRaisesRegex(ValidationError, "requires policy.sandbox"):
            normalize_definition(raw)
        for sandbox in ("danger-full-access", "inherit", True, ["read-only"]):
            raw = definition()
            raw["policy"] = {"sandbox": sandbox}
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["policy"] = {"sandbox": "workspace-write"}
        raw["tasks"][0]["write"] = True
        self.assertTrue(normalize_definition(raw)["tasks"][0]["write"])

    def test_dag_dependency_errors(self):
        variants = [
            [{"id": "a", "prompt": "a", "depends_on": ["missing"]}],
            [{"id": "a", "prompt": "a", "depends_on": ["a"]}],
            [{"id": "a", "prompt": "a"}, {"id": "a", "prompt": "again"}],
            [{"id": "a", "prompt": "a"}, {"id": "b", "prompt": "b", "depends_on": ["a", "a"]}],
            [{"id": "a", "prompt": "a", "depends_on": ["b"]}, {"id": "b", "prompt": "b", "depends_on": ["a"]}],
            [{"id": "a", "prompt": "a"}, {"id": "b", "prompt": "b", "depends_on": ["c"]}, {"id": "c", "prompt": "c", "depends_on": ["b"]}],
        ]
        for tasks in variants:
            with self.subTest(tasks=tasks):
                raw = definition()
                raw["tasks"] = tasks
                with self.assertRaises(ValidationError):
                    normalize_definition(raw)

    def test_forward_references_and_parallel_dependencies_are_valid(self):
        raw = definition()
        raw["tasks"] = [
            {"id": "review", "prompt": "Review", "depends_on": ["a", "b"], "role": "reviewer"},
            {"id": "a", "prompt": "Inspect a"},
            {"id": "b", "prompt": "Inspect b"},
        ]
        normalized = normalize_definition(raw)
        self.assertEqual(normalized["tasks"][0]["depends_on"], ["a", "b"])

    def test_unsafe_identifiers_and_missing_durable_task_identity_are_rejected(self):
        for name in ("../escape", "Upper", "bad name", "x\n", "_hidden", "a" * 65, 5, None):
            for where in ("name", "task"):
                with self.subTest(name=name, where=where):
                    raw = definition()
                    if where == "name":
                        raw["name"] = name
                    else:
                        raw["tasks"][0]["id"] = name
                    with self.assertRaises(ValidationError):
                        normalize_definition(raw)
        raw = definition()
        del raw["tasks"][0]["id"]
        with self.assertRaises(ValidationError):
            normalize_definition(raw)

    def test_argv_requires_arrays_and_preserves_literal_arguments(self):
        for argv in ("python -m unittest", [], [""], ["--help"], ["python", 1], ["python", "a\x00b"]):
            raw = definition()
            raw["checks"][0]["argv"] = argv
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["checks"][0]["argv"] = ["program", "", "$(literal)", ";literal"]
        self.assertEqual(normalize_definition(raw)["checks"][0]["argv"], raw["checks"][0]["argv"])

    def test_command_backend_is_explicit_and_uses_task_argv(self):
        raw = definition()
        raw["backend"] = {"kind": "command"}
        raw["tasks"] = [{"id": "run", "command": ["python", "fixture.py"]}]
        normalized = normalize_definition(raw)
        self.assertEqual(normalized["backend"], {"kind": "command", "argv": []})
        self.assertEqual(normalized["tasks"][0]["prompt"], "")
        self.assertEqual(normalize_definition(normalized), normalized)
        for command in (None, "python fixture.py", []):
            raw["tasks"][0]["command"] = command
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["tasks"][0]["command"] = ["program"]
        with self.assertRaisesRegex(ValidationError, "only supported"):
            normalize_definition(raw)
        raw = definition()
        raw["backend"] = {"kind": "command", "argv": ["silently-unused"]}
        with self.assertRaisesRegex(ValidationError, "task.command"):
            normalize_definition(raw)

    def test_codex_prompt_is_required_and_size_limited(self):
        for prompt in (None, "", " \n", "bad\x00prompt", 5):
            raw = definition()
            raw["tasks"][0]["prompt"] = prompt
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["limits"] = {"max_prompt_chars": 3}
        raw["tasks"][0]["prompt"] = "four"
        with self.assertRaises(ValidationError):
            normalize_definition(raw)

    def test_version_role_and_model_errors_are_validation_errors(self):
        for version in (True, "1", 1.0, 2, None):
            raw = definition()
            raw["version"] = version
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["tasks"][0]["role"] = "missing"
        with self.assertRaises(ValidationError):
            normalize_definition(raw)
        for bad_role in ({"model": []}, {"model": " bad"}, {"model": "bad\n"}, {"reasoning_effort": True}, {"reasoning_effort": []}):
            raw = definition()
            raw["roles"] = {"reviewer": bad_role}
            with self.assertRaises(ValidationError):
                normalize_definition(raw)

    def test_non_json_object_shapes_raise_validation_error(self):
        for raw in ([], None, True, "{}", {1: "wrong-key"}):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                normalize_definition(raw)
        for field in ("policy", "limits", "backend", "roles", "repair"):
            raw = definition()
            raw[field] = None
            with self.assertRaises(ValidationError):
                normalize_definition(raw)

    def test_repair_is_explicit_bounded_and_obeys_parent_permissions(self):
        for attempts in (True, "1", 1.0, -1, 6, None):
            raw = definition()
            raw["repair"] = {"max_attempts": attempts}
            with self.assertRaises(ValidationError):
                normalize_definition(raw)
        raw = definition()
        raw["repair"] = {"max_attempts": 1}
        with self.assertRaisesRegex(ValidationError, "requires policy.sandbox"):
            normalize_definition(raw)
        raw["policy"] = {"sandbox": "workspace-write"}
        normalized = normalize_definition(raw)
        self.assertEqual(normalized["repair"], {"max_attempts": 1, "role": "implementer", "command": None})
        self.assertEqual(normalize_definition(normalized), normalized)
        raw["repair"]["role"] = "absent"
        with self.assertRaisesRegex(ValidationError, "unknown role"):
            normalize_definition(raw)

    def test_command_repair_requires_approved_argv_and_reserved_id_is_rejected(self):
        raw = definition()
        raw["backend"] = {"kind": "command"}
        raw["policy"] = {"sandbox": "workspace-write"}
        raw["tasks"] = [{"id": "setup", "command": ["python", "setup.py"]}]
        raw["repair"] = {"max_attempts": 2}
        with self.assertRaisesRegex(ValidationError, "repair.command is required"):
            normalize_definition(raw)
        raw["repair"]["command"] = ["python", "repair.py"]
        normalized = normalize_definition(raw)
        self.assertEqual(normalized["repair"]["command"], ["python", "repair.py"])
        self.assertEqual(normalize_definition(normalized), normalized)
        raw["repair"]["command"] = "python repair.py"
        with self.assertRaises(ValidationError):
            normalize_definition(raw)
        raw = definition()
        raw["tasks"][0]["id"] = "jarvis-final-repair"
        with self.assertRaisesRegex(ValidationError, "reserved"):
            normalize_definition(raw)
        raw = definition()
        raw["repair"] = {"command": ["unexpected-program"]}
        with self.assertRaisesRegex(ValidationError, "only supported"):
            normalize_definition(raw)


if __name__ == "__main__":
    unittest.main()
