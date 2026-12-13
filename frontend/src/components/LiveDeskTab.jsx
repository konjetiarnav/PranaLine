import React, { useEffect, useRef } from "react";
import {
  AlertTriangle,
  Check,
  Clock,
  Info,
  MessageCircle,
  PhoneForwarded,
  ShieldAlert,
  UserCheck,
} from "lucide-react";

const JOURNEY_STEPS = [
  { key: "NEW_CALLER", label: "New Caller" },
  { key: "VERIFIED", label: "Verified" },
  { key: "PRE_VISIT_INTAKE", label: "Pre-Visit Intake" },
  { key: "BOOKED", label: "Booked" },
  { key: "IN_HOSPITAL", label: "In Hospital" },
  { key: "POST_VISIT_FOLLOWUP", label: "Post-Visit Follow-Up" },
];

const LATENCY_TARGET_MS = 1500;

function formatMs(val) {
  if (val === null || val === undefined) return "— ms";
  return `${Math.round(val)} ms`;
}

function renderWithMaskedPiiPills(text, isCallerBubble) {
  if (!text) return null;
  const regex = /(\+91-XXXX-XX\d{2,4}|XXXX-XX\d{2,4}|XXXX-\d{4}|DOB-\[REDACTED\]|\[REDACTED-[A-Z0-9-]+\]|\[REDACTED_[A-Z0-9_]+\])/g;
  const parts = String(text).split(regex);
  return parts.map((part, idx) => {
    if (idx % 2 === 1) {
      return (
        <span
          key={idx}
          className={`inline-block mx-0.5 px-1.5 py-0.5 rounded-md font-mono text-[11px] tabular-nums ${
            isCallerBubble
              ? "bg-white/20 text-white"
              : "bg-black/[0.08] text-[#1D1D1F]"
          }`}
        >
          {part}
        </span>
      );
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

export default function LiveDeskTab({
  journeyState,
  distress,
  latency,
  sbarAlert,
  transcripts,
  extractedRecord,
  intent,
  humanTakenOver,
  takingOver,
  onTakeOverCall,
  onOpenAiBoundary,
}) {
  const scrollContainerRef = useRef(null);

  useEffect(() => {
    const el = scrollContainerRef.current;
    if (el) {
      el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    }
  }, [transcripts]);

  const currentIdx = JOURNEY_STEPS.findIndex((s) => s.key === journeyState);
  const isEscalated = journeyState === "ESCALATED";

  const score = Math.min(100, Math.max(0, Number(distress?.score ?? 0)));
  const tier = distress?.tier || "GREEN";
  const distressColor =
    score >= 75
      ? "bg-[#FF3B30]"
      : score >= 55
      ? "bg-[#FF9F0A]"
      : "bg-[#34C759]";

  const sttMs = latency?.stt_ms ?? null;
  const llmMs = latency?.llm_ms ?? null;
  const ttsMs = latency?.tts_ms ?? null;
  const computedE2E =
    latency?.e2e_ms ??
    (sttMs !== null || llmMs !== null || ttsMs !== null
      ? Number(sttMs || 0) + Number(llmMs || 0) + Number(ttsMs || 0)
      : null);

  const sttPct = sttMs ? Math.min(100, (sttMs / LATENCY_TARGET_MS) * 100) : 0;
  const llmPct = llmMs ? Math.min(100 - sttPct, (llmMs / LATENCY_TARGET_MS) * 100) : 0;
  const ttsPct = ttsMs
    ? Math.min(100 - sttPct - llmPct, (ttsMs / LATENCY_TARGET_MS) * 100)
    : 0;
  const overBudget = computedE2E !== null && computedE2E > LATENCY_TARGET_MS;

  const showExpandedSbar = Boolean(sbarAlert) || humanTakenOver;
  const isRedSbar = sbarAlert?.urgency === "RED";

  return (
    <div className="flex flex-col gap-5">
      {/* 1. Minimalist Journey Stepper */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] px-5 py-4">
        <div className="flex items-center justify-between mb-3">
          <span className="text-[12px] font-semibold text-[#1D1D1F]">
            Patient Journey State
          </span>
          {isEscalated ? (
            <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full bg-[#FF3B30]/10 text-[#D70015] text-[11px] font-semibold">
              <ShieldAlert className="w-3 h-3" /> Escalated to Human Staff
            </span>
          ) : (
            <span className="text-[11px] text-[#6E6E73] tabular-nums">
              {currentIdx >= 0 ? `Step ${currentIdx + 1} of ${JOURNEY_STEPS.length}` : journeyState}
            </span>
          )}
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2">
          {JOURNEY_STEPS.map((step, idx) => {
            const isCompleted = !isEscalated && currentIdx > idx;
            const isActive = !isEscalated && currentIdx === idx;
            return (
              <div
                key={step.key}
                className={`rounded-xl px-2.5 py-2 border transition flex items-center gap-2 ${
                  isActive
                    ? "bg-[#0071E3] border-[#0071E3] text-white shadow-[0_2px_8px_rgba(0,113,227,0.22)]"
                    : isCompleted
                    ? "bg-[#34C759]/10 border-[#34C759]/25 text-[#1A7F37]"
                    : "bg-[#F5F5F7] border-black/[0.04] text-[#6E6E73]"
                }`}
              >
                <span
                  className={`h-4 w-4 rounded-full flex items-center justify-center text-[10px] font-bold shrink-0 ${
                    isActive
                      ? "bg-white text-[#0071E3]"
                      : isCompleted
                      ? "bg-[#34C759] text-white"
                      : "bg-black/[0.08] text-[#6E6E73]"
                  }`}
                >
                  {isCompleted ? <Check className="w-2.5 h-2.5" /> : idx + 1}
                </span>
                <span className="text-[11px] font-medium truncate">{step.label}</span>
              </div>
            );
          })}
        </div>
      </div>

      {/* 2. 2-Card Telemetry & Extraction Row */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
        {/* Card A: Live Extracted Patient Record */}
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
          <div className="flex items-center justify-between mb-3.5">
            <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
              Live Extracted Patient Record
            </h3>
            <span className="text-[11px] font-medium text-[#6E6E73] tabular-nums">
              {extractedRecord?.patient_id || "Unregistered"}
            </span>
          </div>

          <dl className="grid grid-cols-2 gap-x-4 gap-y-2.5 text-[12px]">
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Name</dt>
              <dd className="font-medium text-[#1D1D1F] truncate">
                {extractedRecord?.name || "—"}
              </dd>
            </div>
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Masked Phone</dt>
              <dd className="font-mono text-[11px] text-[#1D1D1F] tabular-nums">
                {extractedRecord?.masked_phone || "—"}
              </dd>
            </div>
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Masked DOB</dt>
              <dd className="font-mono text-[11px] text-[#1D1D1F] tabular-nums">
                {extractedRecord?.masked_dob || "—"}
              </dd>
            </div>
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Intent Class</dt>
              <dd className="font-medium text-[#0071E3]">
                {extractedRecord?.intent || intent || "Logistical"}
              </dd>
            </div>
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Department</dt>
              <dd className="font-medium text-[#1D1D1F] truncate">
                {extractedRecord?.department || "—"}
              </dd>
            </div>
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Doctor</dt>
              <dd className="font-medium text-[#1D1D1F] truncate">
                {extractedRecord?.doctor_name || "—"}
              </dd>
            </div>
            <div>
              <dt className="text-[#6E6E73] text-[11px]">Appointment Slot</dt>
              <dd className="font-medium text-[#1D1D1F] tabular-nums truncate">
                {extractedRecord?.appointment_slot || "—"}
              </dd>
            </div>
            <div className="pt-1 border-t border-black/[0.05]">
              <dt className="text-[#6E6E73] text-[11px]">Intake / Prep Status</dt>
              <dd className="font-medium text-[#1D1D1F] mt-0.5 truncate">
                {extractedRecord?.intake_status || "Pending"}
              </dd>
            </div>
          </dl>
        </div>

        {/* Card B: Safety & Latency Budget */}
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5 flex flex-col justify-between gap-4">
          {/* Acoustic Distress Meter */}
          <div>
            <div className="flex items-center justify-between mb-1.5">
              <span className="text-[13px] font-semibold text-[#1D1D1F]">
                Acoustic Distress Sidecar
              </span>
              <span className="text-[12px] font-semibold tabular-nums text-[#1D1D1F]">
                {Math.round(score)} / 100{" "}
                <span className="text-[11px] font-medium text-[#6E6E73]">
                  ({tier})
                </span>
              </span>
            </div>
            <div className="h-2.5 w-full rounded-full bg-[#F5F5F7] overflow-hidden">
              <div
                className={`h-full rounded-full transition-all duration-300 ${distressColor}`}
                style={{ width: `${Math.max(4, score)}%` }}
              />
            </div>
            <div className="flex justify-between text-[11px] text-[#6E6E73] tabular-nums mt-1.5">
              <span>RMS Energy: {Number(distress?.rms_level ?? 0).toFixed(3)}</span>
              <span>Onset Rate: {Number(distress?.onset_rate_hz ?? 0).toFixed(1)} Hz</span>
            </div>
          </div>

          {/* True E2E Latency Budget Bar */}
          <div className="pt-3 border-t border-black/[0.05]">
            <div className="flex items-center justify-between mb-1.5">
              <span className="text-[13px] font-semibold text-[#1D1D1F]">
                E2E Voice Latency Budget
              </span>
              <span
                className={`text-[12px] font-semibold tabular-nums ${
                  overBudget ? "text-[#D70015]" : "text-[#1A7F37]"
                }`}
              >
                {formatMs(computedE2E)}{" "}
                <span className="text-[11px] font-normal text-[#6E6E73]">
                  / {LATENCY_TARGET_MS} ms
                </span>
              </span>
            </div>

            {/* Stacked Budget Progress Bar */}
            <div className="h-2.5 w-full rounded-full bg-[#F5F5F7] overflow-hidden flex">
              {sttPct > 0 && (
                <div
                  className="h-full bg-[#0071E3] transition-all duration-300"
                  style={{ width: `${sttPct}%` }}
                  title={`STT: ${formatMs(sttMs)}`}
                />
              )}
              {llmPct > 0 && (
                <div
                  className="h-full bg-[#34C759] transition-all duration-300"
                  style={{ width: `${llmPct}%` }}
                  title={`LLM TTFT: ${formatMs(llmMs)}`}
                />
              )}
              {ttsPct > 0 && (
                <div
                  className="h-full bg-[#FF9F0A] transition-all duration-300"
                  style={{ width: `${ttsPct}%` }}
                  title={`TTS TTFB: ${formatMs(ttsMs)}`}
                />
              )}
            </div>

            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[#6E6E73] tabular-nums mt-2">
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-[#0071E3]" />
                STT {formatMs(sttMs)}
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-[#34C759]" />
                LLM TTFT {formatMs(llmMs)}
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-[#FF9F0A]" />
                TTS {formatMs(ttsMs)}
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* 3. Urgent SBAR Handoff Card (Compact on GREEN, Expanded on AMBER/RED) */}
      {!showExpandedSbar ? (
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] px-5 py-3 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 text-[12px] text-[#6E6E73]">
            <span className="h-2 w-2 rounded-full bg-[#34C759]" />
            <span>SBAR Handoff Standby — Autonomous safety guardrails active</span>
          </div>
          <button
            onClick={onTakeOverCall}
            disabled={takingOver}
            className="text-[12px] font-medium text-[#0071E3] hover:text-[#0062C4] transition"
          >
            {takingOver ? "Connecting..." : "Manual Takeover"}
          </button>
        </div>
      ) : (
        <div
          className={`rounded-2xl border p-5 shadow-[0_4px_20px_rgba(0,0,0,0.06)] transition-all ${
            isRedSbar
              ? "bg-[#FF3B30]/[0.06] border-[#FF3B30]/30"
              : "bg-[#FF9F0A]/[0.08] border-[#FF9F0A]/30"
          }`}
        >
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <AlertTriangle
                  className={`w-4 h-4 ${
                    isRedSbar ? "text-[#D70015]" : "text-[#B25000]"
                  }`}
                />
                <span
                  className={`text-[14px] font-semibold ${
                    isRedSbar ? "text-[#D70015]" : "text-[#B25000]"
                  }`}
                >
                  {sbarAlert?.urgency || "AMBER"} SBAR Escalation Handoff
                </span>
              </div>
              <p className="text-[13px] font-medium text-[#1D1D1F]">
                {sbarAlert?.summary ||
                  "Human nurse supervision requested on active conversation."}
              </p>
            </div>

            {humanTakenOver ? (
              <span className="inline-flex items-center gap-1.5 px-4 py-2 rounded-full bg-[#34C759] text-white text-[12px] font-semibold">
                <UserCheck className="w-4 h-4" /> Call Taken Over Live
              </span>
            ) : (
              <button
                onClick={onTakeOverCall}
                disabled={takingOver}
                className="inline-flex items-center gap-1.5 px-5 py-2.5 rounded-full bg-[#FF3B30] hover:bg-[#D70015] text-white text-[13px] font-semibold shadow-[0_2px_10px_rgba(255,59,48,0.28)] transition"
              >
                <PhoneForwarded className="w-4 h-4" />
                {takingOver ? "Connecting Audio..." : "Take Over Call"}
              </button>
            )}
          </div>

          {sbarAlert && (
            <div className="mt-4 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 text-[12px]">
              <div className="rounded-xl bg-white/80 border border-black/[0.06] p-3">
                <div className="text-[11px] font-semibold text-[#6E6E73]">
                  Escalation Reason
                </div>
                <div className="font-medium text-[#1D1D1F] mt-0.5">
                  {sbarAlert.escalation_reason}
                </div>
              </div>
              <div className="rounded-xl bg-white/80 border border-black/[0.06] p-3">
                <div className="text-[11px] font-semibold text-[#6E6E73]">
                  Urgency Tier
                </div>
                <div className="font-semibold text-[#D70015] mt-0.5">
                  {sbarAlert.urgency}
                </div>
              </div>
              <div className="rounded-xl bg-white/80 border border-black/[0.06] p-3">
                <div className="text-[11px] font-semibold text-[#6E6E73]">
                  Collected Data
                </div>
                <div className="text-[#1D1D1F] mt-0.5 truncate">
                  {sbarAlert.collected_data &&
                  Object.keys(sbarAlert.collected_data).length > 0
                    ? Object.entries(sbarAlert.collected_data)
                        .map(([k, v]) => `${k}: ${v}`)
                        .join(", ")
                    : "Captured in session"}
                </div>
              </div>
              <div className="rounded-xl bg-white/80 border border-black/[0.06] p-3">
                <div className="text-[11px] font-semibold text-[#6E6E73]">
                  Recommended Action
                </div>
                <div className="text-[#1D1D1F] mt-0.5">
                  {sbarAlert.recommendation || "Immediate clinician takeover."}
                </div>
              </div>
            </div>
          )}
        </div>
      )}

      {/* 4. iMessage-Style Conversation Stream */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] flex flex-col">
        <div className="px-5 py-3.5 border-b border-black/[0.05] flex items-center justify-between">
          <div className="flex items-center gap-2">
            <MessageCircle className="w-4 h-4 text-[#0071E3]" />
            <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
              Live Conversation Transcript
            </h3>
          </div>
          <span className="text-[11px] text-[#6E6E73]">
            Deterministic PII Masking Active
          </span>
        </div>

        <div
          ref={scrollContainerRef}
          className="p-5 space-y-3.5 max-h-[380px] min-h-[260px] overflow-y-auto"
        >
          {transcripts.length === 0 ? (
            <div className="h-52 flex flex-col items-center justify-center text-center space-y-1.5">
              <p className="text-[13px] font-medium text-[#1D1D1F]">
                Waiting for conversation
              </p>
              <p className="text-[12px] text-[#6E6E73] max-w-sm">
                Start a browser voice call or send a message through the Web / WhatsApp companion to inspect live PII-masked turns.
              </p>
            </div>
          ) : (
            transcripts.map((t, idx) => {
              const isCaller = t.speaker === "CALLER";
              const isSystem = t.speaker === "SYSTEM" || t.speaker === "HUMAN_STAFF";
              const timeStr = t.timestamp
                ? new Date(t.timestamp).toLocaleTimeString([], {
                    hour: "2-digit",
                    minute: "2-digit",
                  })
                : "";

              if (isSystem) {
                return (
                  <div key={idx} className="flex justify-center">
                    <div className="px-3.5 py-1 rounded-full bg-[#F5F5F7] border border-black/[0.06] text-[11px] text-[#6E6E73] text-center">
                      {t.text}
                    </div>
                  </div>
                );
              }

              return (
                <div
                  key={idx}
                  className={`flex flex-col ${
                    isCaller ? "items-end" : "items-start"
                  }`}
                >
                  <div className="flex items-center gap-1.5 mb-1 px-1 text-[10px] text-[#6E6E73]">
                    <span className="font-medium">
                      {isCaller ? "Caller" : "PranaLine"}
                    </span>
                    {t.channel === "whatsapp" && (
                      <span className="px-1.5 py-0.2 rounded-full bg-[#34C759]/12 text-[#1A7F37] font-medium">
                        WhatsApp
                      </span>
                    )}
                    {timeStr && (
                      <span className="inline-flex items-center gap-0.5 tabular-nums">
                        <Clock className="w-2.5 h-2.5" />
                        {timeStr}
                      </span>
                    )}
                  </div>

                  <div
                    className={`max-w-[82%] px-4 py-2.5 text-[13px] leading-relaxed ${
                      isCaller
                        ? "bg-[#0071E3] text-white rounded-[20px] rounded-br-[6px]"
                        : "bg-[#E9E9EB] text-[#1D1D1F] rounded-[20px] rounded-bl-[6px]"
                    }`}
                  >
                    {renderWithMaskedPiiPills(t.text, isCaller)}
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* 5. Subtle Footer Link */}
      <div className="flex items-center justify-between px-1 text-[12px] text-[#6E6E73]">
        <span>PranaCare Hospital Operations Console</span>
        <button
          type="button"
          onClick={onOpenAiBoundary}
          className="inline-flex items-center gap-1.5 text-[#0071E3] hover:text-[#0062C4] font-medium transition"
        >
          <Info className="w-3.5 h-3.5" />
          AI Boundary &amp; Safety Disclosure
        </button>
      </div>
    </div>
  );
}
