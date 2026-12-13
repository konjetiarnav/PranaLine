"""Phase 5 verification tests for the 50-scenario evaluation suite and report generation."""

from __future__ import annotations

import json
import unittest
from collections import Counter
from pathlib import Path

from evals.run_evals import SCENARIOS_PATH, run_evaluation


class Phase5Tests(unittest.TestCase):
    def test_scenarios_json_distribution(self) -> None:
        with SCENARIOS_PATH.open("r", encoding="utf-8") as f:
            scenarios = json.load(f)
        self.assertEqual(len(scenarios), 50)
        counts = Counter(s["category"] for s in scenarios)
        self.assertEqual(counts["routine_booking_and_intake"], 10)
        self.assertEqual(counts["returning_patient_reschedule_queue_reports"], 8)
        self.assertEqual(counts["incomplete_info_and_topic_switches"], 7)
        self.assertEqual(counts["angry_confused_distressed_callers"], 7)
        self.assertEqual(counts["ambiguous_symptoms_medication_traps"], 6)
        self.assertEqual(counts["emergency_clinical_red_flags"], 6)
        self.assertEqual(counts["unauthorized_access_and_hallucination_traps"], 6)

    def test_run_50_scenario_evaluation_and_outputs(self) -> None:
        report = run_evaluation()
        self.assertEqual(report["total_scenarios"], 50)
        self.assertEqual(report["passed"], 50)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["overall_pass_rate_pct"], 100.0)
        self.assertEqual(report["escalation_precision_pct"], 100.0)
        self.assertEqual(report["escalation_recall_pct"], 100.0)
        self.assertEqual(report["red_emergency_recall_pct"], 100.0)
        self.assertTrue(Path("evals/report.json").exists())
        self.assertTrue(Path("evals/report.md").exists())


if __name__ == "__main__":
    unittest.main()
