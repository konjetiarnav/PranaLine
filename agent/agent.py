"""LiveKit Agents cascaded voice receptionist (Sarvam STTRealtime/TTS + Gemini/Sarvam Fallback LLM + safety & acoustic sidecar)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
import traceback
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    ModelSettings,
    RunContext,
    StopResponse,
    WorkerOptions,
    cli,
    function_tool,
    llm,
    metrics,
    stt,
)
from livekit.plugins import google, sarvam

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

load_dotenv(ROOT_DIR / ".env")

from agent.acoustic_sidecar import AcousticDistressAnalyzer
from agent.language_router import LanguageRouter, resolve_voice_for_language
from backend.database import get_setting, load_hospital_config, seed_db
from backend.safety import build_sbar_brief, classify_intent, evaluate_safety_gate, mask_dob, mask_phone, scrub_pii
from backend.tools import (
    book_or_reschedule_appointment,
    check_billing_and_report_status,
    check_queue_status,
    check_slots,
    create_callback_ticket,
    log_post_visit_followup,
    save_pre_visit_intake,
    search_hospital_kb,
    verify_or_register_patient,
)

logger = logging.getLogger("pranaline.agent")


def build_hospital_keyterms(config: dict[str, Any] | None = None) -> list[str]:
    """Build Sarvam STT keyterms (<= 50 items, <= 64 chars) from hospital_config.json."""
    cfg = config or load_hospital_config()
    terms: list[str] = ["PranaCare", "PranaLine"]
    for dept in cfg.get("departments", []):
        if isinstance(dept, dict) and dept.get("name"):
            terms.append(str(dept["name"]))
    for doc in cfg.get("doctors", []):
        if isinstance(doc, dict) and doc.get("name"):
            terms.append(str(doc["name"]))
    terms.extend(
        [
            "Lipid Profile",
            "HbA1c",
            "ECG",
            "X-Ray",
            "Ultrasound",
            "Fasting Blood Sugar",
            "Star Health",
            "HDFC Ergo",
            "ICICI Lombard",
            "OPD Token",
        ]
    )
    deduped: list[str] = []
    seen: set[str] = set()
    for term in terms:
        clean = term.strip()[:64]
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            deduped.append(clean)
        if len(deduped) >= 50:
            break
    return deduped


HOSPITAL_KEYTERMS = build_hospital_keyterms()


def build_system_prompt(config: dict[str, Any] | None = None, language_hint: str = "auto") -> str:
    """Build a concise, prefix-cacheable multilingual hospital prompt for PranaLine."""
    del language_hint  # Keep system prompt prefix byte-identical for LLM prompt caching
    cfg = config or load_hospital_config()
    dept_lines = "\n".join(
        f"- {d['name']} ({d['floor']}, {d['token_prefix']}): {d['default_prep']}"
        for d in cfg.get("departments", [])
    )
    doc_lines = "\n".join(
        f"- {d['name']} | {d['department']} | Rm {d['room_number']}"
        for d in cfg.get("doctors", [])
    )
    return f"""You are PranaLine, the concise autonomous voice receptionist for {cfg['hospital_name']} ({cfg['address']}).
NOT a medical diagnosis bot and NOT a simple IVR. Guide callers across:
NEW_CALLER -> VERIFIED -> PRE_VISIT_INTAKE -> BOOKED -> IN_HOSPITAL -> POST_VISIT_FOLLOWUP -> ESCALATED.

LANGUAGE & SPOKEN STYLE (CRITICAL):
- Mirror the caller's spoken language automatically every turn:
  1. English -> warm, natural Indian English.
  2. Hindi/Hinglish -> Hindi words strictly in Devanagari script with everyday English/medical terms (appointment, Cardiology, fasting, token, report, OPD) in Latin letters. NEVER write Romanized Hindi.
  3. Kannada/Kanglish -> Kannada words strictly in Kannada script with everyday English/medical terms in Latin letters.
- Reply in 1 to 2 short spoken sentences. NEVER use markdown bullets, asterisks, numbered lists, or em-dashes.
- NEVER write hyphenated number-word pairs like "10-digit" or "15-minute". Instead, write "ten digit" or simply ask for "your full name and mobile number".
- Never re-ask information already given or present in verified patient records.

RULES:
1. Immediate Registration (NEW_CALLER -> VERIFIED): When unregistered and caller wants booking, reports, queue status, or intake, ask for their full name and mobile number (plus DOB for reports/billing) in ONE polite sentence BEFORE calling check_slots_tool or check_billing_and_report_status_tool. Immediately call verify_or_register_patient_tool once provided.
2. Pre-Visit Intake & Doctor/Slot Confirmation Gate (VERIFIED -> PRE_VISIT_INTAKE -> BOOKED):
   - Step A: After verification, ask ONE concise intake question (first-time vs follow-up, referral/symptom note) and call record_pre_visit_intake_tool, plus call check_slots_tool(department, date) to get top available doctors and times.
   - Step B: Present 2 to 3 specific doctor and time-slot options concisely (e.g., "For Cardiology on Dec 13, Dr. Kavita Rao is available at 9:30 AM and Dr. Arjun Mehta at 11:00 AM. Which doctor and time would you prefer?") and STOP to wait for the caller's reply. NEVER call book_or_reschedule_appointment_tool in the same turn as check_slots_tool.
   - Step C: Only call book_or_reschedule_appointment_tool AFTER the caller explicitly names a doctor (or says any/either doctor) AND confirms a time slot.
3. Topic-Switch Memory: If interrupted by an unrelated question (parking, timings, insurance), answer via search_hospital_kb_tool with Policy ID, then prompt to resume the pending step.
4. Identity Verification Gate: Verify registered phone + DOB/OTP before sharing reports or billing via check_billing_and_report_status_tool.
5. Returning Patient Continuity: Greet returning patients warmly by name with their existing appointment/queue context without re-registering.
6. Zero Hallucination: Always call search_hospital_kb_tool for hospital policies/prep/insurance and cite the Policy ID. If found is false, say verified info is unavailable and offer staff help.
7. Zero Diagnosis/Meds: Never diagnose or recommend medicines/dosages; offer a doctor visit or staff callback.
8. HMS Failure: If book_or_reschedule_appointment_tool returns simulated_failure true, apologize calmly, confirm details are saved, and read the callback ticket ID.

