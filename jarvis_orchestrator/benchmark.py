"""Compare recorded executions without inventing prices or quality scores."""
from __future__ import annotations

from contextlib import closing
import copy
import hashlib
import json
import math
import uuid

from .models import ValidationError, normalize_definition


def _number(value):
    return type(value) in {int, float} and -10**15 <= value <= 10**15 and math.isfinite(value)


def _read_run(db, run_id):
    row = db.execute("SELECT id,name,status,repository,definition,started,finished,final_head,"
                     "used_tokens,estimated_tokens,reserved_tokens,attempt_count FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"Unknown run: {run_id}")
    run = dict(row)
    run["repository"] = json.loads(run["repository"])
    run["definition"] = json.loads(run["definition"])
    attempts = db.execute("SELECT COUNT(*) AS total,COALESCE(SUM(usage_seen),0) AS observed,"
                          "COALESCE(SUM(usage_settled),0) AS settled FROM attempts WHERE run_id=?", (run_id,)).fetchone()
    run["attempts"] = dict(attempts)
    expected = run["definition"]["checks"]
    rows = db.execute("SELECT head,command,result FROM checks WHERE run_id=? AND scope='final' "
                      "ORDER BY id DESC LIMIT ?", (run_id, len(expected))).fetchall()
    receipts = [{"head": row["head"], "command": json.loads(row["command"]), "result": json.loads(row["result"])}
                for row in reversed(rows)]
    run["final_checks_passed"] = bool(expected) and len(receipts) == len(expected) and all(
        receipt["head"] == run["final_head"] and receipt["command"] == check["argv"]
        and receipt["result"].get("passed") is True and receipt["result"].get("returncode") == 0
        and receipt["result"].get("source_unchanged") is True
        and not any(receipt["result"].get(name) for name in ("timed_out", "cancelled", "output_limit"))
        for receipt, check in zip(receipts, expected))
    plan = db.execute("SELECT payload FROM product_plans WHERE run_id=?", (run_id,)).fetchone()
    run["goal"] = json.loads(plan[0]).get("goal") if plan else None
    pairing = db.execute("SELECT payload FROM events WHERE run_id=? AND kind='comparison.prepared' "
                         "ORDER BY sequence DESC LIMIT 1", (run_id,)).fetchone()
    run["pairing"] = json.loads(pairing[0]) if pairing else None
    return run


def _metrics(run):
    started, finished = run["started"], run["finished"]
    duration = finished - started if _number(started) and _number(finished) and finished >= started else None
    attempts = run["attempts"]
    usage_complete = (attempts["total"] > 0 and attempts["observed"] == attempts["total"]
                      and attempts["settled"] == attempts["total"]
                      and run["estimated_tokens"] == 0 and run["reserved_tokens"] == 0)
    return {"run_id": run["id"], "status": run["status"], "accepted": run["status"] == "accepted",
            "final_checks_passed": run["final_checks_passed"], "final_head": run["final_head"],
            "duration_seconds": duration, "attempts": attempts["total"],
            "task_count": len(run["definition"]["tasks"]),
            "max_concurrency": run["definition"]["limits"]["max_concurrency"],
            "observed_tokens": run["used_tokens"] if attempts["observed"] else None,
            "estimated_unreported_tokens": run["estimated_tokens"], "reserved_tokens": run["reserved_tokens"],
            "accounted_tokens": run["used_tokens"] + run["estimated_tokens"],
            "usage_reporting_complete": usage_complete, "attempts_with_observed_usage": attempts["observed"]}


def compare_runs(store, baseline_run_id, jarvis_run_id) -> dict:
    """Read both runs in one snapshot and report explicit comparison eligibility.

    The baseline is a single Codex task with concurrency one. Same base and
    final checks are required. Goal alignment is verified where preparation
    receipts or product plans make that possible; otherwise it remains unknown.
    """
    store.validate_run_id(baseline_run_id)
    store.validate_run_id(jarvis_run_id)
    with closing(store._connect()) as db:
        db.execute("BEGIN")
        baseline = _read_run(db, baseline_run_id)
        jarvis = _read_run(db, jarvis_run_id)
        db.execute("COMMIT")
    reasons = []
    if baseline_run_id == jarvis_run_id:
        reasons.append("Choose two distinct runs.")
    for label, run in (("Baseline", baseline), ("Jarvis", jarvis)):
        if run["status"] != "accepted" or run["finished"] is None:
            reasons.append(f"{label} run has not completed with accepted verification.")
        if not run["final_checks_passed"]:
            reasons.append(f"{label} run lacks passing final-check receipts for its accepted HEAD.")
    if baseline["repository"].get("identity") != jarvis["repository"].get("identity"):
        reasons.append("The runs belong to different repositories.")
    if baseline["repository"].get("head") != jarvis["repository"].get("head"):
        reasons.append("The runs started from different Git commits.")
    if baseline["definition"]["checks"] != jarvis["definition"]["checks"]:
        reasons.append("The final verification commands or time limits differ.")
    if (baseline["definition"]["backend"]["kind"] != "codex"
            or len(baseline["definition"]["tasks"]) != 1
            or baseline["definition"]["limits"]["max_concurrency"] != 1):
        reasons.append("The reference must be one Codex task with concurrency set to one.")
    goal_aligned = None
    left_pair, right_pair = baseline["pairing"], jarvis["pairing"]
    if (left_pair and right_pair and left_pair == right_pair
            and left_pair.get("baseline_run_id") == baseline_run_id
            and left_pair.get("jarvis_run_id") == jarvis_run_id):
        goal_aligned = True
    elif baseline["goal"] is not None and jarvis["goal"] is not None:
        goal_aligned = baseline["goal"] == jarvis["goal"]
    if goal_aligned is False:
        reasons.append("The recorded goals differ.")
    left, right = _metrics(baseline), _metrics(jarvis)
    comparable_time = left["duration_seconds"] is not None and right["duration_seconds"] is not None
    complete_usage = left["usage_reporting_complete"] and right["usage_reporting_complete"]
    warnings = ["This compares two recorded runs, not a statistical productivity or general code-quality benchmark.",
                "Duration is elapsed time from first start to finish, including retries and pauses.",
                "Dollar cost is unknown: no model prices or account billing are inferred."]
    if goal_aligned is None:
        warnings.append("Same-goal alignment could not be verified; confirm both runs attempted the same task.")
    if not complete_usage:
        warnings.append("Some token usage is unreported. Estimates remain separate; a total observed-token difference is unavailable.")
    eligible = not reasons
    return {"eligible": eligible, "reasons": reasons, "goal_alignment_verified": goal_aligned,
            "baseline": left, "jarvis": right,
            "repository_identity": baseline["repository"].get("identity"), "base_head": baseline["repository"].get("head"),
            "final_checks": baseline["definition"]["checks"],
            "difference_jarvis_minus_baseline": {
                "duration_seconds": right["duration_seconds"] - left["duration_seconds"] if eligible and comparable_time else None,
                "observed_tokens": right["observed_tokens"] - left["observed_tokens"] if eligible and complete_usage else None},
            "cost_known": False, "quality_score": None, "warnings": warnings}


def prepare_comparison(store, jarvis_plan_id) -> dict:
    """Register an idempotent single-task reference for an existing Jarvis plan.

    Neither run is executed. Both use the same recorded project base and final
    checks; callers explicitly start each run when ready to spend model usage.
    """
    from . import git_workspace as git
    from .service import ProjectService
    service = ProjectService(store)
    plan = service.plan(jarvis_plan_id)
    repository = git.inspect_repository(plan["repository"])
    if repository["head"] != plan["repository"]["head"]:
        raise ValidationError("The project changed since this plan. Prepare a new plan before a comparison.")
    jarvis_run_id = service.register_plan(jarvis_plan_id)
    definition = copy.deepcopy(plan["definition"])
    if definition["backend"]["kind"] != "codex":
        raise ValidationError("A practical Codex reference requires a Codex-backed plan.")
    definition["name"] = "baseline-" + jarvis_plan_id[:12]
    definition["limits"]["max_concurrency"] = 1
    definition["tasks"] = [{"id": "baseline", "role": "implementer", "write": True,
                             "prompt": plan["goal"], "depends_on": [], "max_attempts": 1,
                             "checks": []}]
    definition["repair"] = {"max_attempts": 0}
    definition = normalize_definition(definition)
    with store.transaction() as db:
        prior = db.execute("SELECT payload FROM events WHERE run_id=? AND kind='comparison.prepared' "
                           "ORDER BY sequence DESC LIMIT 1", (jarvis_run_id,)).fetchone()
        if prior:
            return {**json.loads(prior[0]), "started": False}
        baseline_run_id = uuid.uuid4().hex
        receipt = {"comparison_id": uuid.uuid4().hex, "baseline_run_id": baseline_run_id, "jarvis_run_id": jarvis_run_id,
                   "plan_id": jarvis_plan_id, "goal_sha256": hashlib.sha256(plan["goal"].encode("utf-8")).hexdigest()}
        store._create_in_transaction(db, baseline_run_id, definition, repository)
        store._event(db, baseline_run_id, "comparison.prepared", receipt)
        store._event(db, jarvis_run_id, "comparison.prepared", receipt)
    store.run_dir(baseline_run_id).mkdir(mode=0o700, parents=True, exist_ok=True)
    return {**receipt, "started": False}
