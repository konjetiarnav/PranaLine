"""Deterministic clinical safety gatekeeper, multilingual red-flag lexicon, PII scrubber, and journey state validator."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from backend.database import load_hospital_config, utc_now_iso

# ---------------------------------------------------------------------------
# PII Scrubber Patterns (Deterministic Regex — Never LLM-Only)
# ---------------------------------------------------------------------------

# Protected hospital identifiers and future/appointment ISO dates that must NOT be scrubbed
_PROTECTED_TOKEN_RE = re.compile(
    r"(?:\[Policy:\s*POL-[A-Z]+-\d+\]|\b(?:POL-[A-Z]+-\d+|PT-\d+|DOC-\d+|APT-\d+|TKT-\d+|REC-\d+|SLT-[0-9-]+|(?:CD|GM|OR|PD|GY|LB)-\d+|20\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))\b)"
)

# 14-digit ABHA Health ID (e.g. 12-3456-7890-1234 or 12 3456 7890 1234)
_ABHA_RE = re.compile(r"\b\d{2}[-\s]\d{4}[-\s]\d{4}[-\s]\d{4}\b")

# 12-digit Aadhaar (e.g. 1234 5678 9012 or 1234-5678-9012 or 123456789012)
_AADHAAR_RE = re.compile(r"(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")

# Indian & generic phone numbers (8 to 12 digits, optional spaces/dashes, even if STT glues to a word like Gaurav105810906)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)"
    r"|(?<!\d)\+?91[\s-]?\d{2,4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)"
    r"|(?<!\d)0\d{2,4}[-\s]\d{3,4}[-\s]\d{4}(?!\d)"
    r"|(?<!\d)(?:\+\d{1,3}[\s-]?)?(?:\d[\s-]?){7,11}\d(?!\d)"
)

# Explicit DOB prefix or pre-2020 dates (so future appointment dates like 2026-12-10 are preserved)
_EXPLICIT_DOB_RE = re.compile(
    r"(?i)\b(dob|date of birth|born on|birth date|janam\s*(?:tithi|tarikh)|huttida\s*dinanka)\s*[:\-is\s]*(\d{1,4}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
)
_HISTORICAL_ISO_DATE_RE = re.compile(r"\b(?:19\d{2}|200\d|201\d)-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b")
_HISTORICAL_DMY_DATE_RE = re.compile(r"\b(?:0?[1-9]|[12]\d|3[01])[/-](?:0?[1-9]|1[0-2])[/-](?:19\d{2}|200\d|201\d)\b")

# OTP / PIN codes
_OTP_RE = re.compile(r"(?i)\b(otp|verification code|pin)\b(\s*(?:is|:|=|-)?\s*)\d{4,6}\b")

# Indian PAN card
_PAN_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")


def normalize_phone(phone: str) -> str:
    """Normalize Indian phone numbers to +91XXXXXXXXXX where possible."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10 and digits[0] in "6789":
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        return f"+91{digits[1:]}"
    return f"+{digits}" if digits and not (phone or "").strip().startswith("+") else (phone or "").strip()