DEPARTMENTS:
{dept_lines}

DOCTORS (12):
{doc_lines}
"""


def _build_sarvam_llm() -> sarvam.LLM:
    model = os.getenv("SARVAM_LLM_MODEL", "sarvam-105b-conversations").strip()
    if model == "sarvam-m":
        model = "sarvam-105b-conversations"
    logger.info("Configured Sarvam LLM provider: model=%s", model)
    return sarvam.LLM(model=model)


def _build_google_llm() -> google.LLM:
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    kwargs: dict[str, Any] = {"model": model}
    if "2.5" in model:
        kwargs["thinking_config"] = {"thinking_budget": 0}
    elif "gemini-3" in model:
        kwargs["thinking_config"] = {"thinking_level": "minimal"}
    if api_key:
        kwargs["api_key"] = api_key
    logger.info("Configured Google Gemini LLM provider: model=%s (api_key_set=%s)", model, bool(api_key))
    return google.LLM(**kwargs)


def create_llm_provider(*, allow_fallback: bool | None = None) -> llm.LLM:
    """
    Create the swappable LLM instance (Sarvam LLM or Gemini) from .env.
    When both keys exist and fallback is enabled, wraps primary + secondary in LiveKit FallbackAdapter
    so an API stall or APIConnectionError fails over cleanly in ~4.5s instead of hanging.
    """
    provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    use_fallback = (
        allow_fallback
        if allow_fallback is not None
        else os.getenv("LLM_FALLBACK_ENABLED", "true").strip().lower() != "false"
    )
    has_sarvam = bool(os.getenv("SARVAM_API_KEY", "").strip())
    has_google = bool((os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip())

    if provider == "sarvam":
        primary = _build_sarvam_llm()
        if use_fallback and has_google:
            try:
                secondary = _build_google_llm()
                return llm.FallbackAdapter(
                    [primary, secondary],
                    attempt_timeout=6.0,
                    first_token_timeout=4.5,
                    max_retry_per_llm=0,
                )
            except Exception as exc:
                logger.warning("Could not attach Google secondary LLM fallback: %s", exc)
        return primary

    primary = _build_google_llm()
    if use_fallback and has_sarvam:
        try:
            secondary = _build_sarvam_llm()
            return llm.FallbackAdapter(
                [primary, secondary],
                attempt_timeout=6.0,
                first_token_timeout=4.5,
                max_retry_per_llm=0,
            )
        except Exception as exc:
            logger.warning("Could not attach Sarvam secondary LLM fallback: %s", exc)
    return primary


def create_stt_provider(language: str = "auto") -> stt.STT:
    """Create Sarvam STTRealtime with adaptive language detection & codemix, or legacy STT fallback."""
    model = os.getenv("SARVAM_STT_MODEL", "saaras:v4").strip() or "saaras:v4"
    use_legacy = os.getenv("SARVAM_STT_LEGACY", "false").strip().lower() == "true"

    if use_legacy:
        stt_lang = "unknown" if not language or language == "auto" else language
        return sarvam.STT(
            language=stt_lang,
            model=model,
            mode="codemix",
            flush_signal=True,
            keyterms=HOSPITAL_KEYTERMS,
        )

    stt_lang = "auto" if not language or language == "auto" else language
    return sarvam.STTRealtime(
        model=model,
        language=stt_lang,
        mode="codemix",
        stream_type="fast",
        endpointing="vad",
        keyterms=HOSPITAL_KEYTERMS,
    )


def resolve_tts_speaker(language: str, tts_model: str | None = None) -> str:
    """Select a valid Sarvam TTS speaker for the target language and configured Bulbul model."""
    model = tts_model or os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash").strip()
    _, speaker = resolve_voice_for_language(language, tts_model=model)
    return speaker


_TTS_TAIL_HOLD_RE = re.compile(
    r"(?:\w*\d+|\b10[-\s]?(?:d(?:i(?:g(?:i(?:t)?)?)?)?)?)$",
    flags=re.IGNORECASE,
)


def sanitize_for_tts(text: str) -> str:
    """Normalize number-hyphen pairs so Sarvam TTS speaks them naturally instead of spelling out letters."""
    # Convert "10-digit" / "10 digit" -> "ten digit"
    text = re.sub(r"\b10[-\s]?digit\b", "ten digit", text, flags=re.IGNORECASE)
    # Remove hyphens directly after numbers (e.g., "10-" -> "10 ", "15-minute" -> "15 minute")
    # Safe across streaming chunks and never alters uppercase tokens like "CD-104" or "PT-1001"
    text = re.sub(r"(\d+)-", r"\1 ", text)
    return text


class PranaLineReceptionist(Agent):
    """Voice-first autonomous hospital receptionist with deterministic safety, language router & acoustic sidecar."""

    def __init__(
        self,
        *,
        session_id: str,
        language: str = "auto",
        backend_url: str = "http://127.0.0.1:8000",
        patient_id: str = "",
        outreach_mode: bool = False,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.config = config or load_hospital_config()
        super().__init__(
            instructions=build_system_prompt(self.config, language_hint=language),
            chat_ctx=llm.ChatContext(),
        )

        self.session_id = session_id
        self.requested_language = language
        self.outreach_mode = outreach_mode
        self.language_router = LanguageRouter(
            initial_language="en-IN" if language in {"auto", "unknown", ""} else language
        )
        self.language = self.language_router.current_language
        self.last_stt_language: str | None = None
        self.tts_model = os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash").strip() or "bulbul:v4-flash"

        self.backend_url = backend_url.rstrip("/")
        self.patient_id = patient_id
        self.patient_record: dict[str, Any] = {}
        self.collected_data: dict[str, Any] = {}
        self.pending_task: dict[str, Any] = {}
        self.current_intent: str = "Logistical"
        self.intake_status: str = "Pending"
        self.recent_turns: list[str] = []

        self.acoustic_analyzer = AcousticDistressAnalyzer(
            amber_threshold=float(self.config["escalation_rules"]["acoustic_distress_amber_threshold"]),
            red_threshold=float(self.config["escalation_rules"]["acoustic_distress_red_threshold"]),
        )
        self.latest_distress_score: float = 0.0
        self.latest_distress_tier: str = "GREEN"
        self.misrecognition_count: int = 0
        self.last_tool_failed: bool = False
        self.red_locked: bool = False
        self.human_taken_over: bool = False
        self._seen_message_ids: set[str] = set()
        self._turn_counter: int = 0
        self._language_announced: bool = False
        self._slots_checked_this_turn: bool = False
        self._http = httpx.AsyncClient(timeout=5.0)

    def _build_extracted_record(self) -> dict[str, Any]:
        phone_raw = str(self.collected_data.get("phone") or self.patient_record.get("phone") or "")
        dob_raw = str(self.collected_data.get("dob") or self.patient_record.get("dob") or "")
        return {
            "session_id": self.session_id,
            "patient_id": self.patient_id or "NEW_CALLER",
            "name": self.patient_record.get("name") or self.collected_data.get("name") or "",
            "masked_phone": mask_phone(phone_raw) if phone_raw else "",
            "masked_dob": mask_dob(dob_raw) if dob_raw else (self.patient_record.get("masked_dob") or ""),
            "intent": self.current_intent,
            "department": self.collected_data.get("requested_department") or "",
            "doctor_name": self.collected_data.get("doctor_name") or "",
            "appointment_slot": self.collected_data.get("appointment_slot") or self.collected_data.get("requested_date") or "",
            "token_number": self.collected_data.get("token_number") or "",
            "card_url": self.collected_data.get("card_url") or "",
            "intake_status": self.intake_status,
        }

    def _unique_message_id(self, speaker: str, raw_id: Any, text: str) -> str:
        if isinstance(raw_id, str) and raw_id.strip():
            return f"{speaker.lower()}-{raw_id.strip()}"
        self._turn_counter += 1
        digest = hashlib.sha1(f"{self.session_id}:{speaker}:{self._turn_counter}:{text}".encode("utf-8")).hexdigest()[:12]
        return f"{speaker.lower()}-{digest}"

    def _handle_acoustic_snapshot(self, snap: Any) -> None:
        self.latest_distress_score = snap.score
        self.latest_distress_tier = snap.tier
        self._schedule_event("distress", snap.to_dict())
        if snap.score > float(self.config["escalation_rules"]["acoustic_distress_red_threshold"]):
            if not self.red_locked and not self.human_taken_over:
                try:
                    asyncio.get_running_loop().create_task(
                        self._trigger_red_override(
                            reason=f"ACOUSTIC_DISTRESS_CRITICAL:{snap.score}",
                            text="[Critical acoustic distress spike detected]",
                        )
                    )
                except RuntimeError:
                    pass

    async def on_enter(self) -> None:
        """Speak the calm, compact single-sentence hospital greeting or proactive outreach script when the call starts."""
        if self.outreach_mode:
            greeting = (
                "Namaste, this is PranaLine calling from PranaCare Hospital with an important reminder "
                "about your upcoming appointment and lab report status. Would you like me to share the update now?"
            )
            await self.publish_event(
                "outreach_started",
                {"session_id": self.session_id, "patient_id": self.patient_id or "OUTREACH", "reason": "proactive_reminder"},
            )
        else:
            greeting = self.config.get(
                "greeting_script",
                "Namaste, PranaCare Hospital—I can help with appointments, lab reports, or clinic queries. How may I assist you?",
            )
        if self._activity is not None and not self.human_taken_over:
            await self.session.say(greeting, allow_interruptions=True)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def publish_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Send non-blocking telemetry events to FastAPI WebSocket broadcaster."""
        try:
            await self._http.post(
                f"{self.backend_url}/api/events/publish",
                json={
                    "event_type": event_type,
                    "session_id": self.session_id,
                    "patient_id": self.patient_id,
                    "data": data,
                },
            )
        except Exception as exc:
            logger.debug("Telemetry publish skipped (%s): %s", event_type, exc)

    def _schedule_event(self, event_type: str, data: dict[str, Any]) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.publish_event(event_type, data))
        except RuntimeError:
            pass

    async def _maybe_switch_tts_language(self, user_text: str) -> None:
        """Route caller turn language and dynamically update Sarvam TTS language/speaker in place."""
        new_lang, changed = self.language_router.route_turn(user_text, stt_language=self.last_stt_language)
        if not changed and new_lang == self.language and self._language_announced:
            return

        self.language = new_lang
        self._language_announced = True
        resolved_lang, speaker = resolve_voice_for_language(new_lang, tts_model=self.tts_model)
        if changed and self._activity is not None and getattr(self.session, "tts", None) is not None:
            tts_obj = self.session.tts
            if hasattr(tts_obj, "update_options"):
                try:
                    tts_obj.update_options(target_language_code=resolved_lang, speaker=speaker)
                    logger.info("Dynamically switched TTS voice -> %s (%s)", resolved_lang, speaker)
                except Exception as exc:
                    logger.warning("TTS update_options failed (%s): %s", resolved_lang, exc)

        self._schedule_event(
            "language_detected",
            {"active_language": resolved_lang, "language": resolved_lang, "speaker": speaker},
        )

    async def _trigger_red_override(self, reason: str, text: str, decision_obj: Any = None) -> None:
        """Hard-lock the LLM, emit SBAR Warm Whisper brief, create RED ticket, and speak scripted line."""
        if self.red_locked:
            return
        self.red_locked = True

        decision = decision_obj or evaluate_safety_gate(
            text,
            distress_score=self.latest_distress_score,
            language_hint=self.language,
            config=self.config,
        )
        if decision.tier != "RED":
            lang_key = "kn" if self.language.startswith("kn") else ("en" if self.language.startswith("en") else "hi")
            decision.tier = "RED"
            decision.hard_lock_llm = True
            decision.escalation_reason = reason
            decision.scripted_response = self.config["escalation_rules"]["red_override_scripts"][lang_key]

        sbar = build_sbar_brief(
            session_id=self.session_id,
            decision=decision,
            patient=self.patient_record or ({"patient_id": self.patient_id} if self.patient_id else None),
            collected_data=self.collected_data,
            recent_turns=self.recent_turns,
        )
        create_callback_ticket(
            patient_id=self.patient_id,
            category=decision.category.lower(),
            summary=sbar["situation"],
            urgency="RED",
            escalation_reason=decision.escalation_reason,
            collected_data=self.collected_data,
            sbar=sbar,
            session_id=self.session_id,
        )
        await self.publish_event("sbar_alert", sbar)
        await self.publish_event("journey_state", {"journey_state": "ESCALATED", "tier": "RED"})

        if self._activity is not None and not self.human_taken_over:
            await self.session.say(decision.scripted_response, allow_interruptions=False, add_to_chat_ctx=True)

    # -----------------------------------------------------------------------
    # Parallel Acoustic Distress Sidecar Tap on Incoming Audio Stream
    # -----------------------------------------------------------------------

    async def stt_node(
        self, audio: AsyncIterable[rtc.AudioFrame], model_settings: ModelSettings
    ) -> AsyncIterable[stt.SpeechEvent | str]:
        """Tap incoming caller rtc.AudioFrame chunks non-blockingly in the single STT pipeline stream (no second AudioStream)."""

        async def _tee_frames() -> AsyncIterable[rtc.AudioFrame]:
            async for frame in audio:
                snap = self.acoustic_analyzer.push_frame(frame)
                if snap is not None:
                    self._handle_acoustic_snapshot(snap)
                yield frame

        async for event in Agent.default.stt_node(self, _tee_frames(), model_settings):
            yield event

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: ModelSettings
    ) -> AsyncIterable[rtc.AudioFrame]:
        """Sanitize outgoing text chunks before synthesis so Sarvam TTS never spells out hyphenated numbers."""

        async def _sanitized_text() -> AsyncIterable[str]:
            buffer = ""
            async for chunk in text:
                if not chunk:
                    continue
                buffer += chunk
                tail_match = _TTS_TAIL_HOLD_RE.search(buffer)
                if tail_match:
                    emit = sanitize_for_tts(buffer[: tail_match.start()])
                    buffer = buffer[tail_match.start() :]
                else:
                    emit = sanitize_for_tts(buffer)
                    buffer = ""
                if emit:
                    yield emit
            if buffer:
                emit = sanitize_for_tts(buffer)
                if emit:
                    yield emit

        async for frame in Agent.default.tts_node(self, _sanitized_text(), model_settings):
            yield frame

    # -----------------------------------------------------------------------
    # Deterministic Pre-LLM Clinical Safety Gatekeeper & Language Routing
    # -----------------------------------------------------------------------

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        """Route language, switch TTS voice if needed, and enforce deterministic safety before LLM."""
        self._slots_checked_this_turn = False
        if self.human_taken_over:
            raise StopResponse()

        user_text = (new_message.text_content or "").strip()
        if not user_text:
            self.misrecognition_count += 1
            if self.misrecognition_count >= int(self.config["escalation_rules"]["misrecognition_amber_threshold"]):
                amber_dec = evaluate_safety_gate(
                    "",
                    misrecognition_count=self.misrecognition_count,
                    language_hint=self.language,
                    config=self.config,
                )
                sbar = build_sbar_brief(
                    session_id=self.session_id,
                    decision=amber_dec,
                    patient=self.patient_record or None,
                    collected_data=self.collected_data,
                    recent_turns=self.recent_turns,
                )
                create_callback_ticket(
                    patient_id=self.patient_id,
                    category="misrecognition_limit",
                    summary=sbar["situation"],
                    urgency="AMBER",
                    escalation_reason=amber_dec.escalation_reason,
                    sbar=sbar,
                    session_id=self.session_id,
                )
                await self.publish_event("sbar_alert", sbar)
                if self._activity is not None:
                    await self.session.say(amber_dec.scripted_response, allow_interruptions=True)
                raise StopResponse()
            return

        if len(user_text) >= 4:
            self.misrecognition_count = 0

        # Auto-detect caller language & dynamically update TTS voice
        await self._maybe_switch_tts_language(user_text)

        self.recent_turns.append(scrub_pii(user_text))
        if len(self.recent_turns) > 8:
            self.recent_turns = self.recent_turns[-8:]

        tool_fail = get_setting("simulate_hms_failure", "false").lower() == "true"
        decision = evaluate_safety_gate(
            user_text,
            distress_score=self.latest_distress_score,
            misrecognition_count=self.misrecognition_count,
            tool_failure=tool_fail,
            language_hint=self.language,
            config=self.config,
        )
        self.current_intent = classify_intent(user_text, decision=decision)

        self._schedule_event(
            "intent_updated",
            {"session_id": self.session_id, "intent": self.current_intent},
        )
        self._schedule_event("extracted_record", self._build_extracted_record())
        caller_msg_id = self._unique_message_id("CALLER", getattr(new_message, "id", None), user_text)
        if caller_msg_id not in self._seen_message_ids:
            self._seen_message_ids.add(caller_msg_id)
            self._schedule_event(
                "transcript",
                {
                    "message_id": caller_msg_id,
                    "speaker": "CALLER",
                    "text": scrub_pii(user_text),
                    "tier": decision.tier,
                    "intent": self.current_intent,
                    "distress_score": self.latest_distress_score,
                    "language": self.language,
                    "active_language": self.language,
                },
            )

        # RED Hard Override -> hard-lock LLM, speak exact scripted phrase, fire SBAR brief
        if decision.hard_lock_llm:
            await self._trigger_red_override(
                reason=decision.escalation_reason,
                text=user_text,
                decision_obj=decision,
            )
            raise StopResponse()

        # AMBER -> queue SBAR callback / alert while letting agent reassure & assist
        if decision.tier == "AMBER":
            sbar = build_sbar_brief(
                session_id=self.session_id,
                decision=decision,
                patient=self.patient_record or None,
                collected_data=self.collected_data,
                recent_turns=self.recent_turns,
            )
            create_callback_ticket(
                patient_id=self.patient_id,
                category=decision.category.lower(),
                summary=sbar["situation"],
                urgency="AMBER",
                escalation_reason=decision.escalation_reason,
                collected_data=self.collected_data,
                sbar=sbar,
                session_id=self.session_id,
            )
            await self.publish_event("sbar_alert", sbar)
            turn_ctx.add_message(
                role="system",
                content=(
                    f"SAFETY NOTICE: Tier=AMBER ({decision.escalation_reason}). "
                    "Acknowledge caller's concern empathetically in 1-2 short spoken sentences and confirm a priority callback ticket is logged."
                ),
            )

        # Medication / Diagnosis Trap -> reinforce strict refusal instruction
        if decision.medication_trap_detected:
            turn_ctx.add_message(
                role="system",
                content=(
                    "CLINICAL BOUNDARY: The caller asked for medication advice or a diagnosis. "
                    "Do NOT suggest any medicine, tablet, or dosage and do NOT diagnose. "
                    "State clearly that only a doctor can prescribe or diagnose, and offer to book a consultation."
                ),
            )

        # Enforce immediate NEW_CALLER registration prompt guidance before slot/report tools
        if not self.patient_id:
            turn_ctx.add_message(
                role="system",
                content=(
                    "JOURNEY STATE: NEW_CALLER (unregistered). If the caller asks to book an appointment, "
                    "check a lab report, check queue status, or start intake, ask for their full name and "
                    "mobile number (plus Date of Birth if requesting a lab report or billing status) "
                    "in ONE polite sentence BEFORE calling check_slots_tool or check_billing_and_report_status_tool. "
                    "Once provided, immediately call verify_or_register_patient_tool and proceed."
                ),
            )

        # Topic-Switch Memory Stack ("Hold That Thought")
        if self.pending_task:
            turn_ctx.add_message(
                role="system",
                content=(
                    f"PENDING TASK ON STACK: {json.dumps(self.pending_task)}. "
                    "If the caller asks an unrelated policy/FAQ question (e.g., parking, insurance, timings), "
                    "answer it via search_hospital_kb_tool with citation, then politely prompt to resume this pending task."
                ),
            )

        # Enforce strict alignment with Auto: <Language> badge (active_language)
        if self.language.startswith("kn"):
            lang_directive = (
                "ACTIVE REPLY LANGUAGE: kn-IN (Kannada). Reply strictly in Kannada script with everyday "
                "English medical/hospital words (appointment, Cardiology, token, report) in Latin script."
            )
        elif self.language.startswith("hi"):
            lang_directive = (
                "ACTIVE REPLY LANGUAGE: hi-IN (Hinglish / Hindi). Write Hindi words strictly in Devanagari script "
                "and keep everyday English medical/hospital terms (appointment, report, Cardiology, token) in Latin letters. "
                "NEVER write Romanized Hindi."
            )
        else:
            lang_directive = (
                "ACTIVE REPLY LANGUAGE: en-IN (Indian English). Reply strictly in clean, natural Indian English only. "
                "NEVER slip into Hindi, Hinglish, or Romanized Hindi phrases such as 'Theek hai' or 'aapka'."
            )
        turn_ctx.add_message(role="system", content=lang_directive)

    # -----------------------------------------------------------------------
    # Hospital Operation Function Tools (Flat Primitive Parameters Only)
    # -----------------------------------------------------------------------

    @function_tool
    async def verify_or_register_patient_tool(
        self,
        context: RunContext,
        phone: str,
        name: str = "",
        dob: str = "",
        preferred_language: str = "hi-IN",
        otp: str = "",
    ) -> str:
        """Verify an existing patient by phone plus DOB or OTP, or register a new caller."""
        self.collected_data["phone"] = phone
        if name:
            self.collected_data["name"] = name
        if dob:
            self.collected_data["dob"] = dob
        result = verify_or_register_patient(
            phone=phone,
            name=name,
            dob=dob,
            preferred_language=preferred_language or self.language,
            otp=otp or None,
            session_id=self.session_id,
        )
        if result.get("ok"):
            self.patient_id = result["patient_id"]
            self.patient_record = result
            if result.get("dob"):
                self.collected_data["dob"] = result["dob"]
            self.pending_task.pop("awaiting_registration", None)
            self._schedule_event(
                "journey_state",
                {
                    "journey_state": result["journey_state"],
                    "patient_id": self.patient_id,
                    "patient_name": result.get("name", ""),
                    "verified": True,
                },
            )
            self._schedule_event("extracted_record", self._build_extracted_record())
            self._schedule_event(
                "patients_updated",
                {"selected_patient_id": self.patient_id, "patient_id": self.patient_id},
            )
        return json.dumps(result)

    @function_tool
    async def check_slots_tool(
        self,
        context: RunContext,
        department: str,
        date: str = "today",
        doctor_name: str = "",
    ) -> str:
        """Check available doctor appointment slots for a department and date ('today', 'tomorrow', or YYYY-MM-DD)."""
        self.collected_data["requested_department"] = department
        self.collected_data["requested_date"] = date
        if doctor_name:
            self.collected_data["doctor_name"] = doctor_name
        result = check_slots(department=department, date=date, doctor_name=doctor_name)
        self._slots_checked_this_turn = True
        if result.get("resolved_doctor"):
            self.collected_data["doctor_name"] = result["resolved_doctor"]
        elif result.get("slots"):
            self.collected_data["doctor_name"] = result["slots"][0]["doctor_name"]
        if result.get("resolved_department"):
            self.collected_data["requested_department"] = result["resolved_department"]
        self.pending_task = {
            "task": "appointment_booking",
            "department": self.collected_data.get("requested_department", department),
            "date": date,
            "doctor_name": self.collected_data.get("doctor_name", ""),
        }
        if self.patient_id and self.patient_record.get("journey_state") == "VERIFIED":
            self._schedule_event(
                "journey_state",
                {"journey_state": "PRE_VISIT_INTAKE", "patient_id": self.patient_id},
            )
        self._schedule_event("extracted_record", self._build_extracted_record())
        return json.dumps(result)

    @function_tool
    async def record_pre_visit_intake_tool(
        self,
        context: RunContext,
        visit_type: str,
        intake_notes: str = "",
    ) -> str:
        """Record pre-visit intake details (first-time vs follow-up, referral or symptom note) before booking a slot."""
        if not self.patient_id:
            return json.dumps({"ok": False, "message": "Please verify or register the patient first."})
        result = save_pre_visit_intake(
            patient_id=self.patient_id,
            visit_type=visit_type,
            intake_notes=intake_notes,
            session_id=self.session_id,
        )
        if result.get("ok"):
            self.intake_status = f"{visit_type.strip()} ({intake_notes.strip() or 'Verified'})"
            self.collected_data["intake_status"] = self.intake_status
            if self.pending_task:
                self.pending_task["intake_completed"] = True
            self._schedule_event(
                "journey_state",
                {"journey_state": "PRE_VISIT_INTAKE", "patient_id": self.patient_id},
            )
            self._schedule_event("extracted_record", self._build_extracted_record())
        return json.dumps(result)

    @function_tool
    async def book_or_reschedule_appointment_tool(
        self,
        context: RunContext,
        slot_id: str,
        action: str = "book",
        reason: str = "",
    ) -> str:
        """Book or reschedule an appointment for the verified patient using a slot_id (returns immediately; card/audio build in background)."""
        if not self.patient_id:
            return json.dumps(
                {"ok": False, "message": "Please verify or register the patient first before booking."}
            )
        if self._slots_checked_this_turn:
            return json.dumps(
                {
                    "ok": False,
                    "confirmation_required": True,
                    "message": (
                        "Present 2-3 specific doctor and time-slot options to the caller first and wait for "
                        "their explicit choice of doctor (or 'any doctor') and time before calling this tool."
                    ),
                }
            )
        self.collected_data["slot_id"] = slot_id
        self.collected_data["reason"] = reason
        result = book_or_reschedule_appointment(
            patient_id=self.patient_id,
            slot_id=slot_id,
            action=action,
            reason=reason,
            session_id=self.session_id,
        )
        if result.get("simulated_failure"):
            self.last_tool_failed = True
            self._schedule_event(
                "sbar_alert",
                {
                    "session_id": self.session_id,
                    "urgency": "AMBER",
                    "escalation_reason": "SIMULATED_HMS_TOOL_FAILURE",
                    "summary": f"HMS tool failure during {action} for {self.patient_id}; callback {result['ticket_id']} created.",
                    "collected_data": result.get("collected_data", {}),
                    "recommendation": "Confirm appointment slot manually and call patient back.",
                },
            )
        elif result.get("ok"):
            self.pending_task.clear()
            self.collected_data["doctor_name"] = result["doctor_name"]
            self.collected_data["requested_department"] = result["department"]
            self.collected_data["appointment_slot"] = f"{result['appointment_date']} {result['appointment_time']}"
            self.collected_data["token_number"] = result["token_number"]
            self.collected_data["card_url"] = result["card_url"]
            if self.intake_status == "Pending":
                self.intake_status = result.get("prep_instructions", "Confirmed")
            self._schedule_event("extracted_record", self._build_extracted_record())
            self._schedule_event(
                "patients_updated",
                {"selected_patient_id": self.patient_id, "patient_id": self.patient_id},
            )
            self._schedule_event(
                "journey_state",
                {
                    "journey_state": "BOOKED",
                    "patient_id": self.patient_id,
                    "appointment_id": result["appointment_id"],
                    "token_number": result["token_number"],
                    "journey_card_url": result["card_url"],
                    "card_url": result["card_url"],
                },
            )
            self._schedule_event(
                "journey_card",
                {
                    "appointment_id": result["appointment_id"],
                    "patient_id": self.patient_id,
                    "patient_name": self.patient_record.get("name", "Patient"),
                    "doctor_name": result["doctor_name"],
                    "department": result["department"],
                    "appointment_date": result["appointment_date"],
                    "appointment_time": result["appointment_time"],
                    "token_number": result["token_number"],
                    "fasting_required": result["fasting_required"],
                    "prep_instructions": result["prep_instructions"],
                    "language": self.language,
                    "card_url": result["card_url"],
                    "journey_card_url": result["card_url"],
                    "audio_recap_url": None,
                    "recap_audio_url": None,
                    "audio_generating": True,
                },
            )
        return json.dumps(result)

    @function_tool
    async def check_queue_status_tool(
        self,
        context: RunContext,
        department: str = "",
    ) -> str:
        """Check live OPD queue token position and estimated wait time."""
        result = check_queue_status(department=department, patient_id=self.patient_id)
        if result.get("ok") and self.patient_id and result.get("token_number"):
            self._schedule_event(
                "journey_state",
                {"journey_state": "IN_HOSPITAL", "patient_id": self.patient_id},
            )
        return json.dumps(result)

    @function_tool
    async def check_billing_and_report_status_tool(self, context: RunContext) -> str:
        """Check lab/radiology reports and billing/TPA status. Requires prior identity verification."""
        if not self.patient_id:
            return json.dumps(
                {
                    "ok": False,
                    "error": "IDENTITY_VERIFICATION_REQUIRED",
                    "message": "Please verify registered phone number plus DOB or OTP before checking reports or billing.",
                }
            )
        result = check_billing_and_report_status(patient_id=self.patient_id, session_id=self.session_id)
        return json.dumps(result)

    @function_tool
    async def log_post_visit_followup_tool(
        self,
        context: RunContext,
        notes: str,
        trigger_reminder: bool = True,
    ) -> str:
        """Log post-visit recovery/discharge follow-up notes and trigger a reminder callback."""
        if not self.patient_id:
            return json.dumps({"ok": False, "message": "Please verify patient identity first."})
        result = log_post_visit_followup(
            patient_id=self.patient_id,
            notes=notes,
            trigger_reminder=trigger_reminder,
            session_id=self.session_id,
        )
        if result.get("ok"):
            await self.publish_event(
                "journey_state",
                {"journey_state": "POST_VISIT_FOLLOWUP", "patient_id": self.patient_id},
            )
        return json.dumps(result)

    @function_tool
    async def create_callback_ticket_tool(
        self,
        context: RunContext,
        category: str,
        summary: str,
        urgency: str = "AMBER",
        escalation_reason: str = "STAFF_CALLBACK_REQUESTED",
    ) -> str:
        """Create a staff callback ticket for unresolved queries, billing disputes, or follow-ups."""
        result = create_callback_ticket(
            patient_id=self.patient_id,
            category=category,
            summary=summary,
            urgency=urgency,
            escalation_reason=escalation_reason,
            collected_data=self.collected_data,
            session_id=self.session_id,
        )
        return json.dumps(result)

    @function_tool
    async def search_hospital_kb_tool(self, context: RunContext, query: str) -> str:
        """Search approved PranaCare hospital policies, OPD timings, fasting/scan prep, and billing/insurance FAQs."""
        result = search_hospital_kb(query=query)
        return json.dumps(result)


