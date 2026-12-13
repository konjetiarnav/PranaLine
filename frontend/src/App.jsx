import React, { useEffect, useRef, useState } from "react";
import { Room } from "livekit-client";
import {
  Activity,
  BarChart3,
  ClipboardList,
  HeartPulse,
  RotateCcw,
  ShieldCheck,
  X,
} from "lucide-react";

import PatientCallerPanel from "./components/PatientCallerPanel";
import LiveDeskTab from "./components/LiveDeskTab";
import CallbacksAuditTab from "./components/CallbacksAuditTab";
import AnalyticsEvalsTab from "./components/AnalyticsEvalsTab";
import { scrubPii } from "./utils/piiScrubber";

export async function apiGet(path) {
  const res = await fetch(path);
  if (!res.ok) throw new Error(`GET ${path} -> ${res.status}`);
  return res.json();
}

export async function apiPost(path, body = {}) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`POST ${path} -> ${res.status}`);
  return res.json();
}

export async function apiPatch(path, body = {}) {
  const res = await fetch(path, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`PATCH ${path} -> ${res.status}`);
  return res.json();
}

const DEFAULT_DISTRESS = {
  score: 12.0,
  tier: "GREEN",
  rms_level: 0.03,
  onset_rate_hz: 2.1,
};

const DEFAULT_LATENCY = {
  stt_ms: null,
  llm_ms: null,
  tts_ms: null,
  e2e_ms: null,
};

const DEFAULT_RECORD = {
  patient_id: "",
  name: "",
  masked_phone: "",
  masked_dob: "",
  intent: "Logistical",
  department: "",
  doctor_name: "",
  appointment_slot: "",
  intake_status: "Pending",
};

