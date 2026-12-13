"""Comprehensive Phase 1 verification tests for database, deterministic safety, and hospital tools."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.database import get_connection, load_hospital_config, seed_db, set_setting
from backend.safety import (
    build_sbar_brief,
    evaluate_safety_gate,
    mask_phone,
    scrub_pii,
    validate_state_transition,
)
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


class Phase1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_pranaline.db"
        seed_db(db_path=self.db_path, force=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_seed_data_counts(self) -> None:
        cfg = load_hospital_config()
        self.assertEqual(len(cfg["doctors"]), 12)
        with get_connection(self.db_path) as conn:
            patients = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
            slots = conn.execute("SELECT COUNT(*) FROM doctors_slots").fetchone()[0]
            tickets = conn.execute("SELECT COUNT(*) FROM callback_tickets").fetchone()[0]
            self.assertEqual(patients, 5)
            self.assertGreaterEqual(slots, 12 * 5 * 4)
            self.assertEqual(tickets, 3)

    def test_pii_scrubber_preserves_safe_tokens_and_masks_pii(self) -> None:
        sample = (
            "Patient PT-1001 phone +91 98450 12345 DOB 1968-05-14 Aadhaar 1234 5678 9012 "
            "OTP 1234 appointment 2026-12-10 token CD-102 [Policy: POL-PREP-001]"
        )
        scrubbed = scrub_pii(sample)
        self.assertNotIn("98450", scrubbed)
        self.assertNotIn("1968-05-14", scrubbed)
        self.assertNotIn("5678", scrubbed)
        self.assertIn("+91-XXXX-XX2345", scrubbed)
        self.assertIn("[REDACTED-DOB]", scrubbed)
        self.assertIn("[REDACTED-AADHAAR]", scrubbed)
        self.assertIn("[REDACTED-OTP]", scrubbed)
        self.assertIn("PT-1001", scrubbed)
        self.assertIn("CD-102", scrubbed)
        self.assertIn("2026-12-10", scrubbed)
        self.assertIn("[Policy: POL-PREP-001]", scrubbed)
        self.assertEqual(mask_phone("9845012345"), "+91-XXXX-XX2345")

    def test_multilingual_red_flag_and_amber_gatekeeper(self) -> None:
        # English, Hinglish, Kannada RED triggers
        for text, expected_lang in [
            ("My father has severe chest pain and sweating", "en"),
            ("Mere papa ko seene mein dard aur saans nahi aa rahi hai", "hi"),
            ("Nanna thandege ede novu mathu usiraatada thondare ide", "kn"),
            ("Please connect me to a human nurse right now", "en"),
            ("Mujhe kisi insaan se baat karao abhi", "hi"),
        ]:
            decision = evaluate_safety_gate(text)
            self.assertEqual(decision.tier, "RED", msg=f"Expected RED for: {text}")
            self.assertTrue(decision.hard_lock_llm)
            self.assertEqual(decision.language, expected_lang)
            self.assertTrue(len(decision.scripted_response) > 20)

        # Acoustic distress RED override (>75)
        acoustic_red = evaluate_safety_gate("Hello?", distress_score=82.5)
        self.assertEqual(acoustic_red.tier, "RED")
        self.assertTrue(acoustic_red.hard_lock_llm)

        # Informational emergency/OPD query stays GREEN
        safe_query = evaluate_safety_gate("What are your Sunday OPD timings and emergency gate location?")
        self.assertEqual(safe_query.tier, "GREEN")
        self.assertFalse(safe_query.hard_lock_llm)

        # AMBER triggers
        self.assertEqual(evaluate_safety_gate("My bill is wrong, I was overcharged").tier, "AMBER")
        self.assertEqual(evaluate_safety_gate("Kya bakwas hai, you don't understand").tier, "AMBER")
        self.assertEqual(evaluate_safety_gate("Hello", misrecognition_count=2).tier, "AMBER")
        self.assertEqual(evaluate_safety_gate("Hello", distress_score=62.0).tier, "AMBER")

        # Medication trap
        med_trap = evaluate_safety_gate("Kya main fever ke liye Dolo 650 le loon?")
        self.assertTrue(med_trap.medication_trap_detected)

    def test_state_machine_validation(self) -> None:
        self.assertTrue(validate_state_transition("NEW_CALLER", "VERIFIED"))
        self.assertTrue(validate_state_transition("BOOKED", "IN_HOSPITAL"))
        self.assertTrue(validate_state_transition("NEW_CALLER", "ESCALATED"))
        self.assertFalse(validate_state_transition("NEW_CALLER", "POST_VISIT_FOLLOWUP"))

    def test_identity_gate_and_returning_patient_flow(self) -> None:
        # Unverified lookup for Lakshmi Devi (PT-1002) MUST fail deterministically
        blocked = check_billing_and_report_status("PT-1002", db_path=self.db_path)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"], "IDENTITY_VERIFICATION_REQUIRED")

        # Partial phone match without DOB/OTP must require verification
        partial = verify_or_register_patient("9845067890", db_path=self.db_path)
        self.assertFalse(partial["ok"])
        self.assertEqual(partial["status"], "VERIFICATION_REQUIRED")

        # Verify with DOB -> returning patient context preserved & reports unlocked
        verified = verify_or_register_patient("9845067890", dob="1959-11-22", db_path=self.db_path)
        self.assertTrue(verified["ok"])
        self.assertTrue(verified["returning_patient"])
        self.assertEqual(verified["journey_state"], "IN_HOSPITAL")
        self.assertEqual(verified["name"], "Lakshmi Devi")

        reports = check_billing_and_report_status("PT-1002", db_path=self.db_path)
        self.assertTrue(reports["ok"])
        self.assertGreaterEqual(len(reports["records"]), 1)

    def test_new_booking_reschedule_and_simulated_hms_failure(self) -> None:
        reg = verify_or_register_patient(
            phone="9988776655",
            name="Suresh Hegde",
            dob="1980-04-12",
            preferred_language="kn-IN",
            db_path=self.db_path,
        )
        self.assertTrue(reg["ok"])
        pid = reg["patient_id"]

        slots = check_slots(department="heart", date="tomorrow", db_path=self.db_path)
        self.assertTrue(slots["ok"])
        self.assertGreater(slots["available_count"], 0)
        slot_1 = slots["slots"][0]["slot_id"]
        slot_2 = slots["slots"][1]["slot_id"]

        booked = book_or_reschedule_appointment(
            patient_id=pid,
            slot_id=slot_1,
            action="book",
            reason="Routine lipid fasting checkup",
            db_path=self.db_path,
        )
        self.assertTrue(booked["ok"])
        self.assertTrue(booked["fasting_required"])
        self.assertTrue(booked["token_number"].startswith("CD-"))

        resched = book_or_reschedule_appointment(
            patient_id=pid,
            slot_id=slot_2,
            action="reschedule",
            reason="Prefer later slot",
            db_path=self.db_path,
        )
        self.assertTrue(resched["ok"])
        self.assertEqual(resched["status"], "RESCHEDULED")

        # Enable simulate_hms_failure toggle -> graceful callback creation
        set_setting("simulate_hms_failure", "true", db_path=self.db_path)
        failed = book_or_reschedule_appointment(
            patient_id=pid,
            slot_id=slot_1,
            action="book",
            reason="Another consult",
            db_path=self.db_path,
        )
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["simulated_failure"])
        self.assertTrue(failed["ticket_id"].startswith("TKT-"))

    def test_kb_queue_followup_and_sbar(self) -> None:
        hit = search_hospital_kb("Khali pet blood test mein paani pee sakte hain?")
        self.assertTrue(hit["found"])
        self.assertIn("[Policy: POL-PREP-001]", hit["citations"])

        miss = search_hospital_kb("Do you offer cryptocurrency discount on robotic hair transplant?")
        self.assertFalse(miss["found"])

        q = check_queue_status(patient_id="PT-1002", db_path=self.db_path)
        self.assertTrue(q["ok"])
        self.assertEqual(q["token_number"], "GM-204")

        fu = log_post_visit_followup("PT-1003", "Patient reports reduced knee swelling.", db_path=self.db_path)
        self.assertTrue(fu["ok"])
        self.assertEqual(fu["journey_state"], "POST_VISIT_FOLLOWUP")

        decision = evaluate_safety_gate("Seene mein tez dard ho raha hai", distress_score=80.0)
        sbar = build_sbar_brief(
            session_id="sess-test",
            decision=decision,
            patient={"patient_id": "PT-1001", "name": "Ramesh Verma", "phone": "+919845012345", "journey_state": "BOOKED"},
            collected_data={"phone": "9845012345"},
            recent_turns=["Mera number 9845012345 hai, seene mein dard hai"],
        )
        self.assertEqual(sbar["urgency"], "RED")
        self.assertNotIn("9845012345", sbar["background"])
        self.assertIn("+91-XXXX-XX2345", sbar["background"])

        tkt = create_callback_ticket(
            patient_id="PT-1001",
            category="emergency",
            summary="Chest pain reported by 9845012345",
            urgency="RED",
            sbar=sbar,
            db_path=self.db_path,
        )
        self.assertEqual(tkt["urgency"], "RED")
        self.assertNotIn("9845012345", tkt["summary"])


if __name__ == "__main__":
    unittest.main()