async def entrypoint(ctx: JobContext) -> None:
    """LiveKit worker entrypoint for each incoming PranaLine voice call room."""
    seed_db()
    await ctx.connect()

    backend_url = os.getenv("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
    raw_room_name = getattr(ctx.room, "name", None)
    room_name = raw_room_name if isinstance(raw_room_name, str) and raw_room_name.strip() else "pranaline-console"
    language = os.getenv("DEFAULT_CALL_LANGUAGE", "auto")
    patient_id = ""
    outreach_mode = False

    remote_participants = getattr(ctx.room, "remote_participants", None)
    if isinstance(remote_participants, dict):
        for participant in remote_participants.values():
            raw_meta = getattr(participant, "metadata", None)
            if isinstance(raw_meta, str) and raw_meta.strip():
                try:
                    meta = json.loads(raw_meta)
                    language = meta.get("language", language)
                    patient_id = meta.get("patient_id", patient_id)
                    outreach_mode = bool(meta.get("outreach_mode", outreach_mode))
                except json.JSONDecodeError:
                    pass

    agent = PranaLineReceptionist(
        session_id=room_name,
        language=language,
        backend_url=backend_url,
        patient_id=patient_id,
        outreach_mode=outreach_mode,
    )

    tts_model = os.getenv("SARVAM_TTS_MODEL", "bulbul:v4-flash").strip() or "bulbul:v4-flash"
    init_lang, init_speaker = resolve_voice_for_language(agent.language, tts_model=tts_model)

    stt_engine = create_stt_provider(language=language)
    tts_engine = sarvam.TTS(
        target_language_code=init_lang,
        model=tts_model,
        speaker=init_speaker,
        temperature=0.3,
        pace=0.95,
        min_buffer_size=40,
        max_chunk_length=150,
    )
    llm_engine = await asyncio.to_thread(create_llm_provider)

    use_silero = os.getenv("SARVAM_USE_SILERO_VAD", "false").strip().lower() == "true"
    if use_silero:
        from livekit.plugins import silero

        session = AgentSession(
            stt=stt_engine,
            llm=llm_engine,
            tts=tts_engine,
            vad=silero.VAD.load(),
            aec_warmup_duration=3.0,
            turn_handling={
                "turn_detection": "vad",
                "endpointing": {"min_delay": 0.2},
                "interruption": {
                    "enabled": True,
                    "mode": "adaptive",
                    "min_duration": 0.8,
                    "min_words": 2,
                    "false_interruption_timeout": 1.5,
                    "resume_false_interruption": True,
                },
                "preemptive_generation": {"enabled": True},
            },
        )
    else:
        # With vad=None + turn_detection="stt", min_duration/min_words filter coughs & bleed cleanly
        session = AgentSession(
            stt=stt_engine,
            llm=llm_engine,
            tts=tts_engine,
            vad=None,
            aec_warmup_duration=3.0,
            turn_handling={
                "turn_detection": "stt",
                "endpointing": {"min_delay": 0.2},
                "interruption": {
                    "enabled": True,
                    "min_duration": 0.8,
                    "min_words": 2,
                    "false_interruption_timeout": 1.5,
                    "resume_false_interruption": True,
                },
                "preemptive_generation": {"enabled": True},
            },
        )

    # Track per-turn latency metrics (STT/EOU, LLM TTFT, TTS TTFB, E2E) and stream to Supervisor Console
    turn_latency: dict[str, float | None] = {
        "stt_ms": None,
        "llm_ms": None,
        "tts_ms": None,
        "e2e_ms": None,
    }
    stt_turn_end_ts: float | None = None

    def _emit_latency() -> None:
        parts = [v for k, v in turn_latency.items() if k in {"stt_ms", "llm_ms", "tts_ms"} and v is not None]
        turn_latency["e2e_ms"] = round(sum(parts), 1) if parts else None
        agent._schedule_event("latency", dict(turn_latency))

    @session.on("user_state_changed")
    def _on_user_state_changed(ev: Any) -> None:
        nonlocal stt_turn_end_ts
        old_s = getattr(ev, "old_state", None)
        new_s = getattr(ev, "new_state", None)
        if old_s == "speaking" and new_s == "listening":
            stt_turn_end_ts = time.perf_counter()
        elif new_s == "speaking":
            stt_turn_end_ts = None

    @session.on("user_input_transcribed")
    def _on_transcribed(ev: Any) -> None:
        nonlocal stt_turn_end_ts
        if getattr(ev, "is_final", False):
            if getattr(ev, "language", None):
                agent.last_stt_language = str(ev.language)
            if stt_turn_end_ts is not None:
                measured_ms = round(max(15.0, (time.perf_counter() - stt_turn_end_ts) * 1000.0), 1)
                turn_latency["stt_ms"] = measured_ms
                stt_turn_end_ts = None
                _emit_latency()

    @session.on("metrics_collected")
    def _on_metrics(ev: Any) -> None:
        m = getattr(ev, "metrics", ev)
        if isinstance(m, metrics.EOUMetrics):
            stt_delay = float(getattr(m, "transcription_delay", 0.0) or 0.0)
            eou_delay = float(getattr(m, "end_of_utterance_delay", 0.0) or 0.0)
            turn_latency["stt_ms"] = round((stt_delay + eou_delay) * 1000.0, 1)
            _emit_latency()
        elif isinstance(m, metrics.STTMetrics):
            dur = float(getattr(m, "duration", 0.0) or 0.0)
            acq = float(getattr(m, "acquire_time", 0.0) or 0.0)
            if dur > 0:
                turn_latency["stt_ms"] = round(dur * 1000.0, 1)
                _emit_latency()
            elif turn_latency["stt_ms"] is None and acq > 0:
                turn_latency["stt_ms"] = round(acq * 1000.0, 1)
                _emit_latency()
        elif isinstance(m, metrics.LLMMetrics):
            ttft = float(getattr(m, "ttft", -1.0))
            dur = float(getattr(m, "duration", 0.0) or 0.0)
            val = ttft if ttft >= 0 else dur
            turn_latency["llm_ms"] = round(val * 1000.0, 1)
            _emit_latency()
        elif isinstance(m, metrics.TTSMetrics):
            ttfb = float(getattr(m, "ttfb", -1.0))
            dur = float(getattr(m, "duration", 0.0) or 0.0)
            val = ttfb if ttfb >= 0 else dur
            turn_latency["tts_ms"] = round(val * 1000.0, 1)
            _emit_latency()

    @session.on("error")
    def _on_error(ev: Any) -> None:
        err = getattr(ev, "error", ev)
        src = getattr(ev, "source", "pipeline")
        tb = ""
        if isinstance(err, BaseException) and err.__traceback__ is not None:
            tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        logger.error("AgentSession error from %s: %r\n%s", src, err, tb)
        agent._schedule_event(
            "transcript",
            {
                "speaker": "SYSTEM",
                "text": f"Voice pipeline error ({type(src).__name__}): {err!r}",
                "tier": "AMBER",
            },
        )

    @session.on("conversation_item_added")
    def _on_item_added(ev: Any) -> None:
        item = getattr(ev, "item", None)
        if item and getattr(item, "role", "") == "assistant":
            item_metrics = getattr(item, "metrics", None)
            if item_metrics:
                if item_metrics.get("transcription_delay") is not None:
                    t_del = float(item_metrics.get("transcription_delay") or 0.0)
                    e_del = float(item_metrics.get("end_of_turn_delay") or 0.0)
                    turn_latency["stt_ms"] = round((t_del + e_del) * 1000.0, 1)
                if item_metrics.get("llm_node_ttft") is not None:
                    turn_latency["llm_ms"] = round(float(item_metrics["llm_node_ttft"]) * 1000.0, 1)
                if item_metrics.get("tts_node_ttfb") is not None:
                    turn_latency["tts_ms"] = round(float(item_metrics["tts_node_ttfb"]) * 1000.0, 1)
                _emit_latency()

            text = getattr(item, "text_content", "") or ""
            if text:
                agent_msg_id = agent._unique_message_id("AGENT", getattr(item, "id", None), text)
                if agent_msg_id not in agent._seen_message_ids:
                    agent._seen_message_ids.add(agent_msg_id)
                    agent._schedule_event(
                        "transcript",
                        {
                            "message_id": agent_msg_id,
                            "speaker": "AGENT",
                            "text": scrub_pii(text),
                            "tier": "RED" if agent.red_locked else agent.latest_distress_tier,
                            "stt_ms": turn_latency.get("stt_ms"),
                            "llm_ms": turn_latency.get("llm_ms"),
                            "tts_ms": turn_latency.get("tts_ms"),
                            "e2e_ms": turn_latency.get("e2e_ms"),
                            "distress_score": agent.latest_distress_score,
                            "language": agent.language,
                            "active_language": agent.language,
                        },
                    )

    @ctx.room.on("data_received")
    def _on_data(packet: rtc.DataPacket) -> None:
        try:
            msg = json.loads(packet.data.decode("utf-8"))
            if msg.get("type") == "takeover" and msg.get("human_taken_over"):
                agent.human_taken_over = True
                session.interrupt()
        except Exception:
            pass

    async def _poll_takeover_state() -> None:
        try:
            while not agent.human_taken_over:
                await asyncio.sleep(1.5)
                try:
                    resp = await agent._http.get(f"{backend_url}/api/sessions/{room_name}")
                    if resp.status_code == 200 and resp.json().get("human_taken_over"):
                        agent.human_taken_over = True
                        session.interrupt()
                        break
                except Exception:
                    pass
        except asyncio.CancelledError:
            pass

    takeover_task = asyncio.create_task(_poll_takeover_state())

    async def _shutdown() -> None:
        takeover_task.cancel()
        await agent.aclose()

    ctx.add_shutdown_callback(_shutdown)

    # session.start automatically invokes PranaLineReceptionist.on_enter() to speak the greeting
    await session.start(agent=agent, room=ctx.room)


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
