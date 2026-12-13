/**
 * Deterministic client-side PII regex scrubber matching backend/safety.py.
 * Masks 8-12 digit phone sequences (even when STT glues digits to a word like
 * "Gaurav105810906" -> "GauravXXXX-XX0906"), Aadhaar, ABHA, DOBs, OTPs, and PANs,
 * while preserving safe hospital identifiers and future appointment dates.
 */

const PROTECTED_TOKEN_RE =
  /(?:\[Policy:\s*POL-[A-Z]+-\d+\]|\b(?:POL-[A-Z]+-\d+|PT-\d+|DOC-\d+|APT-\d+|TKT-\d+|REC-\d+|SLT-[0-9-]+|(?:CD|GM|OR|PD|GY|LB)-\d+|20\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))\b)/g;

const ABHA_RE = /\b\d{2}[-\s]\d{4}[-\s]\d{4}[-\s]\d{4}\b/g;
const AADHAAR_RE = /(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)/g;
const EXPLICIT_DOB_RE =
  /\b(dob|date of birth|born on|birth date|janam\s*(?:tithi|tarikh)|huttida\s*dinanka)\s*[:\-is\s]*(\d{1,4}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})/gi;
const HISTORICAL_ISO_DATE_RE =
  /\b(?:19\d{2}|200\d|201\d)-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b/g;
const HISTORICAL_DMY_DATE_RE =
  /\b(?:0?[1-9]|[12]\d|3[01])[/-](?:0?[1-9]|1[0-2])[/-](?:19\d{2}|200\d|201\d)\b/g;
const OTP_RE = /\b(otp|verification code|pin)\b(\s*(?:is|:|=|-)?\s*)\d{4,6}\b/gi;
const PAN_RE = /\b[A-Z]{5}\d{4}[A-Z]\b/g;
const PHONE_RE =
  /(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)|(?<!\d)\+?91[\s-]?\d{2,4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)|(?<!\d)0\d{2,4}[-\s]\d{3,4}[-\s]\d{4}(?!\d)|(?<!\d)(?:\+\d{1,3}[\s-]?)?(?:\d[\s-]?){7,11}\d(?!\d)/g;

export function maskPhoneJs(raw) {
  const digits = String(raw || "").replace(/\D/g, "");
  if (digits.length >= 8) {
    const last4 = digits.slice(-4);
    if (digits.startsWith("91") && digits.length >= 12) {
      return `+91-XXXX-XX${last4}`;
    }
    return digits.length === 10 && /^[6-9]/.test(digits)
      ? `+91-XXXX-XX${last4}`
      : `XXXX-XX${last4}`;
  }
  if (digits.length >= 4) {
    return `XXXX-${digits.slice(-4)}`;
  }
  return "[REDACTED-PHONE]";
}

export function scrubPii(text) {
  if (!text) return "";
  const placeholders = {};
  let working = String(text).replace(PROTECTED_TOKEN_RE, (match) => {
    const key = `__SAFE_TOKEN_${Object.keys(placeholders).length}__`;
    placeholders[key] = match;
    return key;
  });

  working = working
    .replace(ABHA_RE, "[REDACTED-ABHA]")
    .replace(AADHAAR_RE, "[REDACTED-AADHAAR]")
    .replace(EXPLICIT_DOB_RE, (_, prefix) => `${prefix}: [REDACTED-DOB]`)
    .replace(HISTORICAL_ISO_DATE_RE, "[REDACTED-DOB]")
    .replace(HISTORICAL_DMY_DATE_RE, "[REDACTED-DOB]")
    .replace(OTP_RE, (_, label, sep) => `${label}${sep}[REDACTED-OTP]`)
    .replace(PAN_RE, "[REDACTED-PAN]")
    .replace(PHONE_RE, (match) => maskPhoneJs(match));

  for (const [key, orig] of Object.entries(placeholders)) {
    working = working.replaceAll(key, orig);
  }
  return working;
}
