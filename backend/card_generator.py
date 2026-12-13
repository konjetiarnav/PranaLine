"""Synchronous zero-literacy Pillow Visual Journey Card renderer (~15 ms)."""

from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from backend.database import ROOT_DIR

GENERATED_CARDS_DIR = ROOT_DIR / "backend" / "generated_cards"


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp TrueType font across Windows/Linux or fall back to Pillow default."""
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_department_icon(draw: ImageDraw.ImageDraw, department: str, cx: int, cy: int, color: str) -> None:
    """Draw a large recognizable vector icon for zero-literacy department identification."""
    dept = department.lower()
    if "cardio" in dept:
        draw.ellipse((cx - 18, cy - 14, cx, cy + 4), fill=color)
        draw.ellipse((cx, cy - 14, cx + 18, cy + 4), fill=color)
        draw.polygon([(cx - 17, cy - 2), (cx + 17, cy - 2), (cx, cy + 18)], fill=color)
    elif "ortho" in dept:
        draw.line((cx - 14, cy + 12, cx + 14, cy - 12), fill=color, width=8)
        for dx, dy in [(-14, 12), (-10, 16), (14, -12), (10, -16)]:
            draw.ellipse((cx + dx - 5, cy + dy - 5, cx + dx + 5, cy + dy + 5), fill=color)
    elif "pedi" in dept:
        pts = []
        for i in range(10):
            angle = math.radians(i * 36 - 90)
            r = 18 if i % 2 == 0 else 8
            pts.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
        draw.polygon(pts, fill=color)
    elif "gyne" in dept:
        for angle_deg in range(0, 360, 60):
            rad = math.radians(angle_deg)
            px, py = cx + 10 * math.cos(rad), cy + 10 * math.sin(rad)
            draw.ellipse((px - 7, py - 7, px + 7, py + 7), fill=color)
        draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill="#FFFFFF")
    elif "diag" in dept or "lab" in dept:
        draw.rectangle((cx - 7, cy - 16, cx + 7, cy - 10), fill=color)
        draw.polygon([(cx - 6, cy - 10), (cx + 6, cy - 10), (cx + 16, cy + 16), (cx - 16, cy + 16)], fill=color)
        draw.line((cx - 10, cy + 6, cx + 10, cy + 6), fill="#FFFFFF", width=3)
    else:
        draw.rectangle((cx - 6, cy - 16, cx + 6, cy + 16), fill=color)
        draw.rectangle((cx - 16, cy - 6, cx + 16, cy + 6), fill=color)


def _draw_fasting_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, fasting: bool) -> None:
    """Draw a clear no-food/water-ok icon when fasting is required, or checkmark clipboard otherwise."""
    if fasting:
        draw.ellipse((cx - 18, cy - 18, cx + 18, cy + 18), outline="#B45309", width=4, fill="#FEF3C7")
        draw.line((cx - 12, cy - 12, cx + 12, cy + 12), fill="#DC2626", width=4)
        draw.polygon([(cx + 28, cy - 14), (cx + 20, cy + 4), (cx + 36, cy + 4)], fill="#0284C7")
        draw.ellipse((cx + 20, cy - 2, cx + 36, cy + 14), fill="#0284C7")
    else:
        draw.ellipse((cx - 18, cy - 18, cx + 18, cy + 18), fill="#059669")
        draw.line((cx - 9, cy + 1, cx - 2, cy + 9, cx + 11, cy - 8), fill="#FFFFFF", width=4)


def generate_journey_card_png(
    appointment: dict[str, Any],
    patient_name: str,
    hospital_config: dict[str, Any],
) -> bytes:
    """Render a zero-literacy icon-based Visual Journey Card PNG for the Patient Phone Preview."""
    width, height = 480, 680
    img = Image.new("RGB", (width, height), "#F8FAFC")
    draw = ImageDraw.Draw(img)

    f_title = _load_font(22, bold=True)
    f_sub = _load_font(14, bold=False)
    f_token = _load_font(44, bold=True)
    f_h2 = _load_font(19, bold=True)
    f_body = _load_font(15, bold=False)
    f_bold = _load_font(15, bold=True)
    f_small = _load_font(12, bold=False)

    dept = appointment.get("department", "General Medicine")
    dept_colors = {
        "Cardiology": "#DC2626",
        "Orthopedics": "#2563EB",
        "Pediatrics": "#D97706",
        "Gynecology": "#DB2777",
        "Diagnostics & Lab": "#7C3AED",
        "General Medicine": "#0D9488",
    }
    badge_color = dept_colors.get(dept, "#0D9488")
    dept_cfg = next((d for d in hospital_config.get("departments", []) if d["name"] == dept), {})
    floor_text = dept_cfg.get("floor", "Ground Floor")
    doc_cfg = next((d for d in hospital_config.get("doctors", []) if d["name"] == appointment.get("doctor_name")), {})
    room_num = doc_cfg.get("room_number", "101")

    draw.rectangle((0, 0, width, 96), fill="#0F766E")
    draw.text((24, 18), hospital_config.get("short_name", "PranaCare") + " Hospital", fill="#FFFFFF", font=f_title)
    draw.text((24, 50), "PATIENT APPOINTMENT PASS", fill="#CCFBF1", font=f_sub)
    draw.rounded_rectangle((338, 26, 456, 62), radius=16, fill="#10B981")
    draw.text((354, 34), "CONFIRMED", fill="#FFFFFF", font=f_bold)

    draw.rounded_rectangle((24, 114, 456, 224), radius=18, fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw.text((42, 128), "YOUR TOKEN NUMBER", fill="#64748B", font=f_small)
    draw.text((42, 148), appointment.get("token_number", "OP-101"), fill="#0F172A", font=f_token)

    draw.rounded_rectangle((288, 128, 440, 210), radius=14, fill="#F1F5F9")
    _draw_department_icon(draw, dept, 364, 158, badge_color)
    draw.text((300, 186), dept[:17], fill=badge_color, font=f_small)

    draw.rounded_rectangle((24, 240, 456, 386), radius=18, fill="#FFFFFF", outline="#CBD5E1", width=2)
    draw.ellipse((42, 258, 86, 302), fill="#E0F2FE")
    initials = "".join(part[0].upper() for part in (patient_name or "P").split()[:2]) or "P"
    draw.text((54, 268), initials, fill="#0369A1", font=f_h2)
    draw.text((100, 258), patient_name or "Patient", fill="#0F172A", font=f_h2)
    draw.text((100, 284), f"ID: {appointment.get('patient_id', 'PT-NEW')}", fill="#64748B", font=f_small)

    draw.line((42, 314, 438, 314), fill="#E2E8F0", width=2)
    draw.text((42, 326), appointment.get("doctor_name", "On-Duty Specialist"), fill="#0F172A", font=f_h2)
    draw.text((42, 354), f"{floor_text}  •  Room {room_num}", fill="#334155", font=f_body)

    draw.rounded_rectangle((24, 402, 232, 488), radius=16, fill="#EFF6FF", outline="#BFDBFE", width=2)
    draw.rectangle((42, 422, 70, 450), outline="#1D4ED8", width=3, fill="#FFFFFF")
    draw.rectangle((42, 422, 70, 431), fill="#1D4ED8")
    draw.text((84, 418), "DATE", fill="#1E40AF", font=f_small)
    draw.text((84, 438), str(appointment.get("appointment_date", "")), fill="#0F172A", font=f_bold)

    draw.rounded_rectangle((248, 402, 456, 488), radius=16, fill="#EFF6FF", outline="#BFDBFE", width=2)
    draw.ellipse((264, 422, 294, 452), outline="#1D4ED8", width=3, fill="#FFFFFF")
    draw.line((279, 437, 279, 427), fill="#1D4ED8", width=3)
    draw.line((279, 437, 287, 437), fill="#1D4ED8", width=3)
    draw.text((306, 418), "TIME", fill="#1E40AF", font=f_small)
    draw.text((306, 438), str(appointment.get("appointment_time", "")), fill="#0F172A", font=f_bold)

    fasting = bool(appointment.get("fasting_required", 0))
    if fasting:
        draw.rounded_rectangle((24, 504, 456, 594), radius=16, fill="#FEF3C7", outline="#F59E0B", width=2)
        _draw_fasting_icon(draw, 58, 548, fasting=True)
        draw.text((112, 518), "FASTING REQUIRED (KHALI PET)", fill="#92400E", font=f_bold)
        draw.text((112, 542), "No food, tea, coffee or milk (10-12 hrs).", fill="#78350F", font=f_body)
        draw.text((112, 564), "Plain drinking water is permitted.", fill="#0369A1", font=f_small)
    else:
        draw.rounded_rectangle((24, 504, 456, 594), radius=16, fill="#ECFDF5", outline="#10B981", width=2)
        _draw_fasting_icon(draw, 58, 548, fasting=False)
        draw.text((100, 518), "NO FASTING REQUIRED", fill="#065F46", font=f_bold)
        prep = (appointment.get("prep_instructions") or "Arrive 15 mins early with prior reports.")[:46]
        draw.text((100, 544), prep, fill="#047857", font=f_body)
        draw.text((100, 566), "Show token at Reception Kiosk on arrival.", fill="#065F46", font=f_small)

    draw.rectangle((0, 616, width, height), fill="#0F172A")
    draw.text((24, 628), f"24x7 Helpline: {hospital_config.get('emergency_helpline', '+91-80-4000-1080')}", fill="#F8FAFC", font=f_bold)
    draw.text((24, 650), f"Appt ID: {appointment.get('appointment_id', 'APT-NEW')}  •  PranaLine Voice AI", fill="#94A3B8", font=f_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def save_appointment_card_png(
    appointment: dict[str, Any],
    patient_name: str,
    hospital_config: dict[str, Any] | None = None,
) -> tuple[bytes, str]:
    """Generate Pillow card PNG synchronously (~15 ms), save by token & appointment_id, and return (bytes, url)."""
    from backend.database import load_hospital_config

    cfg = hospital_config or load_hospital_config()
    png_bytes = generate_journey_card_png(appointment, patient_name, cfg)
    GENERATED_CARDS_DIR.mkdir(parents=True, exist_ok=True)
    token = str(appointment.get("token_number") or "").strip()
    appt_id = str(appointment.get("appointment_id") or "").strip()
    if token:
        (GENERATED_CARDS_DIR / f"{token}.png").write_bytes(png_bytes)
    if appt_id:
        (GENERATED_CARDS_DIR / f"{appt_id}.png").write_bytes(png_bytes)
    card_url = f"/api/cards/{token}.png" if token else f"/api/appointments/{appt_id}/card.png"
    return png_bytes, card_url