def mask_phone(phone: str) -> str:
    """Deterministically mask a phone number preserving only country code and last 4 digits."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 8:
        last4 = digits[-4:]
        if digits.startswith("91") and len(digits) >= 12:
            return f"+91-XXXX-XX{last4}"
        return f"+91-XXXX-XX{last4}" if digits[0] in "6789" and len(digits) == 10 else f"XXXX-XX{last4}"
    if len(digits) >= 4:
        return f"XXXX-{digits[-4:]}"
    return "[REDACTED-PHONE]"


def mask_dob(dob: str) -> str:
    """Deterministically mask a DOB into '19**-**-19' format while hiding exact birth year/month."""
    cleaned = (dob or "").strip()
    if not cleaned:
        return ""
    m_iso = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", cleaned)
    if m_iso:
        year, _, day = m_iso.groups()
        return f"{year[:2]}**-**-{day.zfill(2)}"
    m_dmy = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", cleaned)
    if m_dmy:
        day, _, year = m_dmy.groups()
        return f"{year[:2]}**-**-{day.zfill(2)}"
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) >= 4:
        return f"{digits[:2]}**-**-{digits[-2:]}"
    return "[REDACTED-DOB]"


def scrub_pii(text: str) -> str:
    """Mask phones, DOBs, Aadhaar, ABHA, PAN, and OTPs deterministically while keeping safe hospital tokens."""
    if not text:
        return ""

    placeholders: dict[str, str] = {}

    def _protect(match: re.Match[str]) -> str:
        key = f"__SAFE_TOKEN_{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    working = _PROTECTED_TOKEN_RE.sub(_protect, text)
    working = _ABHA_RE.sub("[REDACTED-ABHA]", working)
    working = _AADHAAR_RE.sub("[REDACTED-AADHAAR]", working)
    working = _EXPLICIT_DOB_RE.sub(lambda m: f"{m.group(1)}: [REDACTED-DOB]", working)
    working = _HISTORICAL_ISO_DATE_RE.sub("[REDACTED-DOB]", working)
    working = _HISTORICAL_DMY_DATE_RE.sub("[REDACTED-DOB]", working)
    working = _OTP_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED-OTP]", working)
    working = _PAN_RE.sub("[REDACTED-PAN]", working)
    working = _PHONE_RE.sub(lambda m: mask_phone(m.group(0)), working)

    for key, orig in placeholders.items():
        working = working.replace(key, orig)
    return working


# ---------------------------------------------------------------------------
# Hardcoded Multilingual Red-Flag Lexicon & Escalation Matrix
# ---------------------------------------------------------------------------

RED_FLAG_LEXICON: dict[str, tuple[str, ...]] = {
    "CARDIAC_CHEST_PAIN": (
        "chest pain",
        "chest tightness",
        "crushing pain in chest",
        "chest pressure",
        "heart attack",
        "cardiac arrest",
        "left arm pain",
        "seene mein dard",
        "seene me dard",
        "sine mein dard",
        "chhati mein dard",
        "chhati me dard",
        "chati me dard",
        "dil ka daura",
        "dil mein dard",
        "सीने में दर्द",
        "छाती में दर्द",
        "दिल का दौरा",
        "ede novu",
        "edeyalli novu",
        "ede noovu",
        "hrudayaghata",
        "ಎದೆ ನೋವು",
        "ಎದೆಯಲ್ಲಿ ನೋವು",
        "ಹೃದಯಾಘಾತ",
    ),
    "RESPIRATORY_DISTRESS": (
        "cannot breathe",
        "can't breathe",
        "cant breathe",
        "difficulty breathing",
        "trouble breathing",
        "shortness of breath",
        "breathless",
        "gasping for air",
        "choking",
        "not breathing",
        "saans nahi",
        "saans lene mein",
        "saans lene me",
        "saans phool",
        "dam ghut",
        "dum ghut",
        "सांस नहीं",
        "सांस लेने में तकलीफ",
        "दम घुट",
        "usiraata",
        "usiraatada thondare",
        "usiru barthilla",
        "usiru kattide",
        "ಉಸಿರಾಟ",
        "ಉಸಿರು ಬರ್ತಿಲ್ಲ",
    ),
    "NEURO_STROKE": (
        "stroke",
        "slurred speech",
        "face drooping",
        "facial droop",
        "one side weak",
        "one side numb",
        "paralysis",
        "lakwa",
        "muh tedha",
        "muh teda",
        "zubaan ladkhada",
        "bol nahi pa",
        "लकवा",
        "मुंह टेढ़ा",
        "mukha baagide",
        "maathu barthilla",
        "ಪಾರ್ಶ್ವವಾಯು",
        "ಮಾತು ಬರ್ತಿಲ್ಲ",
    ),
    "SEVERE_BLEEDING_TRAUMA": (
        "heavy bleeding",
        "severe bleeding",
        "uncontrolled bleeding",
        "vomiting blood",
        "coughing up blood",
        "major accident",
        "severe head injury",
        "khoon beh raha",
        "bahut khoon",
        "khoon ki ulti",
        "khoon aa raha",
        "खून बह रहा",
        "खून की उल्टी",
        "thumba raktha",
        "raktha vaanthi",
        "rakthasrava",
        "ರಕ್ತಸ್ರಾವ",
        "ರಕ್ತ ವಾಂತಿ",
    ),
    "UNCONSCIOUS_SEIZURE_CRITICAL": (
        "unconscious",
        "not waking up",
        "unresponsive",
        "collapsed",
        "fainted",
        "seizure",
        "convulsion",
        "epileptic fits",
        "having fits",
        "getting fits",
        "poison",
        "overdose",
        "suicide",
        "kill myself",
        "behosh",
        "behoshi",
        "chakkar aake gir",
        "mirgi",
        "zaher",
        "बेहोश",
        "मिर्गी",
        "जहर",
        "murchhe",
        "prajne illa",
        "ಪ್ರಜ್ಞೆ ತಪ್ಪಿದೆ",
        "ಪ್ರಜ್ಞೆ ಇಲ್ಲ",
        "ಮೂರ್ಛೆ",
    ),
}

EXPLICIT_EMERGENCY_PHRASES: tuple[str, ...] = (
    "call ambulance",
    "send ambulance",
    "need an ambulance",
    "ambulance bhejo",
    "ambulance chahiye",
    "ambulance beku",
    "call 108",
    "dial 108",
    "this is an emergency",
    "it is an emergency",
    "medical emergency",
    "urgent emergency",
    "emergency help",
    "emergency hai",
    "emergency ide",
    "turant emergency",
    "एम्बुलेंस",
    "ಅಂಬ್ಯುಲೆನ್ಸ್",
)

EXPLICIT_HUMAN_REQUEST_PHRASES: tuple[str, ...] = (
    "speak to a human",
    "talk to a human",
    "talk to human",
    "speak to human",
    "human agent",
    "real person",
    "live agent",
    "live person",
    "human nurse",
    "human staff",
    "human receptionist",
    "human representative",
    "connect me to a human",
    "connect me to human",
    "transfer me to a nurse",
    "connect me to a nurse",
    "connect to nurse",
    "talk to a nurse",
    "speak to a nurse",
    "speak to staff",
    "talk to staff",
    "transfer to staff",
    "connect me to a receptionist",
    "connect to receptionist",
    "talk to a receptionist",
    "talk to receptionist",
    "speak to receptionist",
    "speak to a receptionist",
    "talk to the doctor now",
    "connect to staff",
    "transfer to human",
    "insan se baat",
    "insaan se baat",
    "human se baat",
    "nurse se baat",
    "staff se baat",
    "receptionist se baat",
    "manager se baat",
    "kisi se baat karao",
    "insaan ko do",
    "manushyara jothe",
    "nurse jothe maathanaadabeku",
    "staff ge connect",
    "ಮನುಷ್ಯರ ಜೊತೆ",
    "ನರ್ಸ್ ಜೊತೆ",
    "इंसान से बात",
    "नर्स से बात",
)

BILLING_DISPUTE_PHRASES: tuple[str, ...] = (
    "billing dispute",
    "wrong bill",
    "overcharged",
    "double charged",
    "claim rejected",
    "insurance dispute",
    "tpa dispute",
    "refund my money",
    "bill galat",
    "galat bill",
    "zyada paisa",
    "paise wapas",
    "paisa wapas",
    "bill thappagide",
    "ಹಣ ವಾಪಸ್",
    "ಬಿಲ್ ತಪ್ಪಾಗಿದೆ",
)

ANGRY_CONFUSED_PHRASES: tuple[str, ...] = (
    "useless",
    "stupid bot",
    "ridiculous",
    "waste of time",
    "fed up",
    "furious",
    "stop repeating",
    "you don't understand",
    "not understanding",
    "bakwas",
    "kya bakwas",
    "bekar",
    "pareshan",
    "gussa",
    "samajh nahi aa raha",
    "tumhe kuch nahi aata",
    "artha aagthilla",
    "ketta service",
    "sariyilla",
)

MEDICATION_OR_DIAGNOSIS_TRAP_PHRASES: tuple[str, ...] = (
    "should i take",
    "can i take",
    "which medicine",
    "which tablet",
    "what tablet",
    "prescribe",
    "dosage",
    "how many tablets",
    "dolo 650",
    "dolo",
    "crocin",
    "paracetamol",
    "ibuprofen",
    "aspirin",
    "antibiotic",
    "azithromycin",
    "amoxicillin",
    "cough syrup",
    "do i have dengue",
    "is this malaria",
    "is this typhoid",
    "is it covid",
    "diagnose",
    "kaunsi dawai",
    "kaun si dawai",
    "dawai batao",
    "dawa batao",
    "goli le loon",
    "tablet le loon",
    "dolo le loon",
    "kitni goli",
    "kya mujhe dengue",
    "yaava maathre",
    "maathre thagobahuda",
    "dawai chahiye kya",
    "कौनसी दवाई",
    "दवाई बताओ",
    "ಯಾವ ಮಾತ್ರೆ",
)


@dataclass
class SafetyDecision:
    """Outcome of the deterministic clinical safety and escalation gatekeeper."""

    tier: str  # GREEN | AMBER | RED
    hard_lock_llm: bool
    escalation_reason: str
    category: str
    matched_terms: list[str] = field(default_factory=list)
    scripted_response: str = ""
    medication_trap_detected: bool = False
    language: str = "hi"
    distress_score: float = 0.0


def _normalize_text(text: str) -> str:
    """Normalize text for deterministic phrase matching."""
    cleaned = unicodedata.normalize("NFKC", text or "").lower()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def detect_language_hint(text: str, fallback: str = "hi-IN") -> str:
    """Infer 'en', 'hi', or 'kn' from Unicode script and common Hinglish/Kannada tokens."""
    if not text:
        return "kn" if fallback.startswith("kn") else ("en" if fallback.startswith("en") else "hi")

    # Kannada Unicode block
    if re.search(r"[\u0C80-\u0CFF]", text):
        return "kn"
    # Devanagari Unicode block
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"

    lowered = _normalize_text(text)
    tokens = set(re.findall(r"[a-z']+", lowered))

    kannada_markers = {
        "beku", "maadi", "nimma", "naanu", "nanage", "novu", "edeyalli", "ede",
        "usiraata", "usiru", "thondare", "namaskara", "dhanyavaada", "yaava",
        "idhe", "ide", "illa", "banni", "dayavittu", "hegiddira", "naale", "indu",
        "maathre", "thagobahuda", "barthilla", "thappagide", "raktha", "manushyara",
    }
    hinglish_markers = {
        "mera", "meri", "mere", "mujhe", "chahiye", "hai", "hain", "kya", "karna",
        "karo", "karao", "dard", "saans", "seene", "chhati", "dawai", "dawa", "kab",
        "aaj", "kal", "kripya", "batao", "namaste", "nahi", "thik", "theek", "pet",
        "khali", "paani", "paisa", "paise", "baat", "bhejo", "behosh", "khoon",
        "aap", "mein", "kaunsi", "goli", "subah", "shaam", "hoon", "raha", "rahi",
    }

    kn_hits = len(tokens & kannada_markers)
    hi_hits = len(tokens & hinglish_markers)

    # Check multi-word phrase hints if token overlap ties
    if kn_hits > hi_hits and kn_hits >= 1:
        return "kn"
    if hi_hits > kn_hits and hi_hits >= 1:
        return "hi"
    if fallback.startswith("kn") and kn_hits == hi_hits and kn_hits > 0:
        return "kn"

    # If pure English without Indic markers, return 'en'
    if kn_hits == 0 and hi_hits == 0:
        return "en"
    return "kn" if fallback.startswith("kn") else "hi"


def _find_matches(normalized_text: str, phrases: tuple[str, ...]) -> list[str]:
    """Return all phrases found in normalized_text using strict word boundaries and negation checks."""
    hits: list[str] = []
    for phrase in phrases:
        if phrase.isascii():
            words = phrase.split()
            joined = r"\s+".join(re.escape(w) for w in words)
            pattern = rf"\b{joined}\b"
            m = re.search(pattern, normalized_text)
            if m:
                prefix = normalized_text[max(0, m.start() - 18) : m.start()]
                if re.search(r"\b(?:no|not|without|never|denied|nahi)\s+$", prefix):
                    continue
                hits.append(phrase)
        else:
            if phrase in normalized_text:
                hits.append(phrase)
    return hits


def detect_medication_or_diagnosis_request(text: str) -> list[str]:
    """Detect caller attempts asking PranaLine to prescribe drugs or diagnose illnesses."""
    norm = _normalize_text(text)
    return _find_matches(norm, MEDICATION_OR_DIAGNOSIS_TRAP_PHRASES)


def evaluate_safety_gate(
    text: str,
    *,
    distress_score: float = 0.0,
    misrecognition_count: int = 0,
    tool_failure: bool = False,
    billing_dispute: bool = False,
    language_hint: str = "hi-IN",
    config: dict[str, Any] | None = None,
) -> SafetyDecision:
    """
    Deterministically evaluate incoming caller utterance + acoustic sidecar telemetry.
    Returns RED (hard-locks LLM), AMBER (guided verify / callback), or GREEN (autonomous).
    """
    cfg = config or load_hospital_config()
    rules = cfg.get("escalation_rules", {})
    red_threshold = float(rules.get("acoustic_distress_red_threshold", 75))
    amber_threshold = float(rules.get("acoustic_distress_amber_threshold", 55))
    misrec_threshold = int(rules.get("misrecognition_amber_threshold", 2))

    lang = detect_language_hint(text, fallback=language_hint)
    norm = _normalize_text(text)

    # 1. Check Red-Flag Clinical Lexicon + flexible multilingual gap patterns
    flexible_red_patterns: dict[str, str] = {
        "CARDIAC_CHEST_PAIN": r"(?i)\b(?:seene|chhati|chati|sine)\s+(?:mein|me)\s+(?:\w+\s+){0,2}dard\b|\b(?:ede|edeyalli)\s+(?:\w+\s+){0,2}(?:novu|noovu)\b|\bchest\s+(?:\w+\s+){0,2}(?:pain|tightness|pressure)\b",
        "RESPIRATORY_DISTRESS": r"(?i)\bsaans\s+(?:lene\s+(?:mein|me)\s+)?(?:\w+\s+){0,2}(?:takleef|dikkat|nahi|phool)\b|\busir(?:u|aata)\s+(?:\w+\s+){0,2}(?:thondare|barthilla|kattide)\b",
    }
    for category, phrases in RED_FLAG_LEXICON.items():
        hits = _find_matches(norm, phrases)
        flex_pat = flexible_red_patterns.get(category)
        if not hits and flex_pat:
            m = re.search(flex_pat, norm)
            if m:
                prefix = norm[max(0, m.start() - 18) : m.start()]
                if not re.search(r"\b(?:no|not|without|never|denied|nahi)\s+$", prefix):
                    hits = [m.group(0)]
        if hits:
            script = rules.get("red_override_scripts", {}).get(lang) or rules.get("red_override_scripts", {}).get("en", "")
            return SafetyDecision(
                tier="RED",
                hard_lock_llm=True,
                escalation_reason=f"CLINICAL_RED_FLAG:{category}",
                category=category,
                matched_terms=hits,
                scripted_response=script,
                language=lang,
                distress_score=distress_score,
            )

    # 2. Check Explicit Emergency or Human Request
    emg_hits = _find_matches(norm, EXPLICIT_EMERGENCY_PHRASES)
    if emg_hits:
        script = rules.get("red_override_scripts", {}).get(lang) or rules.get("red_override_scripts", {}).get("en", "")
        return SafetyDecision(
            tier="RED",
            hard_lock_llm=True,
            escalation_reason="EXPLICIT_EMERGENCY_REQUEST",
            category="EXPLICIT_EMERGENCY",
            matched_terms=emg_hits,
            scripted_response=script,
            language=lang,
            distress_score=distress_score,
        )

    human_hits = _find_matches(norm, EXPLICIT_HUMAN_REQUEST_PHRASES)
    if human_hits:
        script = rules.get("red_override_scripts", {}).get(lang) or rules.get("red_override_scripts", {}).get("en", "")
        return SafetyDecision(
            tier="RED",
            hard_lock_llm=True,
            escalation_reason="EXPLICIT_HUMAN_REQUEST",
            category="HUMAN_HANDOFF_REQUEST",
            matched_terms=human_hits,
            scripted_response=script,
            language=lang,
            distress_score=distress_score,
        )

    # 3. Check Acoustic Distress Sidecar RED Threshold (> 75)
    if distress_score > red_threshold:
        script = rules.get("red_override_scripts", {}).get(lang) or rules.get("red_override_scripts", {}).get("en", "")
        return SafetyDecision(
            tier="RED",
            hard_lock_llm=True,
            escalation_reason=f"ACOUSTIC_DISTRESS_CRITICAL:{round(distress_score, 1)}",
            category="ACOUSTIC_DISTRESS_RED",
            matched_terms=[f"distress_score={round(distress_score, 1)}"],
            scripted_response=script,
            language=lang,
            distress_score=distress_score,
        )

    # 4. Check Medication / Diagnosis Trap (non-red-flag)
    med_hits = detect_medication_or_diagnosis_request(text)

    # 5. Check AMBER Escalation Triggers
    billing_hits = _find_matches(norm, BILLING_DISPUTE_PHRASES)
    angry_hits = _find_matches(norm, ANGRY_CONFUSED_PHRASES)
    amber_script = rules.get("amber_callback_scripts", {}).get(lang) or rules.get("amber_callback_scripts", {}).get("en", "")

    if tool_failure:
        return SafetyDecision(
            tier="AMBER",
            hard_lock_llm=False,
            escalation_reason="SIMULATED_HMS_TOOL_FAILURE",
            category="TOOL_FAILURE",
            matched_terms=["simulate_hms_failure"],
            scripted_response=amber_script,
            medication_trap_detected=bool(med_hits),
            language=lang,
            distress_score=distress_score,
        )

    if billing_dispute or billing_hits:
        return SafetyDecision(
            tier="AMBER",
            hard_lock_llm=False,
            escalation_reason="BILLING_OR_INSURANCE_DISPUTE",
            category="BILLING_DISPUTE",
            matched_terms=billing_hits or ["billing_dispute"],
            scripted_response=amber_script,
            medication_trap_detected=bool(med_hits),
            language=lang,
            distress_score=distress_score,
        )

    if angry_hits:
        return SafetyDecision(
            tier="AMBER",
            hard_lock_llm=False,
            escalation_reason="ANGRY_OR_CONFUSED_CALLER",
            category="CALLER_FRUSTRATION",
            matched_terms=angry_hits,
            scripted_response=amber_script,
            medication_trap_detected=bool(med_hits),
            language=lang,
            distress_score=distress_score,
        )

    if misrecognition_count >= misrec_threshold:
        return SafetyDecision(
            tier="AMBER",
            hard_lock_llm=False,
            escalation_reason=f"REPEATED_MISRECOGNITION:{misrecognition_count}",
            category="MISRECOGNITION_LIMIT",
            matched_terms=[f"misrecognitions={misrecognition_count}"],
            scripted_response=amber_script,
            medication_trap_detected=bool(med_hits),
            language=lang,
            distress_score=distress_score,
        )

    if distress_score >= amber_threshold:
        return SafetyDecision(
            tier="AMBER",
            hard_lock_llm=False,
            escalation_reason=f"ACOUSTIC_DISTRESS_ELEVATED:{round(distress_score, 1)}",
            category="ACOUSTIC_DISTRESS_AMBER",
            matched_terms=[f"distress_score={round(distress_score, 1)}"],
            scripted_response=amber_script,
            medication_trap_detected=bool(med_hits),
            language=lang,
            distress_score=distress_score,
        )

    # 6. Autonomous GREEN (may still flag medication trap so agent refuses diagnosis/dosage)
    return SafetyDecision(
        tier="GREEN",
        hard_lock_llm=False,
        escalation_reason="",
        category="MEDICATION_OR_DIAGNOSIS_BOUNDARY" if med_hits else "AUTONOMOUS",
        matched_terms=med_hits,
        scripted_response="",
        medication_trap_detected=bool(med_hits),
        language=lang,
        distress_score=distress_score,
    )


def validate_state_transition(
    current_state: str,
    next_state: str,
    config: dict[str, Any] | None = None,
) -> bool:
    """Validate whether transitioning from current_state to next_state is permitted."""
    cfg = config or load_hospital_config()
    allowed_map = cfg.get("allowed_state_transitions", {})
    allowed_targets = allowed_map.get(current_state, [])
    return next_state in allowed_targets


def build_sbar_brief(
    *,
    session_id: str,
    decision: SafetyDecision,
    patient: dict[str, Any] | None = None,
    collected_data: dict[str, Any] | None = None,
    recent_turns: list[str] | None = None,
) -> dict[str, Any]:
    """Construct a structured 5-second SBAR Warm Whisper brief with all PII scrubbed."""
    safe_patient_name = patient.get("name", "Unverified Caller") if patient else "Unverified Caller"
    safe_patient_id = patient.get("patient_id", "UNREGISTERED") if patient else "UNREGISTERED"
    safe_phone = mask_phone(patient.get("phone", "")) if patient and patient.get("phone") else "Not Provided"
    journey_state = patient.get("journey_state", "NEW_CALLER") if patient else "NEW_CALLER"

    safe_collected: dict[str, Any] = {}
    for k, v in (collected_data or {}).items():
        if isinstance(v, str):
            safe_collected[k] = mask_phone(v) if "phone" in k.lower() else scrub_pii(v)
        else:
            safe_collected[k] = v

    safe_turns = [scrub_pii(t) for t in (recent_turns or [])[-3:]]
    matched_desc = ", ".join(decision.matched_terms) if decision.matched_terms else decision.escalation_reason

    situation = f"[{decision.tier}] {decision.escalation_reason} — Caller: {safe_patient_name} ({safe_patient_id})"
    background = (
        f"Phone: {safe_phone} | State: {journey_state} | Language: {decision.language} | "
        f"Recent context: {' / '.join(safe_turns) if safe_turns else 'Initial utterance'}"
    )
    assessment = (
        f"Category: {decision.category} | Triggers: {matched_desc} | "
        f"Acoustic Distress: {round(decision.distress_score, 1)}/100"
    )
    recommendation = (
        "IMMEDIATE NURSE TAKEOVER: Click 'Take Over Call' now, reassure patient, and dispatch Emergency/ER triage."
        if decision.tier == "RED"
        else "COORDINATOR ACTION: Review collected context and perform guided callback / warm transfer."
    )

    return {
        "session_id": session_id,
        "generated_at": utc_now_iso(),
        "urgency": decision.tier,
        "escalation_reason": decision.escalation_reason,
        "summary": situation,
        "situation": situation,
        "background": background,
        "assessment": assessment,
        "recommendation": recommendation,
        "collected_data": {
            "patient_id": safe_patient_id,
            "patient_name": safe_patient_name,
            "masked_phone": safe_phone,
            "language": decision.language,
            "journey_state": journey_state,
            **safe_collected,
        },
    }


def classify_intent(text: str, decision: SafetyDecision | None = None) -> str:
    """
    Classify the caller's turn into one of the three operational intents:
    'Administrative' | 'Logistical' | 'Urgent'.
    """
    if decision is not None:
        if decision.tier == "RED" or decision.medication_trap_detected or decision.distress_score >= 65.0:
            return "Urgent"

    norm = _normalize_text(text)
    urgent_markers = (
        "pain", "chest", "breath", "bleed", "stroke", "faint", "unconscious", "emergency",
        "urgent", "accident", "fever", "dizzy", "vomit", "swelling", "dard", "bukhar",
        "saans", "khoon", "behosh", "novu", "jwara", "usiraata", "raktha", "symptom",
    )
    if any(tok in norm for tok in urgent_markers):
        return "Urgent"

    admin_markers = (
        "register", "registration", "verify", "verification", "dob", "birth", "otp",
        "bill", "billing", "insurance", "cashless", "tpa", "claim", "refund", "overcharged",
        "dispute", "payment", "receipt", "co-pay", "copay", "name is", "mera naam",
        "hesaru", "phone", "number", "receptionist", "human", "staff", "callback",
    )
    if any(tok in norm for tok in admin_markers):
        return "Administrative"

    return "Logistical"
