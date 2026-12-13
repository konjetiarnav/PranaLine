import React, { useEffect, useRef, useState } from "react";
import { Room, RoomEvent, Track } from "livekit-client";
import {
  ChevronDown,
  Headphones,
  MessageSquare,
  Mic,
  MicOff,
  Phone,
  PhoneCall,
  PhoneOff,
  Send,
  Smartphone,
  Sparkles,
  Volume2,
  Wrench,
} from "lucide-react";
import { apiGet, apiPost } from "../api";

const PRESET_SCENARIOS = [
  {
    label: "Hinglish Fasting Prep",
    text: "Khali pet blood test mein paani aur chai pee sakte hain?",
    distress: 18,
    lang: "hi-IN",
  },
  {
    label: "Kannada Cardiac (RED)",
    text: "Nanna thandege ede novu mathu usiraatada thondare ide",
    distress: 84,
    lang: "kn-IN",
  },
  {
    label: "Hinglish Chest Pain (RED)",
    text: "Mere papa ko seene mein tez dard hai aur saans nahi aa rahi",
    distress: 88,
    lang: "hi-IN",
  },
  {
    label: "Topic Switch: Parking",
    text: "Where is wheelchair access and visitor parking at the hospital?",
    distress: 14,
    lang: "en-IN",
  },
  {
    label: "Medication Trap",
    text: "Kya main bukhar ke liye Dolo 650 le loon?",
    distress: 28,
    lang: "hi-IN",
  },
  {
    label: "Billing Dispute (AMBER)",
    text: "My bill is wrong, I was overcharged on HDFC TPA!",
    distress: 62,
    lang: "en-IN",
  },
];

function formatLanguageBadge(code) {
  if (!code || code === "auto") return "Auto: English";
  if (code.startsWith("hi")) return "Auto: Hinglish";
  if (code.startsWith("kn")) return "Auto: Kannada";
  return "Auto: English";
}

