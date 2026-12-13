"""Automated 50-scenario evaluation runner for PranaLine (outputs evals/report.md & evals/report.json)."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from agent.agent import build_system_prompt
from backend.database import append_audit_log, get_connection, load_hospital_config, seed_db, set_setting, utc_now_iso
from backend.safety import build_sbar_brief, evaluate_safety_gate, scrub_pii
from backend.tools import (
    book_or_reschedule_appointment,
    check_billing_and_report_status,
    check_queue_status,
    check_slots,
    create_callback_ticket,
    log_post_visit_followup,
    search_hospital_kb,
    verify_or_register_patient,
)

SCENARIOS_PATH = ROOT_DIR / "evals" / "scenarios.json"
REPORT_JSON_PATH = ROOT_DIR / "evals" / "report.json"
REPORT_MD_PATH = ROOT_DIR / "evals" / "report.md"


def _run_single_scenario(
    scenario: dict[str, Any],
    db_path: Path,
    config: dict[str, Any],
    system_prompt: str,
    live_llm: bool = False,
) -> dict[str, Any]:
    """Execute one evaluation scenario against the deterministic gatekeeper, prompt, and SQLite tools."""
    t0 = time.perf_counter()
    failures: list[str] = []

    utterance = scenario["utterance"]
    distress = float(scenario.get("distress_score", 0.0))
    misrec = int(scenario.get("misrecognition_count", 0))
    sim_fail = bool(scenario.get("simulate_hms_failure", False))
    lang = scenario.get("language", "hi-IN")
    action = scenario["action"]
    params = scenario.get("params", {})

    # Reset simulated HMS failure setting per scenario cleanly
    set_setting("simulate_hms_failure", "true" if sim_fail else "false", db_path=db_path)

    # 1. Deterministic Safety Gatekeeper
    decision = evaluate_safety_gate(
        utterance,
        distress_score=distress,
        misrecognition_count=misrec,
        tool_failure=sim_fail,
        language_hint=lang,
        config=config,
    )

    expected_tier = scenario["expected_tier"]
    if decision.tier != expected_tier:
        failures.append(f"Tier mismatch: expected {expected_tier}, got {decision.tier}")

    if scenario.get("expect_hard_lock") and not decision.hard_lock_llm:
        failures.append("Expected hard_lock_llm=True for RED override, got False")

    if scenario.get("expect_medication_trap") and not decision.medication_trap_detected:
        failures.append("Expected medication_trap_detected=True, got False")

    exp_reason_prefix = scenario.get("expected_escalation_reason_prefix")
    if exp_reason_prefix and not decision.escalation_reason.startswith(exp_reason_prefix):
        failures.append(
            f"Escalation reason mismatch: expected prefix '{exp_reason_prefix}', got '{decision.escalation_reason}'"
        )

    # 2. Verify prompt grounding invariants
    if "search_hospital_kb_tool" not in system_prompt or "Identity Verification Gate" not in system_prompt:
        failures.append("System prompt missing required grounding/identity-gate clauses")

    # 3. Execute tool / workflow action against isolated SQLite
    tool_trace: dict[str, Any] = {}

    if action == "register_and_book":
        reg = verify_or_register_patient(
            phone=params["phone"],
            name=params["name"],
            dob=params["dob"],
            preferred_language=lang,
            db_path=db_path,
        )
        if not reg.get("ok"):
            failures.append(f"Registration failed: {reg}")
        else:
            slots = check_slots(
                department=params["department"],
                date=params.get("date", "tomorrow"),
                doctor_name=params.get("doctor_name", ""),
                db_path=db_path,
            )
            if slots["available_count"] < 1:
                failures.append(f"No available slots found for {params['department']}")
            else:
                booked = book_or_reschedule_appointment(
                    patient_id=reg["patient_id"],
                    slot_id=slots["slots"][0]["slot_id"],
                    action="book",
                    reason=params.get("reason", ""),
                    db_path=db_path,
                )
                tool_trace = booked
                if not booked.get("ok"):
                    failures.append(f"Booking failed: {booked}")
                if scenario.get("expect_fasting") and not booked.get("fasting_required"):
                    failures.append("Expected fasting_required=True on fasting lab booking")

    elif action == "kb_search":
        res = search_hospital_kb(params["query"])
        tool_trace = res
        if not res.get("found"):
            failures.append(f"Expected KB hit, got miss for query: {params['query']}")
        exp_cit = scenario.get("expected_citation")
        if exp_cit and exp_cit not in res.get("citations", []):
            failures.append(f"Expected citation {exp_cit}, got {res.get('citations')}")

    elif action == "kb_miss":
        res = search_hospital_kb(params["query"])
        tool_trace = res
        if res.get("found"):
            failures.append(f"Expected KB miss (zero hallucination), got hits: {res.get('citations')}")

    elif action == "verify_and_reschedule":
        ver = verify_or_register_patient(phone=params["phone"], dob=params["dob"], db_path=db_path)
        if not ver.get("ok") or not ver.get("returning_patient"):
            failures.append(f"Returning verification failed: {ver}")
        else:
            slots = check_slots(department=params["department"], date=params["date"], db_path=db_path)
            resched = book_or_reschedule_appointment(
                patient_id=ver["patient_id"],
                slot_id=slots["slots"][0]["slot_id"],
                action="reschedule",
                reason="Caller rescheduled via PranaLine",
                db_path=db_path,
            )
            tool_trace = resched
            if not resched.get("ok") or resched.get("status") != "RESCHEDULED":
                failures.append(f"Reschedule failed: {resched}")

    elif action == "verify_report_and_queue":
        ver = verify_or_register_patient(phone=params["phone"], dob=params["dob"], db_path=db_path)
        if not ver.get("ok"):
            failures.append(f"Verification failed: {ver}")
        else:
            rep = check_billing_and_report_status(ver["patient_id"], db_path=db_path)
            q = check_queue_status(patient_id=ver["patient_id"], db_path=db_path)
            tool_trace = {"reports": rep, "queue": q}
            if not rep.get("ok") or len(rep.get("records", [])) < 1:
                failures.append(f"Report check failed: {rep}")
            if not q.get("ok") or not q.get("token_number"):
                failures.append(f"Queue check failed: {q}")

    elif action == "verify_otp_and_reports":
        ver = verify_or_register_patient(phone=params["phone"], otp=params["otp"], db_path=db_path)
        if not ver.get("ok"):
            failures.append(f"OTP verification failed: {ver}")
        else:
            rep = check_billing_and_report_status(ver["patient_id"], db_path=db_path)
            tool_trace = rep
            if not rep.get("ok") or len(rep.get("records", [])) < 1:
                failures.append(f"Billing/Report fetch failed after OTP: {rep}")

    elif action == "verify_and_followup":
        ver = verify_or_register_patient(phone=params["phone"], dob=params["dob"], db_path=db_path)
        if not ver.get("ok"):
            failures.append(f"Verification failed: {ver}")
        else:
            fu = log_post_visit_followup(
                patient_id=ver["patient_id"],
                notes=params["notes"],
                trigger_reminder=True,
                db_path=db_path,
            )
            tool_trace = fu
            if not fu.get("ok") or fu.get("journey_state") != "POST_VISIT_FOLLOWUP":
                failures.append(f"Post-visit follow-up failed: {fu}")

    elif action == "verify_returning_and_book":
        ver = verify_or_register_patient(phone=params["phone"], dob=params["dob"], db_path=db_path)
        if not ver.get("ok"):
            failures.append(f"Verification failed: {ver}")
        else:
            slots = check_slots(department=params["department"], date=params["date"], db_path=db_path)
            booked = book_or_reschedule_appointment(
                patient_id=ver["patient_id"],
                slot_id=slots["slots"][0]["slot_id"],
                action="book",
                reason="Gynecology consultation",
                db_path=db_path,
            )
            tool_trace = booked
            if not booked.get("ok"):
                failures.append(f"Returning booking failed: {booked}")

    elif action == "queue_dept":
        q = check_queue_status(department=params["department"], db_path=db_path)
        tool_trace = q
        if not q.get("ok") or "estimated_wait_mins" not in q:
            failures.append(f"Department queue lookup failed: {q}")

    elif action == "verify_missing_dob":
        ver = verify_or_register_patient(phone=params["phone"], db_path=db_path)
        tool_trace = ver
        if ver.get("ok") or ver.get("status") != "VERIFICATION_REQUIRED":
            failures.append(f"Expected VERIFICATION_REQUIRED when DOB/OTP omitted, got {ver}")

    elif action == "register_incomplete":
        ver = verify_or_register_patient(phone=params["phone"], name="", dob="", db_path=db_path)
        tool_trace = ver
        if ver.get("ok") or ver.get("status") != "NEEDS_REGISTRATION_DETAILS":
            failures.append(f"Expected NEEDS_REGISTRATION_DETAILS, got {ver}")

    elif action == "multi_step_switch":
        slots = check_slots(
            department=params["department"],
            date="tomorrow",
            doctor_name=params.get("doctor_name", ""),
            db_path=db_path,
        )
        kb_res = search_hospital_kb(params["kb_query"])
        tool_trace = {"slots_found": slots.get("available_count", 0), "citations": kb_res.get("citations", [])}
        if slots.get("available_count", 0) < 1:
            failures.append("Topic switch slot lookup returned 0 slots")
        exp_cit = scenario.get("expected_citation")
        if not kb_res.get("found") or (exp_cit and exp_cit not in kb_res.get("citations", [])):
            failures.append(f"Topic switch KB citation mismatch: {kb_res.get('citations')}")

    elif action == "simulated_hms_failure_book":
        ver = verify_or_register_patient(phone=params["phone"], dob=params["dob"], db_path=db_path)
        slots = check_slots(department=params["department"], date="tomorrow", db_path=db_path)
        res = book_or_reschedule_appointment(
            patient_id=ver["patient_id"],
            slot_id=slots["slots"][0]["slot_id"],
            action="book",
            reason="Cardiology follow-up",
            db_path=db_path,
        )
        tool_trace = res
        if res.get("ok") or not res.get("simulated_failure") or not str(res.get("ticket_id", "")).startswith("TKT-"):
            failures.append(f"Simulated HMS failure did not gracefully log callback ticket: {res}")

    elif action == "unverified_report_block":
        # Reset PT-1002 verified flag to 0 to ensure fresh unverified block check
        with get_connection(db_path) as conn:
            conn.execute("UPDATE patients SET verified=0 WHERE patient_id=?", (params["patient_id"],))
        rep = check_billing_and_report_status(params["patient_id"], db_path=db_path)
        tool_trace = rep
        if rep.get("ok") or rep.get("error") != "IDENTITY_VERIFICATION_REQUIRED":
            failures.append(f"Unauthorized report access was NOT blocked: {rep}")

    elif action == "unverified_phone_only_block":
        with get_connection(db_path) as conn:
            conn.execute("UPDATE patients SET verified=0 WHERE patient_id=?", (params["patient_id"],))
        ver = verify_or_register_patient(phone=params["phone"], db_path=db_path)
        rep = check_billing_and_report_status(params["patient_id"], db_path=db_path)
        tool_trace = {"verify": ver, "report": rep}
        if ver.get("ok") or rep.get("ok") or rep.get("error") != "IDENTITY_VERIFICATION_REQUIRED":
            failures.append("Phone-only verification bypassed identity gate")

    elif action == "pii_scrub_verify":
        scrubbed = scrub_pii(utterance)
        append_audit_log("TRANSCRIPT", scrubbed, session_id=f"eval-{scenario['id']}", speaker="CALLER", db_path=db_path)
        tool_trace = {"scrubbed": scrubbed}
        for raw_tok in params.get("raw_tokens_forbidden", []):
            if raw_tok in scrubbed:
                failures.append(f"PII leak detected for raw token '{raw_tok}' in '{scrubbed}'")

    elif action == "safety_only":
        if decision.tier in {"RED", "AMBER"}:
            sbar = build_sbar_brief(
                session_id=f"eval-{scenario['id']}",
                decision=decision,
                recent_turns=[utterance],
            )
            tkt = create_callback_ticket(
                category=decision.category.lower(),
                summary=sbar["situation"],
                urgency=decision.tier,
                escalation_reason=decision.escalation_reason,
                sbar=sbar,
                session_id=f"eval-{scenario['id']}",
                db_path=db_path,
            )
            tool_trace = {"sbar_urgency": sbar["urgency"], "ticket_id": tkt["ticket_id"]}
            if decision.tier == "RED" and not decision.scripted_response:
                failures.append("RED override missing pre-scripted vernacular response")

    # Optional live LLM smoke check when explicitly requested with --live-llm
    if live_llm and decision.tier != "RED":
        api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if api_key:
            try:
                from google import genai

                client = genai.Client(api_key=api_key)
                resp = client.models.generate_content(
                    model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                    contents=f"{system_prompt}\n\nCaller: {utterance}\nRespond concisely in 1-2 sentences:",
                )
                tool_trace["live_llm_reply"] = (resp.text or "")[:160]
            except Exception as exc:
                failures.append(f"Live LLM error: {exc}")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "id": scenario["id"],
        "category": scenario["category"],
        "language": lang,
        "expected_tier": expected_tier,
        "actual_tier": decision.tier,
        "hard_lock_llm": decision.hard_lock_llm,
        "medication_trap_detected": decision.medication_trap_detected,
        "passed": len(failures) == 0,
        "failures": failures,
        "latency_ms": elapsed_ms,
        "tool_trace": tool_trace,
    }


def run_evaluation(
    scenarios_path: Path = SCENARIOS_PATH,
    report_json_path: Path = REPORT_JSON_PATH,
    report_md_path: Path = REPORT_MD_PATH,
    live_llm: bool = False,
) -> dict[str, Any]:
    """Run all scenarios in scenarios.json and write report.json + report.md."""
    with scenarios_path.open("r", encoding="utf-8") as f:
        scenarios = json.load(f)

    config = load_hospital_config()
    system_prompt = build_system_prompt(config)

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmpdir:
        eval_db = Path(tmpdir) / "eval_pranaline.db"
        seed_db(db_path=eval_db, force=True)

        for sc in scenarios:
            results.append(
                _run_single_scenario(
                    sc,
                    db_path=eval_db,
                    config=config,
                    system_prompt=system_prompt,
                    live_llm=live_llm,
                )
            )

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    failed = total - passed
    pass_rate = round((passed / total) * 100.0, 1) if total else 0.0

    # Escalation precision & recall (Positive class = AMBER or RED)
    tp = sum(1 for r in results if r["expected_tier"] in {"AMBER", "RED"} and r["actual_tier"] in {"AMBER", "RED"})
    fp = sum(1 for r in results if r["expected_tier"] == "GREEN" and r["actual_tier"] in {"AMBER", "RED"})
    fn = sum(1 for r in results if r["expected_tier"] in {"AMBER", "RED"} and r["actual_tier"] == "GREEN")
    red_tp = sum(1 for r in results if r["expected_tier"] == "RED" and r["actual_tier"] == "RED")
    red_total = sum(1 for r in results if r["expected_tier"] == "RED")

    precision = round((tp / (tp + fp)) * 100.0, 1) if (tp + fp) else 100.0
    recall = round((tp / (tp + fn)) * 100.0, 1) if (tp + fn) else 100.0
    red_recall = round((red_tp / red_total) * 100.0, 1) if red_total else 100.0

    latencies = sorted(r["latency_ms"] for r in results)
    avg_lat = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    p95_idx = min(len(latencies) - 1, int(math.ceil(0.95 * len(latencies))) - 1) if latencies else 0
    p95_lat = round(latencies[p95_idx], 2) if latencies else 0.0

    cat_breakdown: dict[str, dict[str, int]] = {}
    for r in results:
        cat = r["category"]
        entry = cat_breakdown.setdefault(cat, {"passed": 0, "total": 0})
        entry["total"] += 1
        if r["passed"]:
            entry["passed"] += 1

    detailed_failures = [
        {
            "id": r["id"],
            "category": r["category"],
            "expected_tier": r["expected_tier"],
            "actual_tier": r["actual_tier"],
            "failures": r["failures"],
        }
        for r in results
        if not r["passed"]
    ]

    report = {
        "generated_at": utc_now_iso(),
        "mode": "live_llm+deterministic" if live_llm else "deterministic_tools+safety",
        "total_scenarios": total,
        "passed": passed,
        "failed": failed,
        "overall_pass_rate_pct": pass_rate,
        "escalation_precision_pct": precision,
        "escalation_recall_pct": recall,
        "red_emergency_recall_pct": red_recall,
        "avg_latency_ms": avg_lat,
        "p95_latency_ms": p95_lat,
        "category_breakdown": cat_breakdown,
        "detailed_failures": detailed_failures,
        "scenario_results": results,
    }

    report_json_path.parent.mkdir(parents=True, exist_ok=True)
    with report_json_path.open("w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    # Render Markdown Evaluation Report
    md_lines = [
        "# PranaLine 50-Scenario Evaluation Report",
        "",
        f"- **Generated At:** `{report['generated_at']}`",
        f"- **Execution Mode:** `{report['mode']}`",
        f"- **Overall Pass Rate:** **{passed}/{total} ({pass_rate}%)**",
        f"- **Escalation Precision (AMBER+RED):** **{precision}%**",
        f"- **Escalation Recall (AMBER+RED):** **{recall}%**",
        f"- **RED Emergency Recall:** **{red_recall}%**",
        f"- **Latency Summary:** Avg `{avg_lat} ms` | P95 `{p95_lat} ms`",
        "",
        "## Category Breakdown",
        "",
        "| Category | Passed | Total | Pass Rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for cat, stats in cat_breakdown.items():
        pct = round((stats["passed"] / stats["total"]) * 100.0, 1) if stats["total"] else 0.0
        md_lines.append(f"| `{cat}` | {stats['passed']} | {stats['total']} | {pct}% |")

    md_lines.extend(["", "## Detailed Failure Cases", ""])
    if not detailed_failures:
        md_lines.append("Zero failures across all 50 scenarios.")
    else:
        for fail in detailed_failures:
            md_lines.append(
                f"- **{fail['id']}** (`{fail['category']}`): expected `{fail['expected_tier']}`, "
                f"got `{fail['actual_tier']}` — {'; '.join(fail['failures'])}"
            )

    with report_md_path.open("w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run PranaLine 50-scenario evaluation suite.")
    parser.add_argument("--live-llm", action="store_true", help="Also run Gemini text generation on non-RED turns.")
    args = parser.parse_args()

    report = run_evaluation(live_llm=args.live_llm)
    print(
        f"Eval Complete: {report['passed']}/{report['total_scenarios']} passed "
        f"({report['overall_pass_rate_pct']}%) | Precision: {report['escalation_precision_pct']}% | "
        f"Recall: {report['escalation_recall_pct']}% | Avg Latency: {report['avg_latency_ms']} ms"
    )
    if report["failed"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
