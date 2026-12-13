import React, { useState } from "react";
import { CheckCircle2, ClipboardCheck, Shield, Users } from "lucide-react";

const STATUS_COLUMNS = [
  { key: "NEEDS_REVIEW", label: "Needs Review", badgeClass: "bg-[#FF3B30]/10 text-[#D70015]" },
  { key: "READY_TO_CALL", label: "Ready to Call", badgeClass: "bg-[#FF9F0A]/12 text-[#B25000]" },
  { key: "RESOLVED", label: "Resolved", badgeClass: "bg-[#34C759]/12 text-[#1A7F37]" },
];

export default function CallbacksAuditTab({
  patients = [],
  tickets,
  auditLogs,
  aiBoundary,
  onUpdateTicketStatus,
}) {
  const [tierFilter, setTierFilter] = useState("ALL");

  const filteredLogs = (auditLogs || []).filter(
    (log) => tierFilter === "ALL" || log.tier === tierFilter
  );

  return (
    <div className="flex flex-col gap-5">
      {/* Callback Tickets Board */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2">
            <ClipboardCheck className="w-4 h-4 text-[#0071E3]" />
            <h2 className="text-[15px] font-semibold text-[#1D1D1F]">
              Staff Callback Queue
            </h2>
          </div>
          <span className="text-[12px] text-[#6E6E73] tabular-nums">
            {tickets.length} Total Tickets
          </span>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          {STATUS_COLUMNS.map((col) => {
            const colTickets = (tickets || []).filter((t) => t.status === col.key);
            return (
              <div
                key={col.key}
                className="rounded-2xl bg-[#F5F5F7] border border-black/[0.05] p-3.5 space-y-3"
              >
                <div className="flex items-center justify-between">
                  <span className={`px-2.5 py-0.5 rounded-full text-[11px] font-semibold ${col.badgeClass}`}>
                    {col.label}
                  </span>
                  <span className="text-[11px] font-medium text-[#6E6E73] tabular-nums">
                    {colTickets.length}
                  </span>
                </div>

                {colTickets.length === 0 ? (
                  <p className="text-[12px] text-[#6E6E73] py-6 text-center">
                    No tickets
                  </p>
                ) : (
                  <div className="space-y-2.5">
                    {colTickets.map((t) => (
                      <div
                        key={t.ticket_id}
                        className="rounded-xl bg-white border border-black/[0.06] p-3 shadow-[0_1px_4px_rgba(0,0,0,0.03)] space-y-2"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-mono text-[11px] font-medium text-[#6E6E73] tabular-nums">
                            {t.ticket_id}
                          </span>
                          <span
                            className={`text-[10px] font-semibold px-2 py-0.5 rounded-full ${
                              t.urgency === "RED"
                                ? "bg-[#FF3B30]/10 text-[#D70015]"
                                : t.urgency === "AMBER"
                                ? "bg-[#FF9F0A]/12 text-[#B25000]"
                                : "bg-[#34C759]/12 text-[#1A7F37]"
                            }`}
                          >
                            {t.urgency}
                          </span>
                        </div>
                        <p className="text-[12px] text-[#1D1D1F] leading-snug">
                          {t.summary}
                        </p>
                        <div className="text-[10px] text-[#6E6E73] flex items-center justify-between">
                          <span>{t.escalation_reason}</span>
                          <span className="tabular-nums">{t.patient_id || "Guest"}</span>
                        </div>

                        <div className="flex flex-wrap gap-1.5 pt-1">
                          {col.key !== "READY_TO_CALL" && (
                            <button
                              onClick={() => onUpdateTicketStatus(t.ticket_id, "READY_TO_CALL")}
                              className="text-[11px] px-2.5 py-1 rounded-full bg-[#F5F5F7] hover:bg-black/[0.07] text-[#1D1D1F] font-medium transition"
                            >
                              Mark Ready
                            </button>
                          )}
                          {col.key !== "RESOLVED" && (
                            <button
                              onClick={() => onUpdateTicketStatus(t.ticket_id, "RESOLVED")}
                              className="inline-flex items-center gap-1 text-[11px] px-2.5 py-1 rounded-full bg-[#34C759]/12 hover:bg-[#34C759]/20 text-[#1A7F37] font-medium transition"
                            >
                              <CheckCircle2 className="w-3 h-3" /> Resolve
                            </button>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {/* Registered Patients & EHR Records Table */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-2">
            <Users className="w-4 h-4 text-[#0071E3]" />
            <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
              Registered Patients &amp; EHR Records
            </h3>
          </div>
          <span className="text-[12px] text-[#6E6E73] tabular-nums">
            {patients.length} Patients in SQLite
          </span>
        </div>

        <div className="overflow-x-auto max-h-80 overflow-y-auto">
          <table className="w-full text-left text-[12px]">
            <thead className="text-[11px] text-[#6E6E73] border-b border-black/[0.06]">
              <tr>
                <th className="py-2 pr-3 font-medium">Patient ID</th>
                <th className="py-2 pr-3 font-medium">Full Name</th>
                <th className="py-2 pr-3 font-medium">Masked Phone</th>
                <th className="py-2 pr-3 font-medium">Masked DOB</th>
                <th className="py-2 pr-3 font-medium">Journey State</th>
                <th className="py-2 pr-3 font-medium">Active Appointments</th>
                <th className="py-2 font-medium">Lab Report Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-black/[0.05]">
              {patients.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-[#6E6E73]">
                    No registered patients found.
                  </td>
                </tr>
              ) : (
                patients.map((p) => (
                  <tr key={p.patient_id} className="hover:bg-[#F5F5F7]/70 transition">
                    <td className="py-2.5 pr-3 font-mono text-[11px] font-medium text-[#0071E3] tabular-nums whitespace-nowrap">
                      {p.patient_id}
                    </td>
                    <td className="py-2.5 pr-3 font-medium text-[#1D1D1F] whitespace-nowrap">
                      {p.name}
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-[11px] text-[#1D1D1F] tabular-nums whitespace-nowrap">
                      {p.masked_phone || "—"}
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-[11px] text-[#6E6E73] tabular-nums whitespace-nowrap">
                      {p.masked_dob || "—"}
                    </td>
                    <td className="py-2.5 pr-3 whitespace-nowrap">
                      <span className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-[#0071E3]/10 text-[#005BB5]">
                        {p.journey_state}
                      </span>
                    </td>
                    <td className="py-2.5 pr-3 text-[#1D1D1F] max-w-[220px] truncate">
                      {p.active_appointments || "None"}
                    </td>
                    <td className="py-2.5 text-[#6E6E73] max-w-[200px] truncate">
                      {p.lab_report_status || "No active reports"}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* AI Boundary Disclosure Panel */}
      {aiBoundary && (
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
          <div className="flex items-center gap-2 mb-3.5">
            <Shield className="w-4 h-4 text-[#0071E3]" />
            <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
              AI Boundary &amp; Human Oversight Policy
            </h3>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-[12px]">
            <div className="rounded-xl bg-[#F5F5F7] p-3.5 space-y-1.5">
              <div className="font-semibold text-[#0071E3]">AI Models Used</div>
              <ul className="space-y-1 text-[#1D1D1F]">
                {(aiBoundary.ai_models_used || []).map((item, idx) => (
                  <li key={idx}>• {item}</li>
                ))}
              </ul>
            </div>
            <div className="rounded-xl bg-[#F5F5F7] p-3.5 space-y-1.5">
              <div className="font-semibold text-[#1A7F37]">Deterministic Rules</div>
              <ul className="space-y-1 text-[#1D1D1F]">
                {(aiBoundary.deterministic_rules || []).map((item, idx) => (
                  <li key={idx}>• {item}</li>
                ))}
              </ul>
            </div>
            <div className="rounded-xl bg-[#F5F5F7] p-3.5 space-y-1.5">
              <div className="font-semibold text-[#B25000]">Human Oversight</div>
              <ul className="space-y-1 text-[#1D1D1F]">
                {(aiBoundary.human_oversight_required || []).map((item, idx) => (
                  <li key={idx}>• {item}</li>
                ))}
              </ul>
            </div>
          </div>
        </div>
      )}

      {/* Masked Audit Log History */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
        <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
          <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
            PII-Masked Audit Log
          </h3>
          <div className="bg-[#F5F5F7] p-1 rounded-full inline-flex gap-1">
            {["ALL", "GREEN", "AMBER", "RED"].map((t) => (
              <button
                key={t}
                onClick={() => setTierFilter(t)}
                className={`text-[11px] px-3 py-1 rounded-full font-medium transition ${
                  tierFilter === t
                    ? "bg-white text-[#1D1D1F] shadow-sm"
                    : "text-[#6E6E73] hover:text-[#1D1D1F]"
                }`}
              >
                {t}
              </button>
            ))}
          </div>
        </div>

        <div className="overflow-x-auto max-h-80 overflow-y-auto">
          <table className="w-full text-left text-[12px]">
            <thead className="text-[11px] text-[#6E6E73] border-b border-black/[0.06]">
              <tr>
                <th className="py-2 pr-3 font-medium">Time</th>
                <th className="py-2 pr-3 font-medium">Actor</th>
                <th className="py-2 pr-3 font-medium">Event</th>
                <th className="py-2 pr-3 font-medium">Tier</th>
                <th className="py-2 font-medium">Masked Payload</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-black/[0.05]">
              {filteredLogs.slice(0, 40).map((log) => (
                <tr key={log.log_id} className="hover:bg-[#F5F5F7]/70 transition">
                  <td className="py-2 pr-3 font-mono text-[11px] text-[#6E6E73] whitespace-nowrap tabular-nums">
                    {log.created_at?.slice(11, 19) || log.created_at}
                  </td>
                  <td className="py-2 pr-3 font-medium text-[#1D1D1F]">
                    {log.actor}
                  </td>
                  <td className="py-2 pr-3 text-[#6E6E73]">{log.event_type}</td>
                  <td className="py-2 pr-3">
                    <span
                      className={`text-[10px] font-semibold px-2 py-0.5 rounded-full ${
                        log.tier === "RED"
                          ? "bg-[#FF3B30]/10 text-[#D70015]"
                          : log.tier === "AMBER"
                          ? "bg-[#FF9F0A]/12 text-[#B25000]"
                          : "bg-[#34C759]/12 text-[#1A7F37]"
                      }`}
                    >
                      {log.tier}
                    </span>
                  </td>
                  <td className="py-2 font-mono text-[11px] text-[#6E6E73] max-w-md truncate">
                    {log.masked_payload}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
