"""Automatic multilingual turn-level language detection and TTS voice switching."""

from __future__ import annotations

import re

from backend.database import load_hospital_config
from backend.safety import detect_language_hint

SUPPORTED_LANG_CODES = {"en-IN", "hi-IN", "kn-IN"}

VOICE_MAP_BULBUL_V4: dict[str, str] = {
    "en-IN": "ishita_en_customer",
    "hi-IN": "ritu_hi_customer",
    "kn-IN": "chaitra_kn_conversation",
}

VOICE_MAP_BULBUL_V3: dict[str, str] = {
    "en-IN": "ishita",
    "hi-IN": "ritu",
    "kn-IN": "kavitha",
}

_KANNADA_RE = re.compile(r"[\u0C80-\u0CFF]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_WORD_RE = re.compile(r"[^\s.,!?;:\"'()\-]+")

_BASE_PROPER_AND_TITLE_WORDS = {
    "dr",
    "doctor",
    "mr",
    "mrs",
    "ms",
    "sri",
    "shri",
    "smt",
    "prof",
    "pranacare",
    "pranaline",
    "hospital",
    "arjun",
    "mehta",
    "ananya",
    "iyer",
    "suresh",
    "kulkarni",
    "deepak",
    "sharma",
    "priya",
    "nambiar",
    "rohit",
    "joshi",
    "meera",
    "krishnan",
    "aditya",
    "verma",
    "ramesh",
    "lakshmi",
    "devi",
    "kavya",
    "menon",
}


def _load_proper_noun_tokens() -> set[str]:
    tokens = set(_BASE_PROPER_AND_TITLE_WORDS)
    try:
        cfg = load_hospital_config()
        for doc in cfg.get("doctors", []):
            for tok in _WORD_RE.findall(str(doc.get("name", "")).lower()):
                tokens.add(tok)
    except Exception:
        pass
    return tokens


_PROPER_NOUN_TOKENS = _load_proper_noun_tokens()


def _meaningful_non_name_words(words: list[str]) -> list[str]:
    out: list[str] = []
    for w in words:
        low = w.lower()
        if low.isdigit() or len(low) <= 1:
            continue
        if low in _PROPER_NOUN_TOKENS:
            continue
        out.append(w)
    return out


def normalize_bcp47(code: str | None, fallback: str = "en-IN") -> str:
    """Normalize short or full language tags to en-IN / hi-IN / kn-IN."""
    if not code:
        return fallback
    c = str(code).strip().lower()
    if c in {"auto", "unknown", ""}:
        return fallback
    if c.startswith("kn"):
        return "kn-IN"
    if c.startswith("hi"):
        return "hi-IN"
    if c.startswith("en"):
        return "en-IN"
    return fallback


def resolve_voice_for_language(language: str, tts_model: str = "bulbul:v4-flash") -> tuple[str, str]:
    """Return (normalized_bcp47, valid_speaker) for the configured Sarvam TTS model."""
    lang = normalize_bcp47(language, fallback="en-IN")
    if tts_model == "bulbul:v3":
        return lang, VOICE_MAP_BULBUL_V3[lang]
    return lang, VOICE_MAP_BULBUL_V4[lang]


class LanguageRouter:
    """
    Stateful per-call language router that avoids flapping on short backchannels (< 3 words)
    and prioritizes script detection -> STT-detected language -> Romanized token fallback.
    """

    def __init__(self, initial_language: str = "en-IN") -> None:
        self.current_language: str = normalize_bcp47(initial_language, fallback="en-IN")

    @property
    def active_language(self) -> str:
        return self.current_language

    def route_turn(self, text: str, stt_language: str | None = None) -> tuple[str, bool]:
        """
        Inspect finalized caller turn text + STT language metadata.
        Returns (target_bcp47_language, language_changed).
        Keeps active_language locked on < 3 meaningful non-name words or proper-noun-only turns
        (e.g., "Dr. Arjun Mehta", "ok", "haan").
        """
        cleaned = (text or "").strip()
        words = _WORD_RE.findall(cleaned)

        # 1. Explicit Unicode script always signals caller's written/spoken script clearly
        if _KANNADA_RE.search(cleaned):
            detected = "kn-IN"
            changed = detected != self.current_language
            self.current_language = detected
            return detected, changed
        if _DEVANAGARI_RE.search(cleaned):
            detected = "hi-IN"
            changed = detected != self.current_language
            self.current_language = detected
            return detected, changed

        # 2. Do not flip language on short replies, backchannels, or proper nouns like "Dr. Arjun Mehta"
        meaningful_words = _meaningful_non_name_words(words)
        if len(words) < 3 or len(meaningful_words) < 3:
            return self.current_language, False

        # 3. Check STT-detected language code if available and non-auto
        stt_norm = None
        if stt_language and str(stt_language).strip().lower() not in {"auto", "unknown"}:
            stt_norm = normalize_bcp47(stt_language, fallback="")
            if stt_norm not in SUPPORTED_LANG_CODES:
                stt_norm = None

        if stt_norm:
            detected = stt_norm
        else:
            # 4. Fallback to Romanized Hinglish/Kanglish/English token classifier
            short_hint = detect_language_hint(cleaned, fallback=self.current_language)
            detected = normalize_bcp47(short_hint, fallback=self.current_language)

        changed = detected != self.current_language
        self.current_language = detected
        return detected, changed