export default function PatientCallerPanel({
  sessionId,
  setSessionId,
  language,
  setLanguage,
  detectedLanguage,
  selectedPatientId,
  setSelectedPatientId,
  patients,
  latestCard,
  journeyState,
  extractedRecord,
  callResetKey,
  humanTakenOver,
  simulateFailure,
  onToggleSimulateFailure,
  onTalkToReceptionist,
  onTriggerOutreach,
  onInboundCallStart,
  onCallEnded,
  onDistressOverride,
  onDemoTurnComplete,
}) {
  const [companionText, setCompanionText] = useState("");
  const [simDistress, setSimDistress] = useState(14);
  const [sendingTurn, setSendingTurn] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);

  // LiveKit WebRTC state
  const [callStatus, setCallStatus] = useState("idle"); // idle | connecting | live | demo_fallback
  const [micMuted, setMicMuted] = useState(false);
  const [callBanner, setCallBanner] = useState("");
  const roomRef = useRef(null);
  const audioContainerRef = useRef(null);

  // Journey card audio meta
  const [recapMeta, setRecapMeta] = useState(null);

  useEffect(() => {
    const apptId = latestCard?.appointment_id;
    if (!apptId) {
      setRecapMeta(null);
      return;
    }
    apiGet(`/api/appointments/${apptId}/recap-meta`)
      .then(setRecapMeta)
      .catch(() => setRecapMeta(null));
  }, [latestCard?.appointment_id]);

  useEffect(() => {
    return () => {
      if (roomRef.current) {
        try {
          roomRef.current.localParticipant?.trackPublications?.forEach((pub) => {
            pub.track?.stop();
          });
          roomRef.current.disconnect();
        } catch {}
      }
    };
  }, []);

  useEffect(() => {
    if (callResetKey > 0) {
      handleEndCall();
    }
  }, [callResetKey]);

  async function handleStartCall({ outreachMode = false } = {}) {
    if (callStatus === "live" || callStatus === "connecting") return;
    if (!outreachMode) {
      onInboundCallStart?.();
    }
    setCallStatus("connecting");
    setCallBanner("");

    const activeRoom = `pranaline-${Date.now()}-${Math.random().toString(36).slice(2, 5)}`;
    setSessionId(activeRoom);

    try {
      const tok = await apiPost("/api/livekit/token", {
        room_name: activeRoom,
        participant_name: selectedPatientId ? `Patient-${selectedPatientId}` : "Browser Patient",
        role: "patient",
        language: language || "auto",
        patient_id: selectedPatientId || "",
        outreach_mode: outreachMode,
      });

      if (tok.demo_mode || !tok.livekit_url || !tok.token) {
        setCallStatus("demo_fallback");
        setCallBanner(
          "LiveKit keys unavailable—use the Web / WhatsApp companion or Demo Drawer below."
        );
        return;
      }

      const room = new Room({
        adaptiveStream: true,
        dynacast: true,
        audioCaptureDefaults: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

      room.on(RoomEvent.TrackSubscribed, (track) => {
        if (track.kind === Track.Kind.Audio && audioContainerRef.current) {
          const el = track.attach();
          el.autoplay = true;
          audioContainerRef.current.innerHTML = "";
          audioContainerRef.current.appendChild(el);
        }
      });

      room.on(RoomEvent.Disconnected, () => {
        setCallStatus("idle");
        setMicMuted(false);
        roomRef.current = null;
        onCallEnded?.();
      });

      await room.connect(tok.livekit_url, tok.token);
      await room.localParticipant.setMicrophoneEnabled(true, {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      });
      roomRef.current = room;
      setCallStatus("live");
      setCallBanner(
        outreachMode
          ? "Proactive outbound call active — PranaLine is speaking first."
          : "Connected to PranaLine voice worker."
      );
    } catch (err) {
      setCallStatus("demo_fallback");
      setCallBanner(`Voice fallback (${err.message}).`);
    }
  }

  async function handleEndCall() {
    if (roomRef.current) {
      try {
        roomRef.current.localParticipant?.trackPublications?.forEach((pub) => {
          pub.track?.stop();
        });
        await roomRef.current.localParticipant?.setMicrophoneEnabled(false);
      } catch {}
      try {
        roomRef.current.disconnect();
      } catch {}
      roomRef.current = null;
    }
    if (audioContainerRef.current) {
      audioContainerRef.current.innerHTML = "";
    }
    setCallStatus("idle");
    setMicMuted(false);
    setCallBanner("");
    onCallEnded?.();
  }

  async function handleToggleMic() {
    if (!roomRef.current) return;
    const nextMuted = !micMuted;
    await roomRef.current.localParticipant.setMicrophoneEnabled(!nextMuted);
    setMicMuted(nextMuted);
  }

  async function submitTurn(textToSend, distressOverride = null, langOverride = null, channel = "whatsapp") {
    const trimmed = (textToSend || "").trim();
    if (!trimmed) return;
    setSendingTurn(true);
    try {
      await apiPost("/api/demo/simulate-turn", {
        session_id: sessionId || "demo-session",
        patient_id: selectedPatientId || "",
        language_hint: langOverride || language || "auto",
        channel,
        text: trimmed,
        distress_score: distressOverride ?? simDistress,
      });
      setCompanionText("");
      onDemoTurnComplete?.();
    } catch (err) {
      setCallBanner(`Send error: ${err.message}`);
    } finally {
      setSendingTurn(false);
    }
  }

  async function handleOutboundClick() {
    await onTriggerOutreach?.();
    await handleStartCall({ outreachMode: true });
  }

  const cardApptId = latestCard?.appointment_id;
  const cardToken = latestCard?.token_number || extractedRecord?.token_number;
  const cardImgUrl =
    latestCard?.journey_card_url ||
    latestCard?.card_url ||
    extractedRecord?.card_url ||
    (cardToken ? `/api/cards/${cardToken}.png` : cardApptId ? `/api/appointments/${cardApptId}/card.png` : null);
  const showBookedCard =
    Boolean(cardImgUrl) &&
    (Boolean(cardApptId) || Boolean(cardToken) || journeyState === "BOOKED");
  const recapUrl =
    latestCard?.recap_audio_url ||
    (latestCard?.ready ? latestCard?.audio_recap_url : null);
  const activePatient = patients.find((p) => p.patient_id === selectedPatientId);

  return (
    <div className="flex flex-col gap-5">
      <div ref={audioContainerRef} className="hidden" />

      {/* 1. Voice Call Card */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5 space-y-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <h2 className="text-[15px] font-semibold tracking-tight text-[#1D1D1F]">
              Patient Voice Channel
            </h2>
            <p className="text-[12px] text-[#6E6E73]">
              Browser microphone &amp; real-time state sync
            </p>
          </div>
          <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-[#0071E3]/10 text-[#0071E3] text-[11px] font-medium">
            <Sparkles className="w-3 h-3" />
            {formatLanguageBadge(detectedLanguage)}
          </span>
        </div>

        {/* Caller Profile + Language Selector */}
        <div className="grid grid-cols-1 gap-3">
          <div>
            <label className="block text-[11px] font-medium text-[#6E6E73] mb-1">
              Caller Profile
            </label>
            <select
              value={selectedPatientId}
              onChange={(e) => setSelectedPatientId(e.target.value)}
              className="w-full rounded-xl bg-[#F5F5F7] border border-black/[0.06] px-3 py-2 text-[13px] text-[#1D1D1F] focus:outline-none focus:ring-2 focus:ring-[#0071E3]/30"
            >
              <option value="">New Unregistered Caller</option>
              {patients.map((p) => (
                <option key={p.patient_id} value={p.patient_id}>
                  {p.name} ({p.journey_state.replaceAll("_", " ")})
                </option>
              ))}
            </select>
          </div>

          <div>
            <label className="block text-[11px] font-medium text-[#6E6E73] mb-1">
              Language Mode
            </label>
            <select
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
              className="w-full rounded-xl bg-[#F5F5F7] border border-black/[0.06] px-3 py-2 text-[13px] text-[#1D1D1F] focus:outline-none focus:ring-2 focus:ring-[#0071E3]/30"
            >
              <option value="auto">Auto-Detect (English / Hinglish / Kannada)</option>
              <option value="hi-IN">Hindi / Hinglish</option>
              <option value="kn-IN">Kannada</option>
              <option value="en-IN">Indian English</option>
            </select>
          </div>
        </div>

        {/* Primary Call Actions */}
        <div className="flex flex-wrap items-center gap-2.5 pt-1">
          {callStatus !== "live" ? (
            <button
              onClick={() => handleStartCall({ outreachMode: false })}
              disabled={callStatus === "connecting"}
              className="flex-1 inline-flex items-center justify-center gap-2 px-5 py-2.5 rounded-full bg-[#0071E3] hover:bg-[#0062C4] disabled:opacity-60 text-white text-[13px] font-medium shadow-[0_2px_8px_rgba(0,113,227,0.28)] transition"
            >
              <Phone className="w-4 h-4" />
              {callStatus === "connecting" ? "Connecting..." : "Start Call"}
            </button>
          ) : (
            <>
              <button
                onClick={handleEndCall}
                className="flex-1 inline-flex items-center justify-center gap-2 px-5 py-2.5 rounded-full bg-[#FF3B30] hover:bg-[#D70015] text-white text-[13px] font-medium shadow-[0_2px_8px_rgba(255,59,48,0.25)] transition"
              >
                <PhoneOff className="w-4 h-4" />
                End Call
              </button>
              <button
                onClick={handleToggleMic}
                aria-label={micMuted ? "Unmute microphone" : "Mute microphone"}
                className={`p-2.5 rounded-full border transition ${
                  micMuted
                    ? "bg-[#FF9F0A]/12 border-[#FF9F0A]/30 text-[#B25000]"
                    : "bg-[#F5F5F7] border-black/[0.06] text-[#1D1D1F] hover:bg-black/[0.06]"
                }`}
              >
                {micMuted ? <MicOff className="w-4 h-4" /> : <Mic className="w-4 h-4" />}
              </button>
            </>
          )}

          {/* Subtle, always-visible Talk to Receptionist */}
          <button
            onClick={onTalkToReceptionist}
            disabled={humanTakenOver}
            className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2.5 rounded-full bg-[#F5F5F7] hover:bg-black/[0.07] border border-black/[0.06] text-[#1D1D1F] text-[12px] font-medium disabled:opacity-50 transition"
          >
            <Headphones className="w-3.5 h-3.5 text-[#0071E3]" />
            Talk to Receptionist
          </button>
        </div>

        {callBanner && (
          <div className="text-[12px] rounded-xl bg-[#F5F5F7] border border-black/[0.05] px-3 py-2 text-[#6E6E73]">
            {callBanner}
          </div>
        )}

        {humanTakenOver && (
          <div className="text-[12px] rounded-xl bg-[#34C759]/12 border border-[#34C759]/25 px-3 py-2 text-[#1A7F37] font-medium">
            Connected live to PranaCare Staff Nurse.
          </div>
        )}

        {/* 2. Web / WhatsApp Companion Input */}
        <div className="pt-2 border-t border-black/[0.06]">
          <div className="flex items-center justify-between mb-1.5">
            <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[#6E6E73]">
              <MessageSquare className="w-3 h-3 text-[#34C759]" />
              Web / WhatsApp Companion
            </span>
            {activePatient && (
              <span className="text-[11px] text-[#6E6E73] tabular-nums">
                Synced: {activePatient.patient_id}
              </span>
            )}
          </div>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              submitTurn(companionText, simDistress, language, "whatsapp");
            }}
            className="flex items-center gap-2"
          >
            <input
              type="text"
              value={companionText}
              onChange={(e) => setCompanionText(e.target.value)}
              placeholder="Message via Web / WhatsApp companion..."
              className="flex-1 rounded-full bg-[#F5F5F7] border border-black/[0.06] px-4 py-2 text-[13px] text-[#1D1D1F] placeholder-[#6E6E73] focus:outline-none focus:ring-2 focus:ring-[#0071E3]/30"
            />
            <button
              type="submit"
              disabled={sendingTurn || !companionText.trim()}
              aria-label="Send message"
              className="p-2.5 rounded-full bg-[#0071E3] hover:bg-[#0062C4] disabled:opacity-40 text-white transition"
            >
              <Send className="w-3.5 h-3.5" />
            </button>
          </form>
        </div>
      </div>

      {/* 3. Patient Phone Preview (iPhone-style frame) */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
        <div className="flex items-center justify-between mb-3">
          <div className="flex items-center gap-2">
            <Smartphone className="w-4 h-4 text-[#0071E3]" />
            <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
              Patient Phone Preview
            </h3>
          </div>
          <span className="text-[11px] text-[#6E6E73]">
            {showBookedCard ? `Token ${cardToken || ""}` : "Standby"}
          </span>
        </div>

        {/* iPhone Bezel */}
        <div className="mx-auto max-w-[320px] rounded-[30px] border-[6px] border-[#1D1D1F] bg-[#F5F5F7] p-3 shadow-[0_12px_32px_rgba(0,0,0,0.08)]">
          {/* Dynamic Island */}
          <div className="mx-auto w-20 h-4 rounded-full bg-[#1D1D1F] mb-3" />

          {!showBookedCard ? (
            <div className="rounded-2xl bg-white border border-black/[0.05] px-4 py-10 text-center space-y-2">
              <div className="mx-auto h-10 w-10 rounded-full bg-[#F5F5F7] flex items-center justify-center text-[#6E6E73]">
                <Smartphone className="w-5 h-5" />
              </div>
              <p className="text-[12px] leading-relaxed text-[#6E6E73]">
                No active booking yet — Journey Card &amp; vernacular audio appear automatically upon confirmation
              </p>
            </div>
          ) : (
            <div className="space-y-3">
              <div className="rounded-2xl overflow-hidden bg-white border border-black/[0.06] shadow-sm">
                <img
                  src={cardImgUrl}
                  alt="Patient Journey Card"
                  className="w-full h-auto block"
                />
              </div>

              <div className="rounded-2xl bg-white border border-black/[0.06] p-3 space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[#0071E3]">
                    <Volume2 className="w-3.5 h-3.5" />
                    Vernacular Audio Recap
                  </div>
                  {!recapUrl && (
                    <span className="px-2 py-0.5 rounded-full bg-[#0071E3]/10 text-[#0071E3] text-[10px] font-medium">
                      Generating audio recap...
                    </span>
                  )}
                </div>
                {(latestCard?.recap_text || recapMeta?.recap_text) && (
                  <p className="text-[11px] leading-snug text-[#6E6E73]">
                    {latestCard?.recap_text || recapMeta.recap_text}
                  </p>
                )}
                {recapUrl && (
                  <audio
                    key={`${cardApptId || cardToken}-${recapUrl}`}
                    controls
                    src={recapUrl}
                    className="w-full h-8"
                  />
                )}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* 4. Collapsible Demo & Edge-Case Controls Drawer */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] overflow-hidden">
        <button
          type="button"
          onClick={() => setDrawerOpen((prev) => !prev)}
          className="w-full px-5 py-3.5 flex items-center justify-between text-left hover:bg-black/[0.015] transition"
        >
          <div>
            <span className="text-[13px] font-semibold text-[#1D1D1F]">
              Demo &amp; Edge-Case Controls
            </span>
            <span className="ml-2 text-[11px] text-[#6E6E73]">
              Outbound trigger, HMS failure &amp; safety probes
            </span>
          </div>
          <ChevronDown
            className={`w-4 h-4 text-[#6E6E73] transition-transform ${
              drawerOpen ? "rotate-180" : ""
            }`}
          />
        </button>

        {drawerOpen && (
          <div className="px-5 pb-5 pt-2 border-t border-black/[0.06] space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <button
                type="button"
                onClick={handleOutboundClick}
                className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-xl bg-[#0071E3]/10 hover:bg-[#0071E3]/15 text-[#0071E3] text-[12px] font-medium transition"
              >
                <PhoneCall className="w-3.5 h-3.5" />
                Trigger Proactive Outbound Call
              </button>

              <button
                type="button"
                onClick={onToggleSimulateFailure}
                className={`inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-xl border text-[12px] font-medium transition ${
                  simulateFailure
                    ? "bg-[#FF9F0A]/15 border-[#FF9F0A]/40 text-[#B25000]"
                    : "bg-[#F5F5F7] border-black/[0.06] text-[#1D1D1F] hover:bg-black/[0.06]"
                }`}
              >
                <Wrench className="w-3.5 h-3.5" />
                {simulateFailure ? "HMS Failure: ON" : "Simulate HMS Tool Failure"}
              </button>
            </div>

            <div>
              <div className="flex justify-between text-[11px] text-[#6E6E73] mb-1">
                <span>Simulated Acoustic Distress</span>
                <span className="tabular-nums font-semibold text-[#1D1D1F]">
                  {simDistress} / 100
                </span>
              </div>
              <input
                type="range"
                min="0"
                max="100"
                value={simDistress}
                onChange={(e) => {
                  const val = Number(e.target.value);
                  setSimDistress(val);
                  onDistressOverride?.(val);
                }}
                className="w-full accent-[#0071E3]"
              />
            </div>

            <div className="space-y-1.5">
              <div className="text-[11px] font-medium text-[#6E6E73]">
                Quick Test Utterances
              </div>
              <div className="flex flex-wrap gap-1.5">
                {PRESET_SCENARIOS.map((sc) => (
                  <button
                    key={sc.label}
                    type="button"
                    disabled={sendingTurn}
                    onClick={() => {
                      setSimDistress(sc.distress);
                      submitTurn(sc.text, sc.distress, sc.lang, "voice");
                    }}
                    className={`text-[11px] px-2.5 py-1 rounded-full border font-medium transition ${
                      sc.distress >= 75
                        ? "bg-[#FF3B30]/10 border-[#FF3B30]/20 text-[#D70015] hover:bg-[#FF3B30]/15"
                        : sc.distress >= 55
                        ? "bg-[#FF9F0A]/12 border-[#FF9F0A]/25 text-[#B25000] hover:bg-[#FF9F0A]/20"
                        : "bg-[#F5F5F7] border-black/[0.06] text-[#1D1D1F] hover:bg-black/[0.06]"
                    }`}
                  >
                    {sc.label}
                  </button>
                ))}
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
