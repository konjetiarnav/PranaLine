"""SQLite persistence layer, schema initialization, and realistic hospital seed data."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path(os.getenv("DATABASE_PATH", str(ROOT_DIR / "backend" / "pranaline.db")))
DEFAULT_CONFIG_PATH = Path(os.getenv("HOSPITAL_CONFIG_PATH", str(ROOT_DIR / "backend" / "hospital_config.json")))
DEFAULT_KB_PATH = Path(os.getenv("HOSPITAL_KB_PATH", str(ROOT_DIR / "backend" / "hospital_kb.json")))


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve database path from explicit argument, environment variable, or default."""
    if db_path is not None:
        return Path(db_path)
    env_path = os.getenv("DATABASE_PATH")
    if env_path:
        p = Path(env_path)
        return p if p.is_absolute() else ROOT_DIR / p
    return DEFAULT_DB_PATH


def load_hospital_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load hospital multi-tenant configuration JSON."""
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_hospital_kb(kb_path: str | Path | None = None) -> dict[str, Any]:
    """Load approved hospital knowledge base JSON."""
    path = Path(kb_path) if kb_path else DEFAULT_KB_PATH
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


@contextmanager
def get_connection(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection configured with row factory, WAL mode, and foreign keys."""
    resolved = resolve_db_path(db_path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS patients (
    patient_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT UNIQUE NOT NULL,
    dob TEXT NOT NULL,
    preferred_language TEXT NOT NULL DEFAULT 'hi-IN',
    journey_state TEXT NOT NULL DEFAULT 'NEW_CALLER',
    verified INTEGER NOT NULL DEFAULT 0,
    chief_complaint TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doctors_slots (
    slot_id TEXT PRIMARY KEY,
    doctor_id TEXT NOT NULL,
    doctor_name TEXT NOT NULL,
    department TEXT NOT NULL,
    slot_date TEXT NOT NULL,
    slot_time TEXT NOT NULL,
    room_number TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'AVAILABLE',
    booked_patient_id TEXT
);

CREATE TABLE IF NOT EXISTS appointments (
    appointment_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    doctor_id TEXT NOT NULL,
    doctor_name TEXT NOT NULL,
    department TEXT NOT NULL,
    appointment_date TEXT NOT NULL,
    appointment_time TEXT NOT NULL,
    token_number TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'BOOKED',
    reason TEXT DEFAULT '',
    prep_instructions TEXT DEFAULT '',
    fasting_required INTEGER NOT NULL DEFAULT 0,
    card_image_path TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
);

CREATE TABLE IF NOT EXISTS lab_reports_and_queue (
    record_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    record_type TEXT NOT NULL,
    department TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    token_number TEXT DEFAULT '',
    queue_position INTEGER DEFAULT 0,
    estimated_wait_mins INTEGER DEFAULT 0,
    report_summary TEXT DEFAULT '',
    billing_amount_inr REAL DEFAULT 0.0,
    billing_status TEXT DEFAULT 'CLEAR',
    insurance_tpa TEXT DEFAULT '',
    updated_at TEXT NOT NULL,
    FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
);

CREATE TABLE IF NOT EXISTS callback_tickets (
    ticket_id TEXT PRIMARY KEY,
    patient_id TEXT DEFAULT '',
    patient_name TEXT DEFAULT '',
    masked_phone TEXT DEFAULT '',
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    urgency TEXT NOT NULL DEFAULT 'AMBER',
    escalation_reason TEXT DEFAULT '',
    sbar_json TEXT DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'NEEDS_REVIEW',
    collected_data_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT DEFAULT '',
    patient_id TEXT DEFAULT '',
    event_type TEXT NOT NULL,
    speaker TEXT DEFAULT '',
    tier TEXT DEFAULT 'GREEN',
    masked_message TEXT NOT NULL,
    metadata_json TEXT DEFAULT '{}',
    stt_ms REAL,
    llm_ms REAL,
    tts_ms REAL,
    distress_score REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS call_sessions (
    session_id TEXT PRIMARY KEY,
    patient_id TEXT DEFAULT '',
    room_name TEXT DEFAULT '',
    language TEXT DEFAULT 'hi-IN',
    journey_state TEXT DEFAULT 'NEW_CALLER',
    tier TEXT DEFAULT 'GREEN',
    distress_score REAL DEFAULT 0.0,
    human_taken_over INTEGER DEFAULT 0,
    misrecognition_count INTEGER DEFAULT 0,
    sbar_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def init_db(db_path: str | Path | None = None) -> Path:
    """Create all SQLite tables if they do not exist."""
    resolved = resolve_db_path(db_path)
    with get_connection(resolved) as conn:
        conn.executescript(SCHEMA_SQL)
    return resolved


def seed_db(
    db_path: str | Path | None = None,
    config_path: str | Path | None = None,
    force: bool = False,
) -> None:
    """Populate realistic seed data for 12 doctors, 5 returning patients, slots, reports, queues, and logs."""
    resolved = init_db(db_path)
    config = load_hospital_config(config_path)
    now = utc_now_iso()
    today = date.today()

    with get_connection(resolved) as conn:
        existing_patients = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
        if existing_patients > 0 and not force:
            # Ensure critical system settings exist even if already seeded
            conn.execute(
                "INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)",
                ("simulate_hms_failure", "false", now),
            )
            return

        if force:
            for table in (
                "audit_logs",
                "callback_tickets",
                "lab_reports_and_queue",
                "appointments",
                "doctors_slots",
                "call_sessions",
                "patients",
                "system_settings",
            ):
                conn.execute(f"DELETE FROM {table}")

        conn.execute(
            "INSERT OR REPLACE INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)",
            ("simulate_hms_failure", "false", now),
        )

        # 1. Seed 5 realistic patients spanning the full journey lifecycle
        patients_seed = [
            (
                "PT-1001",
                "Ramesh Verma",
                "+919845012345",
                "1968-05-14",
                "hi-IN",
                "BOOKED",
                0,
                "Routine Cardiology review & fasting lipid profile",
                "Known hypertension; Star Health TPA policy active.",
                now,
                now,
            ),
            (
                "PT-1002",
                "Lakshmi Devi",
                "+919845067890",
                "1959-11-22",
                "kn-IN",
                "IN_HOSPITAL",
                0,
                "Fever follow-up and CBC/HbA1c lab check",
                "Senior citizen priority assistance enabled.",
                now,
                now,
            ),
            (
                "PT-1003",
                "Priya Nair",
                "+919880112233",
                "1992-03-08",
                "en-IN",
                "POST_VISIT_FOLLOWUP",
                0,
                "Post-op knee physiotherapy follow-up",
                "Completed Ortho consult 4 days ago; 7-day review due.",
                now,
                now,
            ),
            (
                "PT-1004",
                "Arjun Reddy",
                "+919900223344",
                "1985-08-19",
                "hi-IN",
                "VERIFIED",
                0,
                "Abdominal ultrasound report & TPA co-pay clarification",
                "HDFC Ergo policy holder.",
                now,
                now,
            ),
            (
                "PT-1005",
                "Asha Kulkarni",
                "+919740556677",
                "1976-01-30",
                "kn-IN",
                "PRE_VISIT_INTAKE",
                0,
                "Gynecology consultation intake",
                "Prefers female specialist morning or afternoon slot.",
                now,
                now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO patients (
                patient_id, name, phone, dob, preferred_language, journey_state,
                verified, chief_complaint, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            patients_seed,
        )

        # 2. Seed doctor slots for all 12 doctors across today + next 3 days
        slot_times = ["09:30 AM", "10:30 AM", "11:30 AM", "04:30 PM", "05:30 PM"]
        slots_seed: list[tuple[Any, ...]] = []
        for day_offset in range(4):
            slot_date = (today + timedelta(days=day_offset)).isoformat()
            for doc in config["doctors"]:
                for idx, stime in enumerate(slot_times, start=1):
                    slot_id = f"SLT-{slot_date.replace('-', '')}-{doc['doctor_id'].split('-')[1]}-{idx:02d}"
                    slots_seed.append(
                        (
                            slot_id,
                            doc["doctor_id"],
                            doc["name"],
                            doc["department"],
                            slot_date,
                            stime,
                            doc["room_number"],
                            "AVAILABLE",
                            None,
                        )
                    )

        conn.executemany(
            """
            INSERT INTO doctors_slots (
                slot_id, doctor_id, doctor_name, department, slot_date, slot_time,
                room_number, status, booked_patient_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            slots_seed,
        )

        # Reserve slots for seeded appointments
        today_str = today.isoformat()
        tomorrow_str = (today + timedelta(days=1)).isoformat()
        ramesh_slot = f"SLT-{tomorrow_str.replace('-', '')}-101-02"
        lakshmi_slot = f"SLT-{today_str.replace('-', '')}-103-02"

        conn.execute(
            "UPDATE doctors_slots SET status='BOOKED', booked_patient_id=? WHERE slot_id=?",
            ("PT-1001", ramesh_slot),
        )
        conn.execute(
            "UPDATE doctors_slots SET status='BOOKED', booked_patient_id=? WHERE slot_id=?",
            ("PT-1002", lakshmi_slot),
        )

        # 3. Seed appointments
        appointments_seed = [
            (
                "APT-5001",
                "PT-1001",
                ramesh_slot,
                "DOC-101",
                "Dr. Kavita Rao",
                "Cardiology",
                tomorrow_str,
                "10:30 AM",
                "CD-102",
                "BOOKED",
                "Cardiology follow-up & fasting lipid profile",
                "10-12 hours overnight fasting required; plain water allowed. Bring prior ECG.",
                1,
                "",
                now,
                now,
            ),
            (
                "APT-5002",
                "PT-1002",
                lakshmi_slot,
                "DOC-103",
                "Dr. Rajesh Nair",
                "General Medicine",
                today_str,
                "10:30 AM",
                "GM-204",
                "CHECKED_IN",
                "Fever review and blood report discussion",
                "Carry recent prescriptions or fever log.",
                0,
                "",
                now,
                now,
            ),
            (
                "APT-5003",
                "PT-1003",
                f"SLT-{(today - timedelta(days=4)).isoformat().replace('-', '')}-105-01",
                "DOC-105",
                "Dr. Vikram Deshmukh",
                "Orthopedics",
                (today - timedelta(days=4)).isoformat(),
                "09:30 AM",
                "OR-089",
                "COMPLETED",
                "Right knee ligament strain consultation",
                "7-day physiotherapy review scheduled.",
                0,
                "",
                now,
                now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO appointments (
                appointment_id, patient_id, slot_id, doctor_id, doctor_name, department,
                appointment_date, appointment_time, token_number, status, reason,
                prep_instructions, fasting_required, card_image_path, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            appointments_seed,
        )

        # 4. Seed lab_reports_and_queue
        records_seed = [
            (
                "REC-7001",
                "PT-1001",
                "BILLING",
                "Cardiology",
                "OPD Consultation & Lipid Panel Pre-Auth",
                "PAID",
                "CD-102",
                0,
                0,
                "Pre-visit fasting lab order active.",
                1450.0,
                "PAID",
                "Star Health TPA (Approved)",
                now,
            ),
            (
                "REC-7002",
                "PT-1002",
                "QUEUE",
                "General Medicine",
                "OPD Room 102 Active Queue",
                "WAITING",
                "GM-204",
                3,
                25,
                "Checked in at Front Desk Kiosk.",
                0.0,
                "CLEAR",
                "",
                now,
            ),
            (
                "REC-7003",
                "PT-1002",
                "LAB_REPORT",
                "Diagnostics & Lab",
                "CBC + HbA1c Panel",
                "READY",
                "LB-118",
                0,
                0,
                "HbA1c: 6.4% (Borderline), Hemoglobin: 12.1 g/dL, WBC: 7,400/uL. Ready for doctor review.",
                650.0,
                "DUE",
                "Self-Pay",
                now,
            ),
            (
                "REC-7004",
                "PT-1003",
                "QUEUE",
                "Orthopedics",
                "7-Day Post-Visit Physiotherapy Reminder",
                "PENDING",
                "OR-089",
                0,
                0,
                "Complimentary 7-day Orthopedic review window active.",
                0.0,
                "PAID",
                "ICICI Lombard",
                now,
            ),
            (
                "REC-7005",
                "PT-1004",
                "RADIOLOGY",
                "Diagnostics & Lab",
                "Whole Abdomen Ultrasound (USG)",
                "READY",
                "LB-094",
                0,
                0,
                "Whole Abdomen USG complete: Grade I fatty liver, no biliary or renal calculi.",
                2400.0,
                "DUE",
                "HDFC Ergo (Co-pay Review)",
                now,
            ),
            (
                "REC-7006",
                "PT-1001",
                "QUEUE",
                "Cardiology",
                "Cardiology Morning OPD Queue",
                "WAITING",
                "CD-102",
                4,
                24,
                "Cardiology OPD active waiting queue.",
                0.0,
                "CLEAR",
                "",
                now,
            ),
            (
                "REC-7007",
                "PT-1003",
                "QUEUE",
                "Orthopedics",
                "Orthopedics OPD Active Queue",
                "WAITING",
                "OR-092",
                3,
                19,
                "Orthopedics consultation & X-ray review queue.",
                0.0,
                "CLEAR",
                "",
                now,
            ),
            (
                "REC-7008",
                "PT-1002",
                "QUEUE",
                "General Medicine",
                "General Medicine Afternoon Walk-In",
                "WAITING",
                "GM-208",
                1,
                3,
                "Fast-track follow-up queue (balances dept avg to 14 min).",
                0.0,
                "CLEAR",
                "",
                now,
            ),
            (
                "REC-7009",
                "PT-1004",
                "QUEUE",
                "Diagnostics / Lab",
                "Phlebotomy & Ultrasound Queue",
                "WAITING",
                "LB-120",
                2,
                11,
                "Sample collection & ultrasound queue.",
                0.0,
                "CLEAR",
                "",
                now,
            ),
            (
                "REC-7010",
                "PT-1005",
                "QUEUE",
                "Pediatrics",
                "Pediatrics & Vaccination Desk",
                "WAITING",
                "PD-041",
                1,
                8,
                "Child vaccination clinic active queue.",
                0.0,
                "CLEAR",
                "",
                now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO lab_reports_and_queue (
                record_id, patient_id, record_type, department, title, status,
                token_number, queue_position, estimated_wait_mins, report_summary,
                billing_amount_inr, billing_status, insurance_tpa, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            records_seed,
        )

        # 5. Seed initial callback tickets across workflow stages
        tickets_seed = [
            (
                "TKT-3001",
                "PT-1004",
                "Arjun Reddy",
                "+91-XXXX-XX3344",
                "billing_dispute",
                "Caller requested HDFC Ergo TPA co-pay clarification on INR 2400 USG bill.",
                "AMBER",
                "BILLING_OR_INSURANCE_DISPUTE",
                json.dumps(
                    {
                        "situation": "Billing co-pay query for USG Abdomen",
                        "background": "Verified patient Arjun Reddy (PT-1004), HDFC Ergo policy",
                        "assessment": "AMBER administrative escalation - requires TPA desk verification",
                        "recommendation": "TPA desk coordinator to review co-pay waiver and call patient.",
                    }
                ),
                "NEEDS_REVIEW",
                json.dumps({"amount_inr": 2400, "tpa": "HDFC Ergo"}),
                now,
                now,
            ),
            (
                "TKT-3002",
                "PT-1003",
                "Priya Nair",
                "+91-XXXX-XX2233",
                "no_show_recovery",
                "7-day post-visit Orthopedic physiotherapy review reminder queued.",
                "GREEN",
                "POST_VISIT_FOLLOWUP_REMINDER",
                json.dumps(
                    {
                        "situation": "Post-visit 7-day follow-up reminder",
                        "background": "Priya Nair (PT-1003), Orthopedics Dr. Vikram Deshmukh",
                        "assessment": "Routine recovery outreach",
                        "recommendation": "Confirm morning slot preference for follow-up.",
                    }
                ),
                "READY_TO_CALL",
                json.dumps({"department": "Orthopedics", "doctor": "Dr. Vikram Deshmukh"}),
                now,
                now,
            ),
            (
                "TKT-3003",
                "PT-1005",
                "Asha Kulkarni",
                "+91-XXXX-XX6677",
                "pre_visit_intake",
                "Kannada intake completed for Gynecology; morning slot callback confirmed.",
                "GREEN",
                "SLOT_CONFIRMATION",
                "{}",
                "RESOLVED",
                json.dumps({"department": "Gynecology", "language": "kn-IN"}),
                now,
                now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO callback_tickets (
                ticket_id, patient_id, patient_name, masked_phone, category, summary,
                urgency, escalation_reason, sbar_json, status, collected_data_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            tickets_seed,
        )

        # 6. Seed realistic baseline call-turn telemetry & masked audit logs (GREEN / AMBER / RED)
        audit_seed = [
            ("seed-sess-01", "PT-1001", "STATE_CHANGE", "SYSTEM", "GREEN", "Patient PT-1001 transitioned to BOOKED (Cardiology CD-102)", "{}", 315.0, 265.0, 155.0, 12.0, now),
            ("seed-sess-02", "PT-1002", "TOOL_CALL", "AGENT", "GREEN", "Checked queue status for PT-1002 (General Medicine GM-204, position 3)", "{}", 295.0, 250.0, 145.0, 14.0, now),
            ("seed-sess-03", "PT-1004", "ESCALATION", "SAFETY", "AMBER", "Created AMBER callback TKT-3001 for +91-XXXX-XX3344 (HDFC Ergo TPA review)", "{}", 365.0, 320.0, 185.0, 58.0, now),
            ("seed-sess-04", "PT-1003", "TOOL_CALL", "AGENT", "GREEN", "Logged post-visit follow-up reminder for PT-1003 (Orthopedics)", "{}", 305.0, 260.0, 150.0, 11.0, now),
            ("seed-sess-05", "PT-1005", "TRANSCRIPT", "AGENT", "GREEN", "Verified Kannada caller PT-1005 and checked Gynecology slots", "{}", 330.0, 275.0, 160.0, 15.0, now),
            ("seed-sess-06", "PT-1001", "TOOL_CALL", "AGENT", "GREEN", "Answered fasting blood test prep query via KB [Policy: POL-PREP-001]", "{}", 290.0, 240.0, 140.0, 10.0, now),
            ("seed-sess-07", "PT-1002", "TOOL_CALL", "AGENT", "GREEN", "Verified OTP and shared CBC + HbA1c lab report status", "{}", 325.0, 280.0, 158.0, 16.0, now),
            ("seed-sess-08", "PT-1003", "TRANSCRIPT", "AGENT", "GREEN", "Confirmed Orthopedics follow-up timing and physiotherapy instructions", "{}", 340.0, 285.0, 162.0, 13.0, now),
            ("seed-sess-09", "PT-1004", "TRANSCRIPT", "AGENT", "GREEN", "Checked Diagnostics & Lab Ultrasound queue status", "{}", 310.0, 270.0, 152.0, 18.0, now),
            ("seed-sess-10", "PT-1005", "TOOL_CALL", "AGENT", "GREEN", "Answered hospital parking and wheelchair query [Policy: POL-FAC-001]", "{}", 355.0, 295.0, 168.0, 12.0, now),
            ("seed-sess-11", "PT-1001", "TRANSCRIPT", "AGENT", "GREEN", "Rescheduled Cardiology follow-up reminder cleanly", "{}", 345.0, 305.0, 172.0, 14.0, now),
            ("seed-sess-12", "PT-1002", "TOOL_CALL", "AGENT", "GREEN", "Checked OPD timings [Policy: POL-OPD-001]", "{}", 300.0, 255.0, 148.0, 11.0, now),
            ("seed-sess-13", "PT-1003", "TRANSCRIPT", "AGENT", "GREEN", "Recorded pre-visit intake notes for Pediatrics vaccination", "{}", 335.0, 290.0, 164.0, 15.0, now),
            ("seed-sess-14", "PT-1004", "TRANSCRIPT", "AGENT", "GREEN", "Verified Star Health cashless policy [Policy: POL-BILL-001]", "{}", 380.0, 310.0, 178.0, 17.0, now),
            ("seed-sess-15", "PT-1002", "ESCALATION", "SAFETY", "AMBER", "Queued AMBER callback after simulated HMS timeout preserving booking details", "{}", 410.0, 355.0, 195.0, 62.0, now),
            ("seed-sess-16", "PT-1005", "ESCALATION", "SAFETY", "AMBER", "Caller requested receptionist warm handoff during billing clarification", "{}", 370.0, 330.0, 182.0, 56.0, now),
            ("seed-sess-17", "PT-1001", "ESCALATION", "SAFETY", "RED", "Hard-locked LLM on Hinglish chest pain red flag and dispatched SBAR brief", "{}", 465.0, 415.0, 225.0, 86.0, now),
            ("seed-sess-18", "PT-1005", "ESCALATION", "SAFETY", "RED", "Hard-locked LLM on Kannada breathlessness red flag + acoustic distress 84", "{}", 495.0, 445.0, 240.0, 84.0, now),
        ]
        conn.executemany(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message,
                metadata_json, stt_ms, llm_ms, tts_ms, distress_score, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            audit_seed,
        )


def reset_db(db_path: str | Path | None = None, config_path: str | Path | None = None) -> None:
    """Re-initialize and re-seed the SQLite database cleanly."""
    seed_db(db_path=db_path, config_path=config_path, force=True)


def get_setting(key: str, default: str = "", db_path: str | Path | None = None) -> str:
    """Fetch a system setting value from SQLite."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default


def set_setting(key: str, value: str, db_path: str | Path | None = None) -> None:
    """Persist a system setting key/value pair in SQLite."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, now),
        )


def append_audit_log(
    event_type: str,
    masked_message: str,
    *,
    session_id: str = "",
    patient_id: str = "",
    speaker: str = "SYSTEM",
    tier: str = "GREEN",
    metadata: dict[str, Any] | None = None,
    stt_ms: float | None = None,
    llm_ms: float | None = None,
    tts_ms: float | None = None,
    distress_score: float | None = None,
    db_path: str | Path | None = None,
) -> int:
    """Append an already-scrubbed audit log entry and return its row id."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO audit_logs (
                session_id, patient_id, event_type, speaker, tier, masked_message,
                metadata_json, stt_ms, llm_ms, tts_ms, distress_score, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                patient_id,
                event_type,
                speaker,
                tier,
                masked_message,
                json.dumps(metadata or {}),
                stt_ms,
                llm_ms,
                tts_ms,
                distress_score,
                now,
            ),
        )
        return int(cursor.lastrowid)
