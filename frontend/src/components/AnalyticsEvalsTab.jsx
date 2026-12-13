import React from "react";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
  PieChart,
  Pie,
  Cell,
  CartesianGrid,
} from "recharts";
import { Award, Play, RefreshCw } from "lucide-react";

const TIER_COLORS = {
  GREEN: "#34C759",
  AMBER: "#FF9F0A",
  RED: "#FF3B30",
};

const TIER_LABELS = {
  GREEN: "GREEN (Autonomous)",
  AMBER: "AMBER (Callback / Verify)",
  RED: "RED (Urgent Handoff)",
};

const TOOLTIP_STYLE = {
  backgroundColor: "#FFFFFF",
  border: "1px solid rgba(0, 0, 0, 0.08)",
  borderRadius: "12px",
  boxShadow: "0 4px 16px rgba(0, 0, 0, 0.08)",
  fontSize: "12px",
  color: "#1D1D1F",
};

export default function AnalyticsEvalsTab({
  analytics,
  evalReport,
  loading = false,
  error = "",
  evalRunning = false,
  onRefreshAnalytics,
  onRunEvals,
}) {
  const tierRaw = analytics?.tier_breakdown || analytics?.tier_distribution || {};
  const tierData = ["GREEN", "AMBER", "RED"].map((key) => ({
    key,
    name: TIER_LABELS[key],
    value: Number(tierRaw[key] || 0),
  }));

  const queueData = analytics?.queue_bottlenecks || [];
  const latencySummary = analytics?.latency_summary || analytics?.latency || {};
  const latencyChartData = [
    {
      stage: "STT",
      avg: Number(latencySummary.stt?.avg_ms || 0),
      p95: Number(latencySummary.stt?.p95_ms || 0),
    },
    {
      stage: "LLM TTFT",
      avg: Number(latencySummary.llm?.avg_ms || 0),
      p95: Number(latencySummary.llm?.p95_ms || 0),
    },
    {
      stage: "TTS",
      avg: Number(latencySummary.tts?.avg_ms || 0),
      p95: Number(latencySummary.tts?.p95_ms || 0),
    },
  ];

  const reportBody = evalReport?.report || evalReport || {};
  const totalScenarios = reportBody.total_scenarios ?? reportBody.total ?? 0;
  const passedScenarios = reportBody.passed ?? 0;
  const passRatePct = reportBody.overall_pass_rate_pct ?? reportBody.pass_rate_pct ?? 0;
  const precisionPct = reportBody.escalation_precision_pct ?? 0;
  const recallPct = reportBody.escalation_recall_pct ?? 0;
  const evalAvgLatency = reportBody.avg_latency_ms ?? 0;
  const evalP95Latency = reportBody.p95_latency_ms ?? 0;
  const categoryBreakdown = reportBody.category_breakdown || {};
  const failureCases = reportBody.detailed_failures || reportBody.failure_cases || [];
  const evalReady = evalReport && evalReport.available !== false && totalScenarios > 0;

  return (
    <div className="flex flex-col gap-5">
      {/* Header + Refresh */}
      <div className="flex items-center justify-between gap-3">
        <div>
          <h2 className="text-[15px] font-semibold text-[#1D1D1F]">
            Hospital Operations Analytics
          </h2>
          <p className="text-[12px] text-[#6E6E73]">
            Live SQLite operational telemetry &amp; automated scenario evaluation
          </p>
        </div>
        <button
          onClick={onRefreshAnalytics}
          disabled={loading}
          className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full bg-white hover:bg-black/[0.03] disabled:opacity-60 border border-black/[0.06] text-[12px] font-medium text-[#1D1D1F] shadow-sm transition"
        >
          <RefreshCw className={`w-3.5 h-3.5 text-[#0071E3] ${loading ? "animate-spin" : ""}`} />
          {loading ? "Loading..." : "Refresh"}
        </button>
      </div>

      {error && (
        <div className="rounded-2xl bg-[#FF3B30]/10 border border-[#FF3B30]/20 px-4 py-3 text-[12px] text-[#D70015]">
          {error}
        </div>
      )}

      {/* Top KPI Row */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-4">
          <div className="text-[11px] font-medium text-[#6E6E73]">Autonomous Ratio</div>
          <div className="text-2xl font-semibold text-[#1A7F37] tabular-nums mt-1">
            {analytics?.autonomous_ratio_pct ?? 0}%
          </div>
        </div>
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-4">
          <div className="text-[11px] font-medium text-[#6E6E73]">E2E Avg Latency</div>
          <div className="text-2xl font-semibold text-[#0071E3] tabular-nums mt-1">
            {latencySummary.e2e?.avg_ms ?? 0} ms
          </div>
        </div>
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-4">
          <div className="text-[11px] font-medium text-[#6E6E73]">Follow-Up Reminders</div>
          <div className="text-2xl font-semibold text-[#1D1D1F] tabular-nums mt-1">
            {analytics?.no_show_recovery_triggers ?? 0}
          </div>
        </div>
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-4">
          <div className="text-[11px] font-medium text-[#6E6E73]">Total Logged Events</div>
          <div className="text-2xl font-semibold text-[#1D1D1F] tabular-nums mt-1">
            {analytics?.total_events ?? 0}
          </div>
        </div>
      </div>

      {/* Charts Grid */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
          <h3 className="text-[13px] font-semibold text-[#1D1D1F] mb-3">
            Safety Escalation Distribution
          </h3>
          <div className="w-full" style={{ height: 220 }}>
            <ResponsiveContainer width="100%" height={220}>
              <PieChart>
                <Pie
                  data={tierData}
                  dataKey="value"
                  nameKey="name"
                  cx="50%"
                  cy="50%"
                  innerRadius={50}
                  outerRadius={78}
                  paddingAngle={3}
                  isAnimationActive={false}
                >
                  {tierData.map((entry) => (
                    <Cell
                      key={entry.key}
                      fill={TIER_COLORS[entry.key]}
                    />
                  ))}
                </Pie>
                <Tooltip contentStyle={TOOLTIP_STYLE} />
              </PieChart>
            </ResponsiveContainer>
          </div>
          <div className="flex flex-wrap justify-center gap-4 text-[11px] text-[#6E6E73] mt-1">
            {tierData.map((t) => (
              <span key={t.key} className="inline-flex items-center gap-1.5 tabular-nums">
                <span
                  className="h-2.5 w-2.5 rounded-full"
                  style={{ backgroundColor: TIER_COLORS[t.key] }}
                />
                {t.name}: <strong className="text-[#1D1D1F]">{t.value}</strong>
              </span>
            ))}
          </div>
        </div>

        <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
          <h3 className="text-[13px] font-semibold text-[#1D1D1F] mb-3">
            OPD Queue Wait Bottlenecks (Minutes)
          </h3>
          <div className="w-full" style={{ height: 220 }}>
            <ResponsiveContainer width="100%" height={220}>
              <BarChart data={queueData} margin={{ top: 8, right: 8, left: -12, bottom: 4 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#E5E5EA" vertical={false} />
                <XAxis
                  dataKey="department"
                  tick={{ fill: "#6E6E73", fontSize: 10 }}
                  axisLine={false}
                  tickLine={false}
                  interval={0}
                />
                <YAxis tick={{ fill: "#6E6E73", fontSize: 10 }} axisLine={false} tickLine={false} />
                <Tooltip contentStyle={TOOLTIP_STYLE} />
                <Bar
                  dataKey="avg_wait_mins"
                  name="Avg Wait (min)"
                  fill="#0071E3"
                  radius={[6, 6, 0, 0]}
                  isAnimationActive={false}
                />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>

      {/* Latency Breakdown Chart */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-[13px] font-semibold text-[#1D1D1F]">
            Pipeline Latency Breakdown (Avg vs P95 ms)
          </h3>
          <div className="flex items-center gap-3 text-[11px] text-[#6E6E73]">
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-full bg-[#0071E3]" /> Avg ms
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-full bg-[#8E8E93]" /> P95 ms
            </span>
          </div>
        </div>
        <div className="w-full" style={{ height: 220 }}>
          <ResponsiveContainer width="100%" height={220}>
            <BarChart data={latencyChartData} margin={{ top: 8, right: 12, left: -10, bottom: 4 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#E5E5EA" vertical={false} />
              <XAxis dataKey="stage" tick={{ fill: "#6E6E73", fontSize: 11 }} axisLine={false} tickLine={false} />
              <YAxis tick={{ fill: "#6E6E73", fontSize: 10 }} axisLine={false} tickLine={false} />
              <Tooltip contentStyle={TOOLTIP_STYLE} />
              <Bar
                dataKey="avg"
                name="Avg ms"
                fill="#0071E3"
                radius={[6, 6, 0, 0]}
                isAnimationActive={false}
              />
              <Bar
                dataKey="p95"
                name="P95 ms"
                fill="#8E8E93"
                radius={[6, 6, 0, 0]}
                isAnimationActive={false}
              />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>

      {/* 50-Scenario Evaluation Report Card */}
      <div className="bg-white rounded-2xl border border-black/[0.06] shadow-[0_2px_12px_rgba(0,0,0,0.04)] p-5">
        <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
          <div className="flex items-center gap-2">
            <Award className="w-4 h-4 text-[#0071E3]" />
            <h3 className="text-[14px] font-semibold text-[#1D1D1F]">
              Automated 50-Scenario Evaluation Report
            </h3>
          </div>
          <div className="flex items-center gap-2.5">
            {evalReady && (
              <span className="px-3 py-1 rounded-full bg-[#34C759]/12 text-[#1A7F37] text-[12px] font-semibold tabular-nums">
                {passedScenarios}/{totalScenarios} Passed ({passRatePct}%)
              </span>
            )}
            <button
              type="button"
              onClick={onRunEvals}
              disabled={evalRunning}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full bg-[#0071E3] hover:bg-[#0062C4] disabled:opacity-60 text-white text-[12px] font-medium shadow-sm transition"
            >
              <Play className="w-3 h-3" />
              {evalRunning ? "Running 50 Scenarios..." : "Run 50-Scenario Suite"}
            </button>
          </div>
        </div>

        {!evalReady ? (
          <p className="text-[12px] text-[#6E6E73]">
            Click <strong className="text-[#1D1D1F]">Run 50-Scenario Suite</strong> above or run{" "}
            <code className="font-mono bg-[#F5F5F7] px-1.5 py-0.5 rounded">python evals/run_evals.py</code>{" "}
            to populate the 50-scenario evaluation report.
          </p>
        ) : (
          <div className="space-y-4">
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-[12px]">
              <div className="rounded-xl bg-[#F5F5F7] p-3">
                <div className="text-[#6E6E73]">Escalation Precision</div>
                <div className="text-lg font-semibold text-[#1D1D1F] tabular-nums">
                  {precisionPct}%
                </div>
              </div>
              <div className="rounded-xl bg-[#F5F5F7] p-3">
                <div className="text-[#6E6E73]">Escalation Recall</div>
                <div className="text-lg font-semibold text-[#1A7F37] tabular-nums">
                  {recallPct}%
                </div>
              </div>
              <div className="rounded-xl bg-[#F5F5F7] p-3">
                <div className="text-[#6E6E73]">Avg Eval Latency</div>
                <div className="text-lg font-semibold text-[#0071E3] tabular-nums">
                  {evalAvgLatency} ms
                </div>
              </div>
              <div className="rounded-xl bg-[#F5F5F7] p-3">
                <div className="text-[#6E6E73]">P95 Eval Latency</div>
                <div className="text-lg font-semibold text-[#B25000] tabular-nums">
                  {evalP95Latency} ms
                </div>
              </div>
            </div>

            <div className="overflow-x-auto">
              <table className="w-full text-left text-[12px]">
                <thead className="text-[11px] text-[#6E6E73] border-b border-black/[0.06]">
                  <tr>
                    <th className="py-2 font-medium">Category</th>
                    <th className="py-2 font-medium">Passed</th>
                    <th className="py-2 font-medium">Total</th>
                    <th className="py-2 font-medium">Pass Rate</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-black/[0.05] tabular-nums">
                  {Object.entries(categoryBreakdown).map(([cat, st]) => (
                    <tr key={cat}>
                      <td className="py-2 font-medium text-[#1D1D1F]">{cat}</td>
                      <td className="py-2 text-[#1A7F37]">{st.passed}</td>
                      <td className="py-2 text-[#6E6E73]">{st.total}</td>
                      <td className="py-2 font-semibold text-[#1D1D1F]">
                        {st.total ? ((st.passed / st.total) * 100).toFixed(0) : 0}%
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="rounded-xl bg-[#F5F5F7] p-3 text-[12px]">
              <div className="font-medium text-[#1D1D1F] mb-1">
                Failure Cases ({failureCases.length})
              </div>
              {failureCases.length === 0 ? (
                <p className="text-[#1A7F37]">Zero failures across all {totalScenarios} scenarios.</p>
              ) : (
                <ul className="space-y-1 text-[#D70015]">
                  {failureCases.map((fc, idx) => (
                    <li key={idx}>
                      {fc.id} ({fc.category}): expected {fc.expected_tier}, got {fc.actual_tier}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