export default function App() {
  const [activeTab, setActiveTab] = useState("live");
  const [wsConnected, setWsConnected] = useState(false);

  // Shared Demo State
  const [sessionId, setSessionId] = useState("demo-session");
  const [language, setLanguage] = useState("auto");
  const [detectedLanguage, setDetectedLanguage] = useState("en-IN");
  const [selectedPatientId, setSelectedPatientId] = useState("");
  const [simulateFailure, setSimulateFailure] = useState(false);
  const [intent, setIntent] = useState("Logistical");
  const [extractedRecord, setExtractedRecord] = useState(DEFAULT_RECORD);
  const [showAiBoundaryModal, setShowAiBoundaryModal] = useState(false);

  // Data Collections
  const [patients, setPatients] = useState([]);
  const [appointments, setAppointments] = useState([]);
  const [tickets, setTickets] = useState([]);
  const [auditLogs, setAuditLogs] = useState([]);
  const [analytics, setAnalytics] = useState(null);
  const [evalReport, setEvalReport] = useState(null);
  const [aiBoundary, setAiBoundary] = useState(null);

  // Live Call Telemetry
  const [journeyState, setJourneyState] = useState("NEW_CALLER");
  const [distress, setDistress] = useState(DEFAULT_DISTRESS);
  const [latency, setLatency] = useState(DEFAULT_LATENCY);
  const [sbarAlert, setSbarAlert] = useState(null);
  const [transcripts, setTranscripts] = useState([]);
  // Starts explicitly empty so the Phone Preview shows placeholder state until booked
  const [latestCard, setLatestCard] = useState(null);
  const [humanTakenOver, setHumanTakenOver] = useState(false);
  const [takingOver, setTakingOver] = useState(false);
  const [outreachPending, setOutreachPending] = useState(false);
  const [callResetKey, setCallResetKey] = useState(0);
  const [analyticsLoading, setAnalyticsLoading] = useState(false);
  const [analyticsError, setAnalyticsError] = useState("");
  const [evalRunning, setEvalRunning] = useState(false);

  const supervisorRoomRef = useRef(null);
  const handleWsMessageRef = useRef(null);

  async function refreshStaticData() {
    try {
      const [cfg, pats, appts, tix, logs, stats, ev] = await Promise.all([
        apiGet("/api/config"),
        apiGet("/api/patients"),
        apiGet("/api/appointments"),
        apiGet("/api/callbacks"),
        apiGet("/api/audit-logs?limit=100"),
        apiGet("/api/analytics"),
        apiGet("/api/evals/report"),
      ]);
      setAiBoundary(cfg.ai_boundary || null);
      setSimulateFailure(Boolean(cfg.simulate_hms_failure));
      setPatients(pats.patients || []);
      setAppointments(appts.appointments || []);
      setTickets(tix.tickets || []);
      setAuditLogs(logs.audit_logs || []);
      setAnalytics(stats);
      setEvalReport(ev);
    } catch (err) {
      console.error("Failed to fetch initial state:", err);
    }
  }

  function handleWsMessage(msg) {
    const { type, data, timestamp } = msg;
    if (!type) return;

    if (type === "snapshot" && data) {
      setSimulateFailure(Boolean(data.simulate_hms_failure));
      if (data.patients) setPatients(data.patients);
      if (data.callback_tickets) setTickets(data.callback_tickets);
      if (data.audit_logs) setAuditLogs(data.audit_logs);
      if (data.analytics) setAnalytics(data.analytics);
    } else if (type === "transcript" && data) {
      const scrubbedData = {
        ...data,
        text: scrubPii(data.text || ""),
      };
      setTranscripts((prev) => {
        if (scrubbedData.message_id && prev.some((m) => m.message_id === scrubbedData.message_id)) {
          return prev;
        }
        return [...prev, { ...scrubbedData, timestamp }];
      });
      const activeLang = data.active_language || data.language;
      if (activeLang) setDetectedLanguage(activeLang);
      if (data.intent) setIntent(data.intent);
      if (
        data.stt_ms !== undefined ||
        data.llm_ms !== undefined ||
        data.tts_ms !== undefined ||
        data.e2e_ms !== undefined
      ) {
        setLatency((prev) => ({
          stt_ms: data.stt_ms ?? prev.stt_ms,
          llm_ms: data.llm_ms ?? prev.llm_ms,
          tts_ms: data.tts_ms ?? prev.tts_ms,
          e2e_ms: data.e2e_ms ?? prev.e2e_ms,
        }));
      }
      if (data.distress_score !== undefined) {
        setDistress((prev) => ({
          ...prev,
          score: data.distress_score,
          tier: data.tier || prev.tier,
        }));
      }
    } else if (type === "language_detected" && (data?.active_language || data?.language)) {
      setDetectedLanguage(data.active_language || data.language);
    } else if (type === "intent_updated" && data?.intent) {
      setIntent(data.intent);
      setExtractedRecord((prev) => ({ ...prev, intent: data.intent }));
    } else if (type === "extracted_record" && data) {
      setExtractedRecord((prev) => ({ ...prev, ...data }));
      if (data.intent) setIntent(data.intent);
    } else if (type === "distress" && data) {
      setDistress(data);
    } else if (type === "latency" && data) {
      setLatency((prev) => ({
        stt_ms: data.stt_ms ?? prev.stt_ms,
        llm_ms: data.llm_ms ?? prev.llm_ms,
        tts_ms: data.tts_ms ?? prev.tts_ms,
        e2e_ms: data.e2e_ms ?? prev.e2e_ms,
      }));
    } else if ((type === "journey_state" || type === "state_update") && data?.journey_state) {
      setJourneyState(data.journey_state);
      if (data.patient_id) setSelectedPatientId(data.patient_id);
      if (data.patient_name) {
        setExtractedRecord((prev) => ({
          ...prev,
          patient_id: data.patient_id || prev.patient_id,
          name: data.patient_name,
        }));
      }
      if (data.patient_id && (data.journey_state === "VERIFIED" || data.journey_state === "BOOKED")) {
        apiGet("/api/patients").then((r) => setPatients(r.patients || [])).catch(() => {});
      }
      if (data.journey_state === "BOOKED") {
        if (data.token_number || data.appointment_id || data.journey_card_url || data.card_url) {
          setLatestCard((prev) => ({
            ...(prev || {}),
            ...data,
            card_url:
              data.journey_card_url ||
              data.card_url ||
              (data.token_number ? `/api/cards/${data.token_number}.png` : prev?.card_url),
          }));
        } else {
          apiGet("/api/appointments")
            .then((r) => {
              const list = r.appointments || [];
              setAppointments(list);
              if (list.length > 0) {
                const match =
                  (data.patient_id && list.find((a) => a.patient_id === data.patient_id)) || list[0];
                if (match) {
                  setLatestCard((prev) => prev || {
                    ...match,
                    card_url: match.card_image_path || `/api/cards/${match.token_number}.png`,
                    journey_card_url: match.card_image_path || `/api/cards/${match.token_number}.png`,
                  });
                }
              }
            })
            .catch(() => {});
        }
      }
    } else if (type === "sbar_alert" && data) {
      setSbarAlert(data);
      apiGet("/api/callbacks").then((r) => setTickets(r.tickets || [])).catch(() => {});
      apiGet("/api/audit-logs?limit=100").then((r) => setAuditLogs(r.audit_logs || [])).catch(() => {});
    } else if (
      (type === "journey_card" || type === "journey_card_ready" || type === "recap_audio_ready") &&
      data
    ) {
      const isAudioReady =
        type === "recap_audio_ready" || type === "journey_card_ready" || Boolean(data.recap_audio_url);
      setLatestCard((prev) => ({
        ...(prev || {}),
        ...data,
        ready: isAudioReady ? true : Boolean(prev?.ready || data.ready),
        audio_generating: isAudioReady ? false : Boolean(data.audio_generating),
      }));
      setExtractedRecord((prev) => ({
        ...prev,
        patient_id: data.patient_id || prev.patient_id,
        name: data.patient_name || prev.name,
        department: data.department || prev.department,
        doctor_name: data.doctor_name || prev.doctor_name,
        appointment_slot:
          data.appointment_date && data.appointment_time
            ? `${data.appointment_date} ${data.appointment_time}`
            : prev.appointment_slot,
        token_number: data.token_number || prev.token_number,
        intake_status: data.prep_instructions || prev.intake_status,
      }));
      apiGet("/api/appointments").then((r) => setAppointments(r.appointments || [])).catch(() => {});
    } else if (type === "patients_updated" && data) {
      if (Array.isArray(data.patients)) {
        setPatients(data.patients);
      } else {
        apiGet("/api/patients").then((r) => setPatients(r.patients || [])).catch(() => {});
      }
      const nextSelected = data.selected_patient_id || data.patient_id;
      if (nextSelected) setSelectedPatientId(nextSelected);
    } else if (type === "outreach_started") {
      setOutreachPending(true);
    } else if (type === "simulate_failure_toggled" && data) {
      setSimulateFailure(Boolean(data.simulate_hms_failure));
    } else if (type === "callback_updated") {
      apiGet("/api/callbacks").then((r) => setTickets(r.tickets || [])).catch(() => {});
    } else if (type === "eval_report_updated" && data) {
      setEvalReport(data);
    } else if (type === "takeover_status" && data?.human_taken_over) {
      setHumanTakenOver(true);
      setJourneyState("ESCALATED");
    }
  }

  handleWsMessageRef.current = handleWsMessage;

  useEffect(() => {
    refreshStaticData();
    let isDisposed = false;
    let ws = null;
    let reconnectTimer = null;

    function connectWebSocket() {
      if (isDisposed) return;
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      const wsUrl = `${proto}://${window.location.host}/ws/dashboard`;
      ws = new WebSocket(wsUrl);

      ws.onopen = () => {
        if (isDisposed) {
          ws.close();
          return;
        }
        setWsConnected(true);
      };

      ws.onmessage = (evt) => {
        if (isDisposed) return;
        try {
          const parsed = JSON.parse(evt.data);
          handleWsMessageRef.current?.(parsed);
        } catch {
          // Ignore malformed WS payloads
        }
      };

      ws.onerror = () => {
        if (!isDisposed) setWsConnected(false);
      };

      ws.onclose = () => {
        if (!isDisposed) {
          setWsConnected(false);
          reconnectTimer = setTimeout(connectWebSocket, 2000);
        }
      };
    }

    connectWebSocket();

    return () => {
      isDisposed = true;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.close();
      }
    };
  }, []);

  async function handleToggleSimulateFailure() {
    const nextVal = !simulateFailure;
    const res = await apiPost("/api/settings/simulate-failure", { enabled: nextVal });
    setSimulateFailure(Boolean(res.simulate_hms_failure));
  }

  async function handleResetDemo() {
    setCallResetKey((k) => k + 1);
    if (supervisorRoomRef.current) {
      try {
        supervisorRoomRef.current.disconnect();
      } catch {}
      supervisorRoomRef.current = null;
    }
    await apiPost("/api/demo/reset?clear_session_only=true", {});
    setSessionId(`pranaline-${Date.now()}`);
    setSelectedPatientId("");
    setTranscripts([]);
    setSbarAlert(null);
    setHumanTakenOver(false);
    setOutreachPending(false);
    setJourneyState("NEW_CALLER");
    setIntent("Logistical");
    setDetectedLanguage("en-IN");
    setLatestCard(null);
    setExtractedRecord(DEFAULT_RECORD);
    setLatency(DEFAULT_LATENCY);
    setDistress(DEFAULT_DISTRESS);
    await refreshStaticData();
  }

  async function refreshAnalyticsAndEvals() {
    setAnalyticsLoading(true);
    setAnalyticsError("");
    try {
      const [stats, ev] = await Promise.all([
        apiGet("/api/analytics"),
        apiGet("/api/evals/report"),
      ]);
      setAnalytics(stats);
      setEvalReport(ev);
    } catch (err) {
      setAnalyticsError(err?.message || "Failed to load analytics & evaluation data.");
    } finally {
      setAnalyticsLoading(false);
    }
  }

  async function handleRunEvalSuite() {
    setEvalRunning(true);
    setAnalyticsError("");
    try {
      const res = await apiPost("/api/evals/run", {});
      setEvalReport(res);
    } catch (err) {
      setAnalyticsError(err?.message || "Failed to run 50-scenario evaluation suite.");
    } finally {
      setEvalRunning(false);
    }
  }

  useEffect(() => {
    if (activeTab === "analytics") {
      refreshAnalyticsAndEvals();
    } else if (activeTab === "callbacks") {
      Promise.all([
        apiGet("/api/patients").then((r) => setPatients(r.patients || [])),
        apiGet("/api/callbacks").then((r) => setTickets(r.tickets || [])),
        apiGet("/api/audit-logs?limit=100").then((r) => setAuditLogs(r.audit_logs || [])),
      ]).catch(() => {});
    }
  }, [activeTab]);

  function handleInboundCallStart() {
    setOutreachPending(false);
    setDetectedLanguage(language !== "auto" ? language : "en-IN");
  }

  function handleCallEnded() {
    setOutreachPending(false);
  }

  function handleDistressOverride(scoreVal) {
    const num = Number(scoreVal) || 0;
    const tier = num > 75 ? "RED" : num >= 55 ? "AMBER" : "GREEN";
    setDistress({
      score: num,
      tier,
      rms_level: Number((0.035 + (num / 100) * 0.34).toFixed(4)),
      onset_rate_hz: Number((2.2 + (num / 100) * 5.2).toFixed(2)),
    });
  }

  async function handleTalkToReceptionist() {
    const targetSession = sessionId || "demo-session";
    try {
      await apiPost(`/api/sessions/${encodeURIComponent(targetSession)}/handoff`, {
        patient_id: selectedPatientId || "",
        reason: "Patient clicked Talk to Receptionist",
      });
    } catch (err) {
      console.error("Receptionist handoff failed:", err);
    }
  }

  async function handleTriggerOutreach() {
    const targetSession = sessionId || "demo-session";
    try {
      const targetPatient = selectedPatientId || "PT-1002";
      await apiPost("/api/outreach/trigger", {
        session_id: targetSession,
        patient_id: targetPatient,
        reason: "Pending lab report & upcoming follow-up reminder",
      });
      setSelectedPatientId(targetPatient);
    } catch (err) {
      console.error("Outreach trigger failed:", err);
    }
  }

  async function handleTakeOverCall() {
    setTakingOver(true);
    try {
      const targetSession = sessionId || "demo-session";
      await apiPost(`/api/sessions/${encodeURIComponent(targetSession)}/takeover`, {});
      setHumanTakenOver(true);
      setJourneyState("ESCALATED");

      try {
        const tok = await apiPost("/api/livekit/token", {
          room_name: targetSession,
          participant_name: "On-Duty Nurse Supervisor",
          role: "supervisor",
          language,
        });
        if (!tok.demo_mode && tok.livekit_url && tok.token) {
          const room = new Room();
          await room.connect(tok.livekit_url, tok.token);
          await room.localParticipant.setMicrophoneEnabled(true);
          const payload = new TextEncoder().encode(
            JSON.stringify({ type: "takeover", human_taken_over: true })
          );
          await room.localParticipant.publishData(payload, { reliable: true });
          supervisorRoomRef.current = room;
        }
      } catch (lkErr) {
        console.warn("LiveKit supervisor audio optional skip:", lkErr);
      }
    } finally {
      setTakingOver(false);
    }
  }

  async function handleUpdateTicketStatus(ticketId, status) {
    await apiPatch(`/api/callbacks/${ticketId}`, { status });
    const res = await apiGet("/api/callbacks");
    setTickets(res.tickets || []);
  }

  const activeTier = sbarAlert?.urgency || distress?.tier || "GREEN";
  const tierStyles =
    activeTier === "RED"
      ? "bg-[#FF3B30]/10 text-[#D70015] border-[#FF3B30]/25"
      : activeTier === "AMBER"
      ? "bg-[#FF9F0A]/12 text-[#B25000] border-[#FF9F0A]/30"
      : "bg-[#34C759]/12 text-[#1A7F37] border-[#34C759]/25";

  const intentStyles =
    intent === "Urgent"
      ? "bg-[#FF3B30]/10 text-[#D70015] border-[#FF3B30]/20"
      : intent === "Administrative"
      ? "bg-[#0071E3]/10 text-[#005BB5] border-[#0071E3]/20"
      : "bg-black/[0.04] text-[#1D1D1F] border-black/[0.06]";

  return (
    <div className="min-h-screen bg-[#F5F5F7] text-[#1D1D1F] flex flex-col">
      {/* Apple-Inspired Frosted Glass Top Bar (Fixed at viewport top so SBAR expansion never shifts it) */}
      <header className="fixed top-0 inset-x-0 z-50 backdrop-blur-xl bg-white/85 border-b border-black/[0.06]">
        <div className="max-w-[1440px] mx-auto px-5 py-3 flex flex-wrap items-center justify-between gap-4">
          {/* Left: Brand */}
          <div className="flex items-center gap-3">
            <div className="h-9 w-9 rounded-xl bg-[#0071E3] flex items-center justify-center shadow-[0_2px_8px_rgba(0,113,227,0.28)]">
              <HeartPulse className="w-5 h-5 text-white" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-[17px] font-semibold tracking-tight text-[#1D1D1F]">
                  PranaLine
                </h1>
                {outreachPending && (
                  <span className="text-[11px] font-medium px-2 py-0.5 rounded-full bg-[#0071E3]/10 text-[#0071E3]">
                    Outbound Active
                  </span>
                )}
              </div>
              <p className="text-[12px] text-[#6E6E73] leading-tight">
                PranaCare Hospital
              </p>
            </div>
          </div>

          {/* Center: iOS Segmented Pill Switcher */}
          <nav className="bg-black/[0.05] p-1 rounded-full inline-flex items-center gap-0.5">
            <button
              onClick={() => setActiveTab("live")}
              className={`inline-flex items-center gap-1.5 px-4 py-1.5 rounded-full text-[13px] font-medium transition-all ${
                activeTab === "live"
                  ? "bg-white text-[#1D1D1F] shadow-[0_1px_4px_rgba(0,0,0,0.08)]"
                  : "text-[#6E6E73] hover:text-[#1D1D1F]"
              }`}
            >
              <Activity className="w-3.5 h-3.5" />
              Live Desk
            </button>
            <button
              onClick={() => setActiveTab("callbacks")}
              className={`inline-flex items-center gap-1.5 px-4 py-1.5 rounded-full text-[13px] font-medium transition-all ${
                activeTab === "callbacks"
                  ? "bg-white text-[#1D1D1F] shadow-[0_1px_4px_rgba(0,0,0,0.08)]"
                  : "text-[#6E6E73] hover:text-[#1D1D1F]"
              }`}
            >
              <ClipboardList className="w-3.5 h-3.5" />
              Callbacks & Audit
            </button>
            <button
              onClick={() => setActiveTab("analytics")}
              className={`inline-flex items-center gap-1.5 px-4 py-1.5 rounded-full text-[13px] font-medium transition-all ${
                activeTab === "analytics"
                  ? "bg-white text-[#1D1D1F] shadow-[0_1px_4px_rgba(0,0,0,0.08)]"
                  : "text-[#6E6E73] hover:text-[#1D1D1F]"
              }`}
            >
              <BarChart3 className="w-3.5 h-3.5" />
              Analytics & Evals
            </button>
          </nav>

          {/* Right: Clean Status Pills + Reset */}
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-black/[0.04] border border-black/[0.06] text-[12px] font-medium text-[#1D1D1F]">
              <span
                className={`h-2 w-2 rounded-full ${
                  wsConnected ? "bg-[#34C759]" : "bg-[#FF3B30]"
                }`}
              />
              {wsConnected ? "WS Live" : "Reconnecting"}
            </div>

            <span
              className={`px-3 py-1 rounded-full text-[12px] font-medium border ${intentStyles}`}
            >
              Intent: {intent}
            </span>

            <span
              className={`px-3 py-1 rounded-full text-[12px] font-semibold border ${tierStyles}`}
            >
              Tier: {activeTier.charAt(0) + activeTier.slice(1).toLowerCase()}
            </span>

            <button
              onClick={handleResetDemo}
              title="Reset Session & Demo State"
              aria-label="Reset Demo"
              className="p-2 rounded-full text-[#6E6E73] hover:text-[#1D1D1F] hover:bg-black/[0.05] transition"
            >
              <RotateCcw className="w-4 h-4" />
            </button>
          </div>
        </div>
      </header>

      {/* Decluttered 12-Column Layout (4 Left / 8 Right) */}
      <main className="max-w-[1440px] w-full mx-auto px-5 pt-[76px] pb-6 grid grid-cols-1 xl:grid-cols-12 gap-6 flex-1">
        {/* Left Column (4 Columns — Patient Experience) */}
        <section className="xl:col-span-4">
          <PatientCallerPanel
            sessionId={sessionId}
            setSessionId={setSessionId}
            language={language}
            setLanguage={setLanguage}
            detectedLanguage={detectedLanguage}
            selectedPatientId={selectedPatientId}
            setSelectedPatientId={setSelectedPatientId}
            patients={patients}
            latestCard={latestCard}
            journeyState={journeyState}
            extractedRecord={extractedRecord}
            callResetKey={callResetKey}
            humanTakenOver={humanTakenOver}
            simulateFailure={simulateFailure}
            onToggleSimulateFailure={handleToggleSimulateFailure}
            onTalkToReceptionist={handleTalkToReceptionist}
            onTriggerOutreach={handleTriggerOutreach}
            onInboundCallStart={handleInboundCallStart}
            onCallEnded={handleCallEnded}
            onDistressOverride={handleDistressOverride}
            onDemoTurnComplete={() => {
              apiGet("/api/analytics").then(setAnalytics).catch(() => {});
            }}
          />
        </section>

        {/* Right Column (8 Columns — Hospital Operations Console) */}
        <section className="xl:col-span-8 flex flex-col gap-5">
          {activeTab === "live" && (
            <LiveDeskTab
              journeyState={journeyState}
              distress={distress}
              latency={latency}
              sbarAlert={sbarAlert}
              transcripts={transcripts}
              extractedRecord={extractedRecord}
              intent={intent}
              humanTakenOver={humanTakenOver}
              takingOver={takingOver}
              onTakeOverCall={handleTakeOverCall}
              onOpenAiBoundary={() => setShowAiBoundaryModal(true)}
            />
          )}

          {activeTab === "callbacks" && (
            <CallbacksAuditTab
              patients={patients}
              tickets={tickets}
              auditLogs={auditLogs}
              aiBoundary={aiBoundary}
              onUpdateTicketStatus={handleUpdateTicketStatus}
            />
          )}

          {activeTab === "analytics" && (
            <AnalyticsEvalsTab
              analytics={analytics}
              evalReport={evalReport}
              loading={analyticsLoading}
              error={analyticsError}
              evalRunning={evalRunning}
              onRefreshAnalytics={refreshAnalyticsAndEvals}
              onRunEvals={handleRunEvalSuite}
            />
          )}
        </section>
      </main>

      {/* AI Boundary & Safety Disclosure Modal */}
      {showAiBoundaryModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 backdrop-blur-sm p-4">
          <div className="bg-white rounded-3xl max-w-2xl w-full border border-black/[0.08] shadow-[0_20px_60px_rgba(0,0,0,0.18)] p-6 space-y-5">
            <div className="flex items-start justify-between gap-4">
              <div className="flex items-center gap-2.5">
                <div className="h-9 w-9 rounded-xl bg-[#0071E3]/10 flex items-center justify-center text-[#0071E3]">
                  <ShieldCheck className="w-5 h-5" />
                </div>
                <div>
                  <h3 className="text-[17px] font-semibold text-[#1D1D1F]">
                    AI Boundary & Safety Disclosure
                  </h3>
                  <p className="text-[12px] text-[#6E6E73]">
                    Deterministic safeguards vs. probabilistic voice AI components
                  </p>
                </div>
              </div>
              <button
                onClick={() => setShowAiBoundaryModal(false)}
                className="p-1.5 rounded-full text-[#6E6E73] hover:text-[#1D1D1F] hover:bg-black/[0.05] transition"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {aiBoundary ? (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-[12px]">
                <div className="rounded-2xl bg-[#F5F5F7] p-4 space-y-2">
                  <div className="font-semibold text-[#0071E3]">AI Models Used</div>
                  <ul className="space-y-1.5 text-[#1D1D1F]">
                    {(aiBoundary.ai_models_used || []).map((item, idx) => (
                      <li key={idx}>• {item}</li>
                    ))}
                  </ul>
                </div>
                <div className="rounded-2xl bg-[#F5F5F7] p-4 space-y-2">
                  <div className="font-semibold text-[#1A7F37]">Deterministic Guardrails</div>
                  <ul className="space-y-1.5 text-[#1D1D1F]">
                    {(aiBoundary.deterministic_rules || []).map((item, idx) => (
                      <li key={idx}>• {item}</li>
                    ))}
                  </ul>
                </div>
                <div className="rounded-2xl bg-[#F5F5F7] p-4 space-y-2">
                  <div className="font-semibold text-[#B25000]">Human Oversight</div>
                  <ul className="space-y-1.5 text-[#1D1D1F]">
                    {(aiBoundary.human_oversight_required || []).map((item, idx) => (
                      <li key={idx}>• {item}</li>
                    ))}
                  </ul>
                </div>
              </div>
            ) : (
              <p className="text-[13px] text-[#6E6E73]">
                PranaLine uses Sarvam STT/TTS and Gemini/Sarvam LLMs strictly for conversational orchestration, while red-flag triage, PII masking, identity gates, and state transitions run in deterministic Python code.
              </p>
            )}

            <div className="flex justify-end">
              <button
                onClick={() => setShowAiBoundaryModal(false)}
                className="px-5 py-2 rounded-full bg-[#0071E3] hover:bg-[#0062C4] text-white text-[13px] font-medium transition"
              >
                Done
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
