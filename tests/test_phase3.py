"""Phase 3 verification tests for AcousticDistressAnalyzer, agent safety hooks, LLM swap, and tool wiring."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from livekit.agents import Agent, ModelSettings, StopResponse, llm

from agent.acoustic_sidecar import AcousticDistressAnalyzer
from agent.agent import (
    PranaLineReceptionist,
    build_system_prompt,
    create_llm_provider,
    create_stt_provider,
    resolve_tts_speaker,
    sanitize_for_tts,
)
from agent.language_router import LanguageRouter
from backend.database import seed_db


def _pcm16_from_float(samples: np.ndarray) -> bytes:
    clipped = np.clip(samples, -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16).tobytes()


class Phase3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        seed_db(force=True)

    def test_acoustic_sidecar_calm_vs_distressed(self) -> None:
        sr = 16000
        t = np.linspace(0, 2.0, sr * 2, endpoint=False)

        # 1. Calm steady conversational cadence (~2.5 syllables/sec, moderate amplitude)
        calm_env = np.where((np.sin(2 * np.pi * 2.5 * t) > 0.2), 0.06, 0.005)
        calm_wave = calm_env * np.sin(2 * np.pi * 180 * t)
        analyzer = AcousticDistressAnalyzer(sample_rate=sr)
        calm_snap = analyzer.analyze_window(calm_wave.astype(np.float32), smooth=False)
        self.assertLess(calm_snap.score, 40.0)
        self.assertEqual(calm_snap.tier, "GREEN")

        # 2. High-distress panic shouting + rapid bursts + high-ZCR gasping
        rng = np.random.default_rng(42)
        burst_gate = (np.sin(2 * np.pi * 7.5 * t) > 0.0).astype(np.float32)
        panic_voice = burst_gate * 0.48 * np.sin(2 * np.pi * 420 * t)
        gasp_noise = (1.0 - burst_gate) * 0.08 * rng.normal(0, 1, size=t.size)
        distress_wave = (panic_voice + gasp_noise).astype(np.float32)

        distress_snap = analyzer.analyze_window(distress_wave, smooth=False)
        self.assertGreater(distress_snap.score, 75.0)
        self.assertEqual(distress_snap.tier, "RED")

        # 3. Streaming push_pcm16 rolling 2s buffer emits snapshots
        analyzer.reset()
        pcm = _pcm16_from_float(distress_wave)
        chunk_size = sr // 2 * 2  # 0.5s int16 chunks
        emitted = []
        for i in range(0, len(pcm), chunk_size):
            res = analyzer.push_pcm16(pcm[i : i + chunk_size])
            if res is not None:
                emitted.append(res)
        self.assertGreaterEqual(len(emitted), 3)
        self.assertGreater(emitted[-1].score, 60.0)

    def test_llm_provider_swap_and_tts_speaker_mapping(self) -> None:
        self.assertEqual(resolve_tts_speaker("kn-IN", "bulbul:v4-flash"), "chaitra_kn_conversation")
        self.assertEqual(resolve_tts_speaker("en-IN", "bulbul:v4-flash"), "ishita_en_customer")
        self.assertEqual(resolve_tts_speaker("hi-IN", "bulbul:v4-flash"), "ritu_hi_customer")
        self.assertEqual(resolve_tts_speaker("hi-IN", "bulbul:v3"), "ritu")

        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "gemini", "GOOGLE_API_KEY": "test-google-key", "LLM_FALLBACK_ENABLED": "false"},
        ):
            g_llm = create_llm_provider()
            self.assertIn("google", type(g_llm).__module__)

        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "sarvam", "SARVAM_API_KEY": "test-sarvam-key", "LLM_FALLBACK_ENABLED": "false"},
        ):
            s_llm = create_llm_provider()
            self.assertIn("sarvam", type(s_llm).__module__)

        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "gemini",
                "GOOGLE_API_KEY": "test-google-key",
                "SARVAM_API_KEY": "test-sarvam-key",
                "LLM_FALLBACK_ENABLED": "true",
            },
        ):
            fb_llm = create_llm_provider()
            self.assertIsInstance(fb_llm, llm.FallbackAdapter)

        with patch.dict(os.environ, {"SARVAM_API_KEY": "test-sarvam-key"}):
            stt_rt = create_stt_provider("auto")
            self.assertEqual(stt_rt._opts.language, "auto")
            self.assertEqual(stt_rt._opts.mode, "codemix")
            self.assertEqual(stt_rt._opts.stream_type, "fast")

        prompt = build_system_prompt()
        self.assertIn("Dr. Kavita Rao", prompt)
        self.assertIn("Devanagari", prompt)
        self.assertIn("Kannada script", prompt)
        self.assertIn("NEW_CALLER -> VERIFIED", prompt)
        self.assertIn("search_hospital_kb_tool", prompt)

        # Verify Sarvam TTS accepts temperature=0.3, pace=0.95, min_buffer_size=40, max_chunk_length=150
        from livekit.plugins import sarvam

        with patch.dict(os.environ, {"SARVAM_API_KEY": "test-sarvam-key"}):
            tts_v4 = sarvam.TTS(
                target_language_code="en-IN",
                model="bulbul:v4-flash",
                speaker="ishita_en_customer",
                temperature=0.3,
                pace=0.95,
                min_buffer_size=40,
                max_chunk_length=150,
            )
            self.assertEqual(tts_v4._opts.temperature, 0.3)
            self.assertEqual(tts_v4._opts.pace, 0.95)

    def test_language_router_and_dynamic_tts_switching(self) -> None:
        router = LanguageRouter(initial_language="en-IN")
        # Short < 3 word acknowledgment must NOT flip language
        lang, changed = router.route_turn("haan ok", stt_language="hi-IN")
        self.assertEqual(lang, "en-IN")
        self.assertFalse(changed)

        # Devanagari Hinglish -> hi-IN
        lang, changed = router.route_turn("मुझे कल Dr. Kavita Rao से appointment चाहिए")
        self.assertEqual(lang, "hi-IN")
        self.assertTrue(changed)

        # Short < 3 word English ack must hold hi-IN
        lang, changed = router.route_turn("yes ok", stt_language="en-IN")
        self.assertEqual(lang, "hi-IN")
        self.assertFalse(changed)

        # Kannada script -> kn-IN
        lang, changed = router.route_turn("ನನಗೆ ನಾಳೆ Cardiology appointment ಬೇಕು")
        self.assertEqual(lang, "kn-IN")
        self.assertTrue(changed)

        async def _verify_live_tts_update() -> None:
            agent = PranaLineReceptionist(session_id="test-lang-room", language="auto")
            agent.publish_event = AsyncMock()
            mock_tts = MagicMock()
            mock_session = MagicMock()
            mock_session.tts = mock_tts
            mock_session.say = AsyncMock()
            agent._activity = MagicMock()
            agent._activity.session = mock_session

            ctx = llm.ChatContext()
            await agent.on_user_turn_completed(
                ctx, llm.ChatMessage(role="user", content=["मुझे कल सुबह appointment चाहिए"])
            )
            mock_tts.update_options.assert_called_with(
                target_language_code="hi-IN", speaker="ritu_hi_customer"
            )
            # Verify on_enter uses the exact compact single-sentence greeting
            await agent.on_enter()
            spoken_greeting = mock_session.say.call_args[0][0]
            self.assertEqual(
                spoken_greeting,
                "Namaste, PranaCare Hospital—I can help with appointments, lab reports, or clinic queries. How may I assist you?",
            )

            await agent.on_user_turn_completed(
                ctx, llm.ChatMessage(role="user", content=["ನನಗೆ ನಾಳೆ appointment ಬೇಕು"])
            )
            mock_tts.update_options.assert_called_with(
                target_language_code="kn-IN", speaker="chaitra_kn_conversation"
            )
            await agent.aclose()

        asyncio.run(_verify_live_tts_update())

    def test_pre_llm_red_hard_lock_and_tool_execution(self) -> None:
        async def _run() -> None:
            agent = PranaLineReceptionist(session_id="test-p3-room", language="hi-IN")
            agent.publish_event = AsyncMock()
            # Attach mock activity/session so say() is verified without live room
            mock_session = MagicMock()
            mock_session.say = AsyncMock()
            agent._activity = MagicMock()
            agent._activity.session = mock_session

            # 1. Tool execution: KB search & patient verify
            kb_json = await agent.search_hospital_kb_tool(None, query="ultrasound full bladder water")
            kb = json.loads(kb_json)
            self.assertTrue(kb["found"])
            self.assertIn("[Policy: POL-PREP-002]", kb["citations"])

            ver_json = await agent.verify_or_register_patient_tool(
                None, phone="9845012345", dob="1968-05-14"
            )
            ver = json.loads(ver_json)
            self.assertTrue(ver["ok"])
            self.assertEqual(agent.patient_id, "PT-1001")

            # 1b. Immediate NEW_CALLER registration with just Name + 10-digit Phone (no DOB required for booking)
            from backend.tools import verify_or_register_patient

            new_reg = verify_or_register_patient(phone="9899112233", name="Kavya Menon")
            self.assertTrue(new_reg["ok"])
            self.assertEqual(new_reg["journey_state"], "VERIFIED")

            # 2. Medication trap injects clinical boundary system note (does not crash)
            ctx_med = llm.ChatContext()
            msg_med = llm.ChatMessage(role="user", content=["Kya main fever ke liye Dolo 650 le loon?"])
            await agent.on_user_turn_completed(ctx_med, msg_med)
            self.assertTrue(any("CLINICAL BOUNDARY" in (m.text_content or "") for m in ctx_med.items))

            # 3. RED clinical emergency MUST hard-lock LLM by raising StopResponse and calling say()
            ctx_red = llm.ChatContext()
            msg_red = llm.ChatMessage(role="user", content=["Mere papa ko seene mein dard aur saans nahi aa rahi"])
            with self.assertRaises(StopResponse):
                await agent.on_user_turn_completed(ctx_red, msg_red)

            self.assertTrue(agent.red_locked)
            mock_session.say.assert_awaited_once()
            spoken_text = mock_session.say.call_args[0][0]
            self.assertIn("urgent", spoken_text.lower())

            await agent.aclose()

        asyncio.run(_run())

    def test_part2_upgrades_intent_intake_fuzzy_and_api(self) -> None:
        from fastapi.testclient import TestClient
        from backend.main import app
        from backend.safety import classify_intent
        from backend.tools import check_slots, save_pre_visit_intake, search_hospital_kb

        # 1. Intent classification
        self.assertEqual(classify_intent("My insurance TPA bill is wrong"), "Administrative")
        self.assertEqual(classify_intent("Check Cardiology appointment slot"), "Logistical")
        self.assertEqual(classify_intent("Severe chest pain and breathlessness"), "Urgent")

        # 2. Fuzzy phonetic Indian entity matching
        fuzzy_slots = check_slots(department="Cardiology", date="today", doctor_name="Kavitha Row")
        self.assertTrue(fuzzy_slots["ok"])
        self.assertEqual(fuzzy_slots.get("resolved_doctor"), "Dr. Kavita Rao")

        fuzzy_kb = search_hospital_kb("parkng wheelchar")
        self.assertTrue(fuzzy_kb["found"])

        # 3. Structured Pre-Visit Intake + pending_task + outreach_mode in agent
        async def _verify_agent_part2() -> None:
            agent = PranaLineReceptionist(
                session_id="test-part2-room",
                language="auto",
                outreach_mode=True,
            )
            agent.publish_event = AsyncMock()
            mock_session = MagicMock()
            mock_session.say = AsyncMock()
            agent._activity = MagicMock()
            agent._activity.session = mock_session

            await agent.on_enter()
            outreach_text = mock_session.say.call_args[0][0]
            self.assertIn("reminder", outreach_text.lower())

            await agent.verify_or_register_patient_tool(None, phone="9845012345", dob="1968-05-14")
            await agent.check_slots_tool(None, department="Cardiology", date="today", doctor_name="Kavitha Row")
            self.assertEqual(agent.pending_task.get("doctor_name"), "Dr. Kavita Rao")

            intake_res = json.loads(
                await agent.record_pre_visit_intake_tool(
                    None, visit_type="Follow-up", intake_notes="Routine ECG check"
                )
            )
            self.assertTrue(intake_res["ok"])
            self.assertEqual(intake_res["journey_state"], "PRE_VISIT_INTAKE")

            ctx_topic = llm.ChatContext()
            await agent.on_user_turn_completed(
                ctx_topic, llm.ChatMessage(role="user", content=["Where is visitor parking?"])
            )
            self.assertTrue(any("PENDING TASK ON STACK" in (m.text_content or "") for m in ctx_topic.items))
            await agent.aclose()

        asyncio.run(_verify_agent_part2())

        # 4. FastAPI Part 2 endpoints (outreach trigger, green handoff, whatsapp companion)
        client = TestClient(app)
        out_resp = client.post("/api/outreach/trigger", json={"session_id": "test-s1", "patient_id": "PT-1002"})
        self.assertEqual(out_resp.status_code, 200)
        self.assertTrue(out_resp.json()["ok"])

        wa_resp = client.post(
            "/api/demo/simulate-turn",
            json={
                "session_id": "test-s1",
                "patient_id": "PT-1002",
                "language_hint": "auto",
                "channel": "whatsapp",
                "text": "My name is Ramesh Kulkarni, 9845067890",
                "distress_score": 15.0,
            },
        )
        self.assertEqual(wa_resp.status_code, 200)
        self.assertEqual(wa_resp.json()["channel"], "whatsapp")

        handoff_resp = client.post(
            "/api/sessions/test-s1/handoff",
            json={"patient_id": "PT-1002", "reason": "Talk to Receptionist"},
        )
        self.assertEqual(handoff_resp.status_code, 200)
        self.assertTrue(handoff_resp.json()["ok"])
        self.assertEqual(handoff_resp.json()["sbar"]["urgency"], "AMBER")

    def test_five_bug_fixes_regression(self) -> None:
        import numpy as np
        from livekit import rtc
        from backend.main import _CARD_PNG_CACHE, _generate_card_and_audio_bg

        # 1. Byte-identical prompt prefix across language hints
        self.assertEqual(build_system_prompt(language_hint="en-IN"), build_system_prompt(language_hint="hi-IN"))

        # 2. Proper nouns like "Dr. Arjun Mehta" must NEVER flip active_language
        router = LanguageRouter(initial_language="en-IN")
        lang, changed = router.route_turn("Dr. Arjun Mehta", stt_language="hi-IN")
        self.assertEqual(lang, "en-IN")
        self.assertFalse(changed)
        lang2, changed2 = router.route_turn("Book with Dr. Arjun Mehta", stt_language="hi-IN")
        self.assertEqual(lang2, "en-IN")
        self.assertFalse(changed2)

        # 3. Transcript message_id deduplication & live AudioStream consumption
        async def _verify_dedup_and_stream() -> None:
            agent = PranaLineReceptionist(session_id="test-5bugs", language="auto")
            scheduled: list[tuple[str, dict]] = []
            agent._schedule_event = lambda ev_type, data: scheduled.append((ev_type, data))  # type: ignore[method-assign]

            ctx = llm.ChatContext()
            msg = llm.ChatMessage(id="turn-42", role="user", content=["Hello I want an appointment today"])
            await agent.on_user_turn_completed(ctx, msg)
            # Re-delivering the exact same turn_id must NOT duplicate transcript emission
            await agent.on_user_turn_completed(ctx, msg)
            transcript_events = [d for t, d in scheduled if t == "transcript" and d.get("speaker") == "CALLER"]
            self.assertEqual(len(transcript_events), 1)
            self.assertEqual(transcript_events[0]["message_id"], "caller-turn-42")

            # Single-stream stt_node / push_frame handles 48kHz stereo & 16kHz mono without second AudioStream or soxr
            self.assertFalse(hasattr(agent.acoustic_analyzer, "consume_livekit_track"))
            t_vec = np.linspace(0, 0.02, 960, endpoint=False)  # 20ms at 48kHz
            mono_48k = (np.sin(2 * np.pi * 440 * t_vec) * 18000).astype(np.int16)
            stereo_48k = np.column_stack([mono_48k, mono_48k]).reshape(-1).tobytes()
            snaps = []
            for _ in range(30):
                snap = agent.acoustic_analyzer.push_frame(
                    MagicMock(data=stereo_48k, num_channels=2, sample_rate=48000)
                )
                if snap is not None:
                    snaps.append(snap)
            self.assertGreaterEqual(len(snaps), 1)
            self.assertGreater(snaps[0].rms_level, 0.0)
            await agent.aclose()

        asyncio.run(_verify_dedup_and_stream())

        # 4. Background Pillow card + recap generation populates cache
        async def _verify_bg_card() -> None:
            await _generate_card_and_audio_bg("APT-5001", {"language": "hi-IN"})
            self.assertIn("APT-5001", _CARD_PNG_CACHE)

        asyncio.run(_verify_bg_card())

    def test_three_targeted_fixes_pii_lang_and_quiet_mic(self) -> None:
        from backend.safety import scrub_pii

        # 1. Any 10-digit phone number (including 1234567890) scrubs cleanly to XXXX-XX7890
        self.assertEqual(scrub_pii("Call me on 1234567890 tomorrow"), "Call me on XXXX-XX7890 tomorrow")
        self.assertEqual(scrub_pii("Phone 123-456-7890 and 9845012345"), "Phone XXXX-XX7890 and +91-XXXX-XX2345")

        # 2. Quiet live WebRTC speech (~0.004 RMS, 3.0 Hz cadence) registers 2.5-4.5 Hz onset & 10-25 distress score
        sr = 16000
        t = np.linspace(0, 2.0, sr * 2, endpoint=False)
        quiet_env = np.where((np.sin(2 * np.pi * 3.0 * t) > 0.25), 0.0075, 0.0008)
        quiet_speech = (quiet_env * np.sin(2 * np.pi * 185 * t)).astype(np.float32)
        analyzer = AcousticDistressAnalyzer(sample_rate=sr)
        quiet_snap = analyzer.analyze_window(quiet_speech, smooth=False)
        self.assertGreaterEqual(quiet_snap.rms_level, 0.003)
        self.assertGreaterEqual(quiet_snap.onset_rate_hz, 2.5)
        self.assertLessEqual(quiet_snap.onset_rate_hz, 4.5)
        self.assertGreaterEqual(quiet_snap.score, 10.0)
        self.assertLessEqual(quiet_snap.score, 25.0)
        self.assertEqual(quiet_snap.tier, "GREEN")

        # 3. Active reply language directive is injected explicitly into turn_ctx
        async def _verify_lang_ctx() -> None:
            agent = PranaLineReceptionist(session_id="test-lang-lock", language="auto")
            agent._schedule_event = lambda *args, **kwargs: None  # type: ignore[method-assign]
            ctx = llm.ChatContext()
            await agent.on_user_turn_completed(
                ctx, llm.ChatMessage(role="user", content=["I would like to book Cardiology tomorrow"])
            )
            self.assertTrue(
                any("ACTIVE REPLY LANGUAGE: en-IN" in (m.text_content or "") for m in ctx.items)
            )
            await agent.aclose()

        asyncio.run(_verify_lang_ctx())

    def test_booking_card_slot_gate_and_session_isolation(self) -> None:
        from fastapi.testclient import TestClient
        from backend.card_generator import GENERATED_CARDS_DIR
        from backend.main import app
        from backend.tools import check_slots, verify_or_register_patient

        # 1. check_slots returns compact <= 3 slots
        slots_res = check_slots(department="Cardiology", date="tomorrow")
        self.assertTrue(slots_res["ok"])
        self.assertLessEqual(len(slots_res["slots"]), 3)
        self.assertIn("next_step", slots_res)

        # 2. Same-turn auto-booking prevention + synchronous Pillow card creation + clean chat_ctx per call
        async def _verify_slot_gate_and_sync_card() -> str:
            agent = PranaLineReceptionist(session_id="test-slot-gate", language="auto")
            self.assertEqual(len(agent.chat_ctx.items), 0)
            scheduled: list[tuple[str, dict]] = []
            agent._schedule_event = lambda ev_type, data: scheduled.append((ev_type, data))  # type: ignore[method-assign]

            ctx1 = llm.ChatContext()
            await agent.on_user_turn_completed(
                ctx1, llm.ChatMessage(role="user", content=["Check Cardiology slots tomorrow"])
            )
            await agent.verify_or_register_patient_tool(None, phone="9845012345", dob="1968-05-14")
            checked = json.loads(await agent.check_slots_tool(None, department="Cardiology", date="tomorrow"))
            slot_id = checked["slots"][0]["slot_id"]

            # Trying to book inside the SAME turn must be deterministically blocked
            blocked = json.loads(
                await agent.book_or_reschedule_appointment_tool(None, slot_id=slot_id, reason="Cardiology checkup")
            )
            self.assertFalse(blocked["ok"])
            self.assertTrue(blocked.get("confirmation_required"))

            # Next turn: caller explicitly chooses doctor + time -> booking succeeds & saves PNG card synchronously
            ctx2 = llm.ChatContext()
            await agent.on_user_turn_completed(
                ctx2, llm.ChatMessage(role="user", content=["Book Dr. Kavita Rao at that time please"])
            )
            booked = json.loads(
                await agent.book_or_reschedule_appointment_tool(None, slot_id=slot_id, reason="Cardiology checkup")
            )
            self.assertTrue(booked["ok"])
            token = booked["token_number"]
            self.assertEqual(booked["card_url"], f"/api/cards/{token}.png")
            self.assertEqual(booked["state_update"]["journey_card_url"], f"/api/cards/{token}.png")
            self.assertTrue((GENERATED_CARDS_DIR / f"{token}.png").exists())

            await agent.aclose()
            return token

        token_num = asyncio.run(_verify_slot_gate_and_sync_card())

        # 3. Serve deterministic /api/cards/{token}.png, /api/internal/broadcast, and clear_session_only reset
        client = TestClient(app)
        card_resp = client.get(f"/api/cards/{token_num}.png")
        self.assertEqual(card_resp.status_code, 200)
        self.assertEqual(card_resp.headers["content-type"], "image/png")

        b_resp = client.post(
            "/api/internal/broadcast",
            json={"event_type": "recap_audio_ready", "session_id": "test-slot-gate", "data": {"ready": True}},
        )
        self.assertEqual(b_resp.status_code, 200)

        verify_or_register_patient(phone="9811223344", name="Meenakshi Rao")
        reset_resp = client.post("/api/demo/reset?clear_session_only=true")
        self.assertEqual(reset_resp.status_code, 200)
        self.assertTrue(reset_resp.json()["clear_session_only"])
        pats_resp = client.get("/api/patients").json()["patients"]
        self.assertTrue(any(p["name"] == "Meenakshi Rao" for p in pats_resp))

    def test_analytics_seed_and_eval_endpoints(self) -> None:
        from fastapi.testclient import TestClient
        from backend.database import seed_db
        from backend.main import app

        seed_db(force=True)
        client = TestClient(app)

        an_resp = client.get("/api/analytics")
        self.assertEqual(an_resp.status_code, 200)
        an = an_resp.json()
        self.assertIn("tier_breakdown", an)
        self.assertGreater(an["tier_breakdown"]["GREEN"], 0)
        self.assertGreater(an["tier_breakdown"]["AMBER"], 0)
        self.assertGreater(an["tier_breakdown"]["RED"], 0)
        self.assertGreater(an["latency_summary"]["e2e"]["avg_ms"], 500.0)
        depts = {q["department"]: q["avg_wait_mins"] for q in an["queue_bottlenecks"]}
        self.assertEqual(depts.get("Cardiology"), 24.0)
        self.assertEqual(depts.get("Orthopedics"), 19.0)
        self.assertEqual(depts.get("General Medicine"), 14.0)
        self.assertEqual(depts.get("Diagnostics / Lab"), 11.0)
        self.assertEqual(depts.get("Pediatrics"), 8.0)

        run_resp = client.post("/api/evals/run")
        self.assertEqual(run_resp.status_code, 200)
        run_json = run_resp.json()
        self.assertTrue(run_json["ok"])
        self.assertEqual(run_json["passed"], 50)
        self.assertEqual(run_json["total_scenarios"], 50)

        rep_resp = client.get("/api/evals/report")
        self.assertEqual(rep_resp.status_code, 200)
        rep_json = rep_resp.json()
        self.assertTrue(rep_json["available"])
        self.assertEqual(rep_json["overall_pass_rate_pct"], 100.0)

    def test_patient_ehr_glued_pii_and_red_flag_precision(self) -> None:
        from fastapi.testclient import TestClient
        from backend.main import app
        from backend.safety import evaluate_safety_gate, mask_dob, scrub_pii

        # 1. Glued STT phone number & DOB masking
        self.assertEqual(scrub_pii("Gaurav105810906"), "GauravXXXX-XX0906")
        self.assertEqual(mask_dob("1988-02-19"), "19**-**-19")

        # 2. No false-positive clinical red flags on normal conversational phrases or negations
        for benign in [
            "I mean, everyone",
            "That slot timing fits my schedule",
            "I have no chest pain today",
        ]:
            dec = evaluate_safety_gate(benign)
            self.assertEqual(dec.tier, "GREEN", msg=f"Unexpected escalation for: {benign}")

        # 3. Full SQLite EHR fields on GET /api/patients
        client = TestClient(app)
        pats = client.get("/api/patients").json()["patients"]
        self.assertGreaterEqual(len(pats), 5)
        sample = pats[0]
        for key in ("patient_id", "name", "masked_phone", "masked_dob", "journey_state", "active_appointments", "lab_report_status"):
            self.assertIn(key, sample)

    def test_tts_number_hyphen_sanitization_and_prompt(self) -> None:
        # 1. System prompt forbids hyphenated number-word pairs and avoids "10-digit Phone Number"
        prompt = build_system_prompt()
        self.assertIn("ten digit", prompt)
        self.assertIn("your full name and mobile number", prompt)
        self.assertNotIn("10-digit Phone Number", prompt)

        # 2. Direct sanitize_for_tts behavior + preservation of uppercase IDs/tokens
        self.assertEqual(
            sanitize_for_tts("Please provide your 10-digit mobile number."),
            "Please provide your ten digit mobile number.",
        )
        self.assertEqual(
            sanitize_for_tts("Share your 10 digit phone and wait 15-minute."),
            "Share your ten digit phone and wait 15 minute.",
        )
        self.assertEqual(sanitize_for_tts("10-"), "10 ")
        self.assertEqual(
            sanitize_for_tts("Patient PT-1001 booked token CD-104 [Policy: POL-PREP-001]."),
            "Patient PT-1001 booked token CD-104 [Policy: POL-PREP-001].",
        )
        self.assertEqual(sanitize_for_tts("Enter 10 digits please."), "Enter 10 digits please.")

        # 3. tts_node sanitizes streamed chunks (including split boundaries) and leaves PT-1001/CD-104 intact
        async def _verify_tts_node_and_turn_prompt() -> None:
            agent = PranaLineReceptionist(session_id="test-tts-sanitize", language="auto")
            agent._schedule_event = lambda *args, **kwargs: None  # type: ignore[method-assign]

            ctx = llm.ChatContext()
            await agent.on_user_turn_completed(
                ctx, llm.ChatMessage(role="user", content=["I need to book an appointment tomorrow"])
            )
            sys_msgs = [m.text_content or "" for m in ctx.items if m.role == "system"]
            self.assertTrue(any("full name and mobile number" in m for m in sys_msgs))
            self.assertFalse(any("10-digit Phone Number" in m for m in sys_msgs))

            forwarded_chunks: list[str] = []
            sentinel_frame = MagicMock(name="AudioFrame")

            async def _fake_default_tts_node(self_agent, text_stream, model_settings):
                async for chunk in text_stream:
                    forwarded_chunks.append(chunk)
                yield sentinel_frame

            async def _chunk_gen():
                for c in [
                    "Please share your ",
                    "10",
                    "-digit",
                    " mobile number, wait ",
                    "15-",
                    "minute, ",
                    "token ",
                    "CD-",
                    "104",
                    " for ",
                    "PT-",
                    "1001",
                    ".",
                ]:
                    yield c

            with patch.object(Agent.default, "tts_node", side_effect=_fake_default_tts_node):
                frames = [
                    frame
                    async for frame in agent.tts_node(_chunk_gen(), ModelSettings())
                ]

            self.assertEqual(frames, [sentinel_frame])
            self.assertEqual(
                "".join(forwarded_chunks),
                "Please share your ten digit mobile number, wait 15 minute, token CD-104 for PT-1001.",
            )
            await agent.aclose()

        asyncio.run(_verify_tts_node_and_turn_prompt())


if __name__ == "__main__":
    unittest.main()
