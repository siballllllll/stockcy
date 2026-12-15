"use client";
import { useState, useEffect, useMemo } from "react";
import { useRouter } from "next/navigation";
import ReactMarkdown from "react-markdown";
import { BarChart2, Zap } from "lucide-react";
import { PicksBoard } from "@/components/picks/PicksBoard";
import { useSSE } from "@/hooks/useSSE";
import { SSEPanel } from "@/components/ui/SSEPanel";
import { StockModal } from "@/components/ui/StockModal";
import type { StockInfo } from "@/components/ui/StockModal";
import { MarkdownLite } from "@/components/ui/MarkdownLite";
import { AiCostBadge } from "@/components/ui/AiCostBadge";
import { useAuth, getToken } from "@/lib/auth-context";
import { api } from "@/lib/api";
import useSWR from "swr";

// [v3.137.1] 인증 헤더를 실은 POST — 백엔드의 해당 엔드포인트들이 무인증으로 열려 있던 것을
// 막으면서, 여기 생 fetch 호출들도 토큰을 싣도록 맞춘다. api.ts의 req()는 30초 타임아웃이라
// 백테스트(최대 600초)에는 쓸 수 없어 헬퍼를 따로 둔다.
function _authedPost(path: string): Promise<Response> {
  const headers: Record<string, string> = { "ngrok-skip-browser-warning": "69420" };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  return fetch(path, { method: "POST", headers });
}

function EntryTimingStats() {
  const [source, setSource] = useState<"leading" | "personal">("leading");
  const [market, setMarket] = useState<"kr" | "us">("kr");
  const { data } = useSWR(
    `/backend/api/ai/entry-timing?source=${source}&market=${market}`,
    (url: string) => fetch(url).then(r => r.json()),
    { revalidateOnFocus: false }
  );

  if (!data || data.error || !data.buckets) {
    return (
      <div style={{ background: "rgba(251,146,60,0.05)", border: "1px solid rgba(251,146,60,0.2)", borderRadius: "10px", padding: "1rem 1.2rem" }}>
        <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#fb923c", marginBottom: "0.5rem" }}>⏰ 시간대별 진입 타이밍</div>
        <div style={{ fontSize: "0.75rem", color: "var(--color-muted)" }}>{data?.error ?? "데이터 로딩 중..."}</div>
      </div>
    );
  }

  const buckets = data.buckets ?? [];
  const best = data.best_timing;
  const maxCount = Math.max(...buckets.map((b: any) => b.count), 1);

  return (
    <div style={{ background: "rgba(251,146,60,0.05)", border: "1px solid rgba(251,146,60,0.2)", borderRadius: "10px", padding: "1rem 1.2rem", display: "flex", flexDirection: "column", gap: "0.75rem" }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#fb923c", display: "flex", alignItems: "center", gap: "0.4rem" }}>
          ⏰ 시간대별 진입 타이밍 분석 ({data.total_trades}건)
        </div>
        <div style={{ display: "flex", gap: "8px" }}>
          <div style={{ display: "flex", gap: "3px" }}>
            {(["kr", "us"] as const).map((m) => (
              <button
                key={m}
                onClick={() => setMarket(m)}
                style={{ fontSize: "0.65rem", padding: "3px 8px", borderRadius: "4px", border: "1px solid", borderColor: market === m ? "rgba(251,146,60,0.5)" : "rgba(255,255,255,0.08)", background: market === m ? "rgba(251,146,60,0.15)" : "transparent", color: market === m ? "#fb923c" : "var(--color-muted)", fontWeight: 700, cursor: "pointer" }}
              >
                {m === "kr" ? "🇰🇷 국내" : "🇺🇸 미국"}
              </button>
            ))}
          </div>
          <div style={{ display: "flex", gap: "3px" }}>
            {(["leading", "personal"] as const).map((s) => (
              <button
                key={s}
                onClick={() => setSource(s)}
                style={{ fontSize: "0.65rem", padding: "3px 8px", borderRadius: "4px", border: "1px solid", borderColor: source === s ? "rgba(251,146,60,0.5)" : "rgba(255,255,255,0.08)", background: source === s ? "rgba(251,146,60,0.15)" : "transparent", color: source === s ? "#fb923c" : "var(--color-muted)", fontWeight: 700, cursor: "pointer" }}
              >
                {s === "leading" ? "리딩방" : "개인"}
              </button>
            ))}
          </div>
        </div>
      </div>

      {best && best.label && (
        <div style={{ background: "rgba(251,146,60,0.1)", border: "1px solid rgba(251,146,60,0.3)", borderRadius: "6px", padding: "0.5rem 0.75rem", fontSize: "0.78rem", color: "#fbbf24" }}>
          🏆 <b>최고 승률 시간대:</b> {best.label} — 승률 {best.win_rate}% / 평균 {best.avg_pct >= 0 ? "+" : ""}{best.avg_pct}% ({best.count}건)
        </div>
      )}

      <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
        {buckets.map((b: any) => {
          const widthPct = (b.count / maxCount) * 100;
          const c = b.avg_pct > 0 ? "#34d399" : b.avg_pct < 0 ? "#f87171" : "var(--color-muted)";
          return (
            <div key={b.label} style={{ display: "flex", alignItems: "center", gap: "8px", fontSize: "0.72rem" }}>
              <div style={{ minWidth: "150px", color: "var(--color-muted)" }}>{b.label}</div>
              <div style={{ flex: 1, height: "18px", background: "rgba(255,255,255,0.03)", borderRadius: "4px", position: "relative", overflow: "hidden" }}>
                <div style={{ width: `${widthPct}%`, height: "100%", background: "rgba(251,146,60,0.25)" }} />
                <span style={{ position: "absolute", left: "6px", top: "1px", fontSize: "0.65rem", color: "var(--color-text)", lineHeight: "16px" }}>{b.count}건</span>
              </div>
              <div style={{ minWidth: "60px", textAlign: "right", color: c, fontWeight: 700 }}>
                {b.win_rate > 0 ? `${b.win_rate}%` : "-"}
              </div>
              <div style={{ minWidth: "60px", textAlign: "right", color: c, fontWeight: 700 }}>
                {b.avg_pct !== 0 ? `${b.avg_pct >= 0 ? "+" : ""}${b.avg_pct}%` : "-"}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function PerformanceVerification() {
  const { user } = useAuth();
  const isAdmin = user?.role === "admin";
  const [tab, setTab] = useState<"backtest" | "feedback" | "timing">("backtest");
  const allTabs: { id: typeof tab; label: string; color: string }[] = [
    { id: "backtest", label: "📊 자동 백테스트", color: "#a5b4fc" },
    { id: "feedback", label: "🎯 리딩방 검증",  color: "#34d399" },
    { id: "timing",   label: "⏰ 시간대 분석",  color: "#fb923c" },
  ];
  // 리딩방 집계 분석(검증·시간대)은 관리자 전용 — 일반 유저는 백테스트만
  const tabs = isAdmin ? allTabs : allTabs.filter((t) => t.id === "backtest");
  return (
    <div style={{ background: "rgba(255,255,255,0.02)", border: "1px solid var(--color-border)", borderRadius: "10px", padding: "1rem 1.2rem", display: "flex", flexDirection: "column", gap: "0.75rem" }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px", flexWrap: "wrap" }}>
        <div style={{ fontSize: "0.85rem", fontWeight: 800, color: "var(--color-text)" }}>🧪 추천 성과 검증</div>
        <div style={{ display: "flex", gap: "4px" }}>
          {tabs.map((t) => (
            <button
              key={t.id}
              onClick={() => setTab(t.id)}
              style={{
                fontSize: "0.72rem", padding: "4px 10px", borderRadius: "5px",
                border: "1px solid",
                borderColor: tab === t.id ? `${t.color}80` : "rgba(255,255,255,0.08)",
                background: tab === t.id ? `${t.color}1f` : "transparent",
                color: tab === t.id ? t.color : "var(--color-muted)",
                fontWeight: 700, cursor: "pointer", whiteSpace: "nowrap",
              }}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>
      <div>
        {tab === "backtest" && <BacktestStats />}
        {tab === "feedback" && <ScreenerFeedbackStats />}
        {tab === "timing"   && <EntryTimingStats />}
      </div>
    </div>
  );
}

function DailyAlertCard() {
  const [sending, setSending] = useState(false);
  const [msg, setMsg] = useState("");
  const [preview, setPreview] = useState<string>("");

  const loadPreview = async () => {
    try {
      const res = await fetch("/backend/api/ai/alert/preview-daily");
      const json = await res.json();
      setPreview(json.preview ?? "");
    } catch {}
  };

  useEffect(() => { loadPreview(); }, []);

  const sendNow = async () => {
    setSending(true);
    setMsg("발송 중...");
    try {
      const res = await _authedPost("/backend/api/ai/alert/send-daily");
      const json = await res.json();
      if (json.sent) {
        setMsg(`✅ 텔레그램 발송 완료`);
      } else {
        setMsg(`⚠️ ${json.reason || json.error || "발송 실패"}`);
      }
    } catch (e: any) {
      setMsg(`❌ ${e?.message ?? String(e)}`);
    } finally {
      setSending(false);
    }
  };

  return (
    <div style={{ background: "rgba(168,85,247,0.05)", border: "1px solid rgba(168,85,247,0.2)", borderRadius: "10px", padding: "1rem 1.2rem", display: "flex", flexDirection: "column", gap: "0.6rem" }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#c084fc", display: "flex", alignItems: "center", gap: "0.4rem" }}>
          📨 일일 텔레그램 알림 (평일 08:30 자동)
        </div>
        <button
          onClick={sendNow}
          disabled={sending}
          style={{ fontSize: "0.7rem", padding: "4px 10px", background: "rgba(168,85,247,0.15)", border: "1px solid rgba(168,85,247,0.35)", color: "#c084fc", borderRadius: "5px", fontWeight: 700, cursor: sending ? "wait" : "pointer" }}
        >
          {sending ? "발송 중..." : "지금 발송"}
        </button>
      </div>
      {msg && <div style={{ fontSize: "0.7rem", color: "var(--color-muted)" }}>{msg}</div>}
      {preview && (
        <details style={{ fontSize: "0.72rem" }}>
          <summary style={{ cursor: "pointer", color: "var(--color-muted)", fontWeight: 700 }}>메시지 미리보기</summary>
          <pre style={{ marginTop: "6px", padding: "8px", background: "rgba(255,255,255,0.03)", borderRadius: "5px", whiteSpace: "pre-wrap", color: "var(--color-text)", fontSize: "0.7rem", fontFamily: "inherit" }}>{preview}</pre>
        </details>
      )}
    </div>
  );
}

function BacktestStats() {
  const [running, setRunning] = useState(false);
  const [msg, setMsg] = useState("");
  const { data, mutate } = useSWR(
    "/backend/api/ai/screener-backtest/stats",
    (url: string) => fetch(url).then(r => r.json()),
    { revalidateOnFocus: false }
  );

  const runBacktest = async () => {
    setRunning(true);
    setMsg("백테스트 실행 중...");
    try {
      const res = await _authedPost("/backend/api/ai/screener-backtest/run");
      const json = await res.json();
      if (json.error) {
        setMsg(`⚠️ ${json.error}`);
      } else {
        setMsg(`✅ 신규 ${json.processed_now ?? 0}건 계산 / 너무 최근 ${json.skipped_too_recent ?? 0}건 스킵`);
        mutate();
      }
    } catch (e: any) {
      setMsg(`❌ 오류: ${e?.message ?? String(e)}`);
    } finally {
      setRunning(false);
    }
  };

  const n = data?.total_picks_backtested ?? 0;
  const ov = data?.overall ?? {};
  const buckets = data?.score_buckets ?? [];
  const recent = data?.recent ?? [];

  return (
    <div style={{ background: "rgba(99,102,241,0.05)", border: "1px solid rgba(99,102,241,0.2)", borderRadius: "10px", padding: "1rem 1.2rem", display: "flex", flexDirection: "column", gap: "0.75rem" }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#a5b4fc", display: "flex", alignItems: "center", gap: "0.4rem" }}>
          🧪 백테스트 — 추천 종목 실전 성과
        </div>
        <button
          onClick={runBacktest}
          disabled={running}
          style={{ fontSize: "0.7rem", padding: "4px 10px", background: running ? "var(--color-elevated)" : "rgba(99,102,241,0.15)", border: "1px solid rgba(99,102,241,0.35)", color: "#a5b4fc", borderRadius: "5px", fontWeight: 700, cursor: running ? "wait" : "pointer" }}
        >
          {running ? "실행 중..." : "백테스트 실행"}
        </button>
      </div>
      {msg && <div style={{ fontSize: "0.72rem", color: "var(--color-muted)" }}>{msg}</div>}

      {n === 0 ? (
        <div style={{ fontSize: "0.78rem", color: "var(--color-muted)", textAlign: "center", padding: "0.5rem 0" }}>
          백테스트 결과 없음. 패턴 스크리너 추천 후 1일 이상 경과 시 "백테스트 실행" 버튼 클릭.
        </div>
      ) : (
        <>
          {/* 누적 성과 — 1일/3일/7일 */}
          <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: "0.5rem" }}>
            {[
              { label: "+1일", ret: ov.avg_d1_return, wr: ov.win_rate_d1 },
              { label: "+3일", ret: ov.avg_d3_return, wr: ov.win_rate_d3 },
              { label: "+7일", ret: ov.avg_d7_return, wr: ov.win_rate_d7 },
              // [v3.214.0] 수익률·승률 모두 코스피 대비·비용 차감 (ov.basis)
            ].map((s: any) => {
              const c = s.ret > 0 ? "#34d399" : s.ret < 0 ? "#f87171" : "var(--color-muted)";
              return (
                <div key={s.label} style={{ background: "rgba(255,255,255,0.03)", border: "1px solid rgba(255,255,255,0.07)", borderRadius: "8px", padding: "0.55rem", textAlign: "center" }}>
                  <div style={{ fontSize: "0.68rem", color: "var(--color-muted)", marginBottom: "3px" }}>{s.label}</div>
                  <div style={{ fontSize: "1rem", fontWeight: 800, color: c }}>{s.ret >= 0 ? "+" : ""}{s.ret}%</div>
                  <div style={{ fontSize: "0.66rem", color: "var(--color-muted)" }}>승률 {s.wr}%</div>
                </div>
              );
            })}
          </div>

          {/* 매칭 점수 구간별 */}
          <div>
            <div style={{ fontSize: "0.7rem", color: "var(--color-muted)", marginBottom: "0.4rem", fontWeight: 700 }}>매칭 점수 구간별 (+3일 기준)</div>
            <div style={{ display: "flex", gap: "0.4rem" }}>
              {buckets.map((b: any) => {
                const c = b.avg_return > 0 ? "#34d399" : b.avg_return < 0 ? "#f87171" : "var(--color-muted)";
                return (
                  <div key={b.label} style={{ flex: 1, background: "rgba(255,255,255,0.02)", border: "1px solid rgba(255,255,255,0.06)", borderRadius: "6px", padding: "0.5rem", textAlign: "center" }}>
                    <div style={{ fontSize: "0.66rem", color: "var(--color-muted)" }}>{b.label}</div>
                    <div style={{ fontSize: "0.85rem", fontWeight: 700, color: c }}>{b.avg_return >= 0 ? "+" : ""}{b.avg_return}%</div>
                    <div style={{ fontSize: "0.62rem", color: "var(--color-muted)" }}>{b.count}건 · 승률 {b.win_rate}%</div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* 최근 결과 */}
          {recent.length > 0 && (
            <div>
              <div style={{ fontSize: "0.7rem", color: "var(--color-muted)", marginBottom: "0.4rem", fontWeight: 700 }}>최근 백테스트 결과 (총 {n}건)</div>
              <div style={{ display: "flex", flexDirection: "column", gap: "3px", maxHeight: "200px", overflowY: "auto" }}>
                {recent.map((r: any, i: number) => {
                  const ret = r.d3_return;
                  const c = ret > 0 ? "#34d399" : ret < 0 ? "#f87171" : "var(--color-muted)";
                  return (
                    <div key={i} style={{ display: "flex", alignItems: "center", justifyContent: "space-between", fontSize: "0.72rem", background: "rgba(255,255,255,0.02)", padding: "4px 8px", borderRadius: "4px" }}>
                      <span style={{ color: "var(--color-muted)", fontSize: "0.65rem" }}>{r.picked_date}</span>
                      <span style={{ color: "var(--color-text)", fontWeight: 600, flex: 1, marginLeft: "8px" }}>{r.name}</span>
                      <span style={{ color: "var(--color-muted)", fontSize: "0.65rem", marginRight: "8px" }}>매칭 {r.match_score}점</span>
                      <span style={{ color: c, fontWeight: 700 }}>{ret >= 0 ? "+" : ""}{ret}%</span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}

function ScreenerFeedbackStats() {
  const { data } = useSWR(
    "/backend/api/ai/screener-feedback-stats",
    (url: string) => fetch(url).then(r => r.json()),
    { revalidateOnFocus: false, refreshInterval: 0 }
  );
  const s = data?.stats;
  if (!s) return null;

  const noData = s.total_picks === 0 && s.matched?.cnt === 0 && s.unmatched?.cnt === 0;
  const hasTradeData = (s.matched?.cnt ?? 0) + (s.unmatched?.cnt ?? 0) > 0;

  return (
    <div style={{ background: "rgba(16,185,129,0.05)", border: "1px solid rgba(16,185,129,0.2)", borderRadius: "10px", padding: "1rem 1.2rem", display: "flex", flexDirection: "column", gap: "0.75rem" }}>
      <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#34d399", display: "flex", alignItems: "center", gap: "0.4rem" }}>
        📊 피드백 학습 현황
      </div>

      {/* 추천 이력 */}
      <div style={{ display: "flex", gap: "0.6rem" }}>
        {[
          { label: "추천 기록일", value: noData ? "-" : `${s.pick_days}일` },
          { label: "누적 추천 종목", value: noData ? "-" : `${s.total_picks}건` },
        ].map(item => (
          <div key={item.label} style={{ flex: 1, background: "rgba(255,255,255,0.03)", border: "1px solid rgba(255,255,255,0.07)", borderRadius: "8px", padding: "0.6rem", textAlign: "center" }}>
            <div style={{ fontSize: "0.68rem", color: "var(--color-muted)", marginBottom: "3px" }}>{item.label}</div>
            <div style={{ fontSize: "1rem", fontWeight: 800, color: "var(--color-text)" }}>{item.value}</div>
          </div>
        ))}
      </div>

      {/* 매칭/비매칭 성과 비교 */}
      {hasTradeData ? (
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.6rem" }}>
          {[
            { label: "스크리너 매칭 거래", data: s.matched, color: "#34d399", border: "rgba(16,185,129,0.3)", bg: "rgba(16,185,129,0.07)" },
            { label: "비매칭 거래", data: s.unmatched, color: "var(--color-muted)", border: "rgba(255,255,255,0.1)", bg: "rgba(255,255,255,0.02)" },
          ].map(item => (
            <div key={item.label} style={{ background: item.bg, border: `1px solid ${item.border}`, borderRadius: "8px", padding: "0.7rem" }}>
              <div style={{ fontSize: "0.68rem", fontWeight: 700, color: item.color, marginBottom: "0.4rem" }}>{item.label}</div>
              {item.data.cnt === 0 ? (
                <div style={{ fontSize: "0.75rem", color: "var(--color-muted)" }}>데이터 없음</div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                  <div style={{ fontSize: "0.75rem", color: "var(--color-muted)" }}>{item.data.cnt}건 ({item.data.wins}승)</div>
                  <div style={{ fontSize: "1rem", fontWeight: 800, color: item.color }}>승률 {item.data.win_rate}%</div>
                  <div style={{ fontSize: "0.75rem", color: item.data.avg_pct >= 0 ? "#34d399" : "#f87171" }}>
                    평균 {item.data.avg_pct >= 0 ? "+" : ""}{item.data.avg_pct}%
                  </div>
                </div>
              )}
            </div>
          ))}
        </div>
      ) : (
        <div style={{ fontSize: "0.78rem", color: "var(--color-muted)", textAlign: "center", padding: "0.5rem 0" }}>
          리딩방 거래가 쌓이면 매칭 성과 통계가 표시됩니다.
        </div>
      )}
    </div>
  );
}

function getPickStatus(rsi?: number, signal?: string) {
  if (rsi != null) {
    if (rsi <= 30) return { label: "🔵 과매도 (반등 확인)", color: "#2b7cff", bg: "rgba(43,124,255,0.12)", border: "rgba(43,124,255,0.4)" };
    if (rsi <= 45) return { label: "💎 매수 구간",          color: "#00c853", bg: "rgba(0,200,83,0.12)",   border: "rgba(0,200,83,0.4)"   };
    if (rsi <= 60) return { label: "🟢 모멘텀 유지",        color: "#4ade80", bg: "rgba(74,222,128,0.12)", border: "rgba(74,222,128,0.4)" };
    if (rsi <= 75) return { label: "⚠️ 과열 접근",          color: "#ff9800", bg: "rgba(255,152,0,0.12)",  border: "rgba(255,152,0,0.4)"  };
    return               { label: "🔥 과열 (추격 신중)",    color: "#ff4b4b", bg: "rgba(255,75,75,0.12)",  border: "rgba(255,75,75,0.4)"  };
  }
  if (signal === "both") return { label: "⚡ 이중 신호",   color: "#fbbf24", bg: "rgba(251,191,36,0.12)", border: "rgba(251,191,36,0.4)" };
  return                        { label: "⚪ 관망",         color: "#888",    bg: "rgba(150,150,150,0.10)", border: "rgba(150,150,150,0.3)" };
}

type Tab = "picks" | "confluence" | "rotation" | "mypattern";

const TABS: { id: Tab; label: string }[] = [
  { id: "picks",      label: "🎯 AI 타점 포착" },
  { id: "confluence", label: "🎯 교차검증" },
  { id: "rotation",   label: "📊 섹터 순환매" },
  { id: "mypattern",  label: "🧠 내 패턴 스크리너" },
];

// ── 시장 레짐(장세 신호등) 배너 ────────────────────────────────────────────────
function RegimeBanner() {
  const { data } = useSWR<any>("market-regime", async () => {
    const res = await fetch("/backend/api/ai/market-regime");
    return res.json();
  }, { refreshInterval: 600000 });
  if (!data) return null;
  const POSTURE: Record<string, { c: string; bg: string; tip: string }> = {
    "공격적": { c: "#34d399", bg: "rgba(52,211,153,0.12)", tip: "추세 우호적 — 모멘텀 전략 유리" },
    "중립":   { c: "#fbbf24", bg: "rgba(251,191,36,0.12)", tip: "방향성 약함 — 선별적 접근" },
    "방어적": { c: "#f87171", bg: "rgba(248,113,113,0.12)", tip: "하락/고변동 — 비중축소·손절 엄격" },
  };
  const cell = (label: string, r: any) => {
    if (!r) return null;
    const p = POSTURE[r.posture] || POSTURE["중립"];
    const gap = r.gap_ma60;
    return (
      <div style={{ flex: 1, minWidth: "200px", background: p.bg, border: `1px solid ${p.c}55`, borderRadius: "8px", padding: "8px 12px" }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" }}>
          <span style={{ fontSize: "0.8rem", fontWeight: 800 }}>{label}</span>
          <span style={{ display: "flex", alignItems: "baseline", gap: "5px" }}>
            <span style={{ fontSize: "0.72rem", fontWeight: 800, color: p.c }}>{r.posture}</span>
            {r.streak_days > 0 && (
              <span title={`${r.since}부터 같은 자세 (거래일 기준)`}
                    style={{ fontSize: "0.62rem", color: "var(--color-muted)" }}>
                {r.streak_days}일째
              </span>
            )}
          </span>
        </div>
        <div style={{ fontSize: "0.66rem", color: "var(--color-muted)", marginTop: "2px" }}>
          {r.trend} · 변동성 {r.vol} · 20일 {r.ret20 >= 0 ? "+" : ""}{r.ret20}%
          {gap != null && (
            <> · <span title="현재가가 60일 이동평균에서 떨어진 정도 — 라벨이 안 바뀌어도 이 값은 매일 움직인다">
              MA60 {gap >= 0 ? "+" : ""}{gap}%
            </span></>
          )}
        </div>
        <div style={{ fontSize: "0.62rem", color: p.c, marginTop: "2px" }}>
          {p.tip}
          {r.diverge && (
            <span title="추세 라벨은 60일선 기준이라, 단기 흐름이 반대로 가도 라벨은 그대로다"
                  style={{ marginLeft: "6px", color: "#a5b4fc", fontWeight: 700 }}>
              ↔ {r.diverge}
            </span>
          )}
        </div>
      </div>
    );
  };
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
      <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
        {cell("🇰🇷 국내 장세", data.kr)}
        {cell("🇺🇸 미국 장세", data.us)}
      </div>
      {data.generated_at && (
        <div style={{ fontSize: "0.6rem", color: "var(--color-subtle)", textAlign: "right" }}>
          {data.generated_at} 기준
          {data.kr?.asof && <> · 국내 종가 {data.kr.asof}</>}
          {data.us?.asof && <> · 미국 종가 {data.us.asof}</>}
          {" · 자세는 60일선 기준이라 수개월 단위로 바뀝니다"}
        </div>
      )}
    </div>
  );
}

// ── 청산 가이드 (백테스트 기반 최적 보유기간/목표/손절) ──────────────────────────
function ExitGuidance() {
  const { data } = useSWR<any>("exit-guidance", async () => {
    const res = await fetch("/backend/api/ai/exit-guidance");
    return res.json();
  }, { refreshInterval: 600000 });
  if (!data || !data.samples) return null;
  return (
    <div style={{ background: "rgba(168,85,247,0.07)", border: "1px solid rgba(168,85,247,0.25)", borderRadius: "8px", padding: "8px 12px", fontSize: "0.72rem" }}>
      <span style={{ fontWeight: 800, color: "#c084fc" }}>🏁 청산 가이드</span>
      <span style={{ color: "var(--color-muted)", marginLeft: "6px" }}>(백테스트 {data.samples}건)</span>
      <span style={{ marginLeft: "8px", color: "var(--color-text)" }}>
        최적 보유 <b style={{ color: "#c084fc" }}>{data.best}</b>
        {data.suggest_target != null && <> · 목표 <b style={{ color: "#34d399" }}>+{data.suggest_target}%</b></>}
        {data.suggest_stop != null && <> · 손절 <b style={{ color: "#f87171" }}>{data.suggest_stop}%</b></>}
      </span>
    </div>
  );
}

// ── 저장된 패턴 스크리너 픽 (v3.136.2) ─────────────────────────────────────────
// 스케줄러가 매일 뽑아 screener_picks에 저장하는 5건은 그동안 화면에 표시되는 경로가
// 없었다(아래 SSE 패널은 버튼을 눌러 그 자리에서 새로 돌리는 유료 경로). 저장분을
// 진입 즉시 무과금으로 보여준다. 실측 성적을 함께 띄우는 것은 의도적이다 — 픽만
// 보이면 근거 없이 사고 싶어지는데, 이 픽들의 과거 성적은 승률 29.6%·평균 -4.54%다.
function SavedPicksPanel({ market = "kr" }: { market?: "kr" | "us" }) {
  const router = useRouter();
  const idx = market === "us" ? "S&P500" : "코스피";
  const { data } = useSWR<{ picks: any[]; latest_date: string | null; track_record: any }>(
    `saved-screener-picks-${market}`,
    async () => {
      const res = await fetch(`/backend/api/ai/pattern-screener/latest?days=7&market=${market}`);
      return res.json();
    },
    { refreshInterval: 300000 }
  );
  const picks = data?.picks ?? [];
  if (picks.length === 0) return null;

  const latest = data?.latest_date;
  const todayPicks = picks.filter(p => p.picked_date === latest);
  const tr = data?.track_record;

  return (
    <div className="stockcy-card" style={{ display: "flex", flexDirection: "column", gap: "0.75rem" }}>
      <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", flexWrap: "wrap", gap: "0.5rem" }}>
        <div style={{ fontWeight: 800, fontSize: "0.95rem" }}>
          📌 자동 저장된 픽 <span style={{ color: "var(--color-muted)", fontWeight: 600, fontSize: "0.8rem" }}>{latest} · 매일 자동 실행</span>
        </div>
        {tr && (
          <div style={{ fontSize: "0.72rem", color: tr.win_rate_pct >= 50 ? "#34d399" : "#f87171" }}>
            실측 성적 {tr.n}건 · 7일 {idx} 대비 승률 {tr.win_rate_pct}% · 평균 {tr.avg_return_pct > 0 ? "+" : ""}{tr.avg_return_pct}%
          </div>
        )}
      </div>

      {tr && tr.win_rate_pct < 50 && (
        <div style={{ fontSize: "0.72rem", color: "#fbbf24", background: "rgba(245,158,11,0.1)", border: "1px solid rgba(245,158,11,0.25)", borderRadius: "6px", padding: "6px 9px", lineHeight: 1.5 }}>
          ⚠️ 이 스크리너의 과거 추천은 7일 {idx} 대비 승률 {tr.win_rate_pct}%·평균 {tr.avg_return_pct}%였고,
          점수(match_score)가 높을수록 결과가 좋다는 관계도 확인되지 않았습니다. 매수 근거로 단독 사용하지 마세요.
        </div>
      )}

      <div style={{ display: "flex", flexDirection: "column", gap: "5px" }}>
        {todayPicks.map((p: any) => (
          <div key={`${p.picked_date}-${p.ticker}`}
               onClick={() => router.push(`/search?q=${p.ticker}&market=${p.market === "us" ? "US" : "KR"}`)}
               style={{ display: "flex", alignItems: "center", gap: "8px", padding: "8px 10px", background: "var(--color-elevated)", borderRadius: "8px", border: "1px solid var(--color-border)", cursor: "pointer" }}>
            <span style={{ fontWeight: 700, flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              {p.name} <span style={{ color: "var(--color-muted)", fontSize: "0.75rem" }}>{p.ticker}</span>
            </span>
            {p.hsh_label && (
              <span style={{ fontSize: "0.7rem", padding: "2px 6px", borderRadius: "5px", background: "rgba(245,158,11,0.15)", color: "#fbbf24" }}>{p.hsh_label}</span>
            )}
            <span style={{ fontSize: "0.75rem", color: "var(--color-muted)" }}>RSI {p.rsi ?? "?"}</span>
            <span style={{ fontWeight: 800, fontSize: "0.8rem", color: "var(--color-muted)" }}>{p.match_score}점</span>
          </div>
        ))}
      </div>
    </div>
  );
}

// ── 섀도우 실측 패턴표 (v3.225.0) ───────────────────────────────────────────────
// 사용자가 06-29 이후 매매를 안 해 개인 패턴이 굳었다. 섀도우가 매일 쌓는 확정 거래를
// 매수 순간 차트 상태별로 시장 대비 채점한 표(매주 토 재계산). 앞·뒤 절반 모두 전체보다
// 같은 쪽인 조건만 '꾸준함'으로 보여준다 — 한 시기 장세가 만든 숫자에 속지 않게.
function ShadowPatternTable() {
  const { data } = useSWR<any>("shadow-pattern-stats", async () => {
    const res = await fetch("/backend/api/ai/shadow-pattern-stats");
    return res.json();
  }, { refreshInterval: 3600000 });
  const table: any[] = data?.table ?? [];
  if (!table.length) return null;
  const all = table.find(t => t.key === "all");
  const skip = new Set(["all", "not_hot", "hot"]);
  const good = table.filter(t => t.steady === "good" && !skip.has(t.key)).sort((a, b) => b.win_rate - a.win_rate);
  const bad = table.filter(t => t.steady === "bad" && !skip.has(t.key)).sort((a, b) => a.win_rate - b.win_rate);
  const hot = table.find(t => t.key === "hot");
  const row = (t: any, color: string) => (
    <div key={t.key} style={{ display: "flex", justifyContent: "space-between", gap: "8px", fontSize: "0.76rem", padding: "3px 0", borderTop: "1px solid var(--color-border)" }}>
      <span style={{ minWidth: 0 }}>{t.label} <span style={{ color: "var(--color-subtle)" }}>({t.n}건)</span></span>
      <span style={{ whiteSpace: "nowrap" }}>
        <b style={{ color }}>{t.win_rate}%</b>
        <span style={{ color: "var(--color-subtle)", fontSize: "0.7rem" }}> · 앞 {t.first_half} / 뒤 {t.second_half}</span>
      </span>
    </div>
  );
  return (
    <details className="stockcy-card" style={{ padding: "0.8rem 1rem" }}>
      <summary style={{ cursor: "pointer", fontWeight: 800, fontSize: "0.9rem" }}>
        🧪 섀도우 실측 패턴표{" "}
        <span style={{ fontWeight: 600, fontSize: "0.74rem", color: "var(--color-muted)" }}>
          — 어떤 자리에서 산 게 이겼나 · {data.n_trades}건 · {data.built_at} 갱신(매주 토)
        </span>
      </summary>
      <div style={{ fontSize: "0.72rem", color: "var(--color-muted)", margin: "8px 0", lineHeight: 1.55 }}>
        섀도우들이 {data.period?.[0]}~{data.period?.[1]} 실제로 사고판 거래를, 매수 순간의 차트 상태별로 나눠 채점했습니다.
        승률 = 같은 기간 시장보다 비용 넘게 더 벌었나. 전체 기준 <b>{all?.win_rate}%</b>.
        앞 절반·뒤 절반 모두 전체보다 같은 쪽인 조건만 보여줍니다.
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))", gap: "12px" }}>
        <div>
          <div style={{ fontWeight: 800, fontSize: "0.8rem", marginBottom: "4px", color: "var(--color-danger)" }}>꾸준히 이긴 자리</div>
          {good.length ? good.map(t => row(t, "var(--color-danger)")) : <div style={{ fontSize: "0.74rem", color: "var(--color-subtle)" }}>없음</div>}
          <div style={{ fontSize: "0.68rem", color: "var(--color-subtle)", marginTop: "4px" }}>
            가점은 아직 안 줍니다 — 과거 표본으로 고른 조건이라 12-29에 새 표본으로 확인 후 반영(V33).
          </div>
        </div>
        <div>
          <div style={{ fontWeight: 800, fontSize: "0.8rem", marginBottom: "4px", color: "var(--color-primary)" }}>꾸준히 진 자리</div>
          {bad.length ? bad.map(t => row(t, "var(--color-primary)")) : <div style={{ fontSize: "0.74rem", color: "var(--color-subtle)" }}>없음</div>}
          {hot && (
            <div style={{ fontSize: "0.68rem", color: "var(--color-subtle)", marginTop: "4px" }}>
              과열 5조건(5일 +5~10%·RSI 65+·20일선 +10%↑·거래량 2배+·52주 80%+)은 스크리너 후보에서 뺍니다 — 해당 {hot.n}건 {hot.win_rate}%.
            </div>
          )}
        </div>
      </div>
    </details>
  );
}

// ── 교차검증(컨플루언스) 탭 ────────────────────────────────────────────────────
type CfSort = "strength" | "date" | "change";

function ConfluencePerformance() {
  const { data } = useSWR<any>("cf-perf", () => api.ai.confluencePerformance(), { refreshInterval: 600000 });
  if (!data || !data.groups) return null;
  const groups = data.groups.filter((g: any) => g.n > 0);
  if (groups.length === 0) return null;
  // 표본이 적으면 숫자를 보여주되 결론으로 읽히지 않게 못을 박는다.
  const maxN = Math.max(...groups.map((g: any) => g.d7?.n || 0));
  const thin = maxN < 20;
  return (
    <div className="stockcy-card" style={{ padding: "12px 14px", display: "flex", flexDirection: "column", gap: "8px" }}>
      <div style={{ fontSize: "0.78rem", fontWeight: 800 }}>
        📊 실측 성과 <span style={{ fontWeight: 500, color: "var(--color-muted)" }}>— 겹친 픽이 정말 더 나은가</span>
      </div>
      <div style={{ overflowX: "auto" }}>
        <table style={{ borderCollapse: "collapse", fontSize: "0.68rem", minWidth: "440px", width: "100%" }}>
          <thead>
            <tr style={{ color: "var(--color-muted)", textAlign: "right" }}>
              <th style={{ textAlign: "left", padding: "4px 8px 4px 0" }}>구분</th>
              {["d1", "d3", "d7"].map(h => <th key={h} style={{ padding: "4px 8px" }}>{h} 승률 (n)</th>)}
              <th style={{ padding: "4px 0 4px 8px" }}>d7 중앙값</th>
            </tr>
          </thead>
          <tbody>
            {groups.map((g: any) => (
              <tr key={g.label} style={{ borderTop: "1px solid var(--color-border)" }}>
                <td style={{ padding: "5px 8px 5px 0", fontWeight: 700, whiteSpace: "nowrap" }}>{g.label}</td>
                {["d1", "d3", "d7"].map(h => (
                  <td key={h} style={{ padding: "5px 8px", textAlign: "right" }}>
                    {g[h]?.n ? <>{g[h].win_pct}% <span style={{ color: "var(--color-subtle)" }}>({g[h].n})</span></> : <span style={{ color: "var(--color-subtle)" }}>—</span>}
                  </td>
                ))}
                <td style={{ padding: "5px 0 5px 8px", textAlign: "right", fontWeight: 700,
                             color: g.d7?.n ? (g.d7.median_pct >= 0 ? "#ff4b4b" : "#3b82f6") : "var(--color-subtle)" }}>
                  {g.d7?.n ? `${g.d7.median_pct >= 0 ? "+" : ""}${g.d7.median_pct}%` : "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div style={{ fontSize: "0.64rem", color: thin ? "var(--color-warning)" : "var(--color-muted)", lineHeight: 1.5 }}>
        {thin
          ? "⚠️ 표본이 적어 아직 결론을 낼 수 없습니다. 한쪽이 좋아 보여도 우연일 수 있습니다 (d7 20건 이상에서 판단)."
          : "대조군은 '단일 엔진 픽'(다른 엔진과 겹치지 않은 종목)입니다. 12-15 판정: ×2는 대조군보다 못했습니다 — 2개 겹침은 신호가 아닙니다. ×3+는 표본이 적어 계속 측정 중입니다."}
      </div>
    </div>
  );
}

function ConfluenceTab({ onSelect }: { onSelect: (s: StockInfo) => void }) {
  const [days, setDays] = useState(7);
  // V14 판정(12-15): ×2 d7 30.5%(187건) < 단일 엔진 42.0%(400건) → 기본 보기를 ×3+로.
  const [minEngines, setMinEngines] = useState(3);
  const [mkFilter, setMkFilter] = useState<"all" | "kr" | "us">("all");
  const [sort, setSort] = useState<CfSort>("strength");

  const { data } = useSWR<{ picks: any[] }>(
    `confluence-${days}-${minEngines}`,
    () => api.ai.confluence(days, minEngines),
    { refreshInterval: 120000 }
  );
  const allPicks = data?.picks ?? [];
  const picks = useMemo(
    () => allPicks.filter((p: any) => mkFilter === "all" || (mkFilter === "kr" ? p.market === "kr" : p.market !== "kr")),
    [allPicks, mkFilter]
  );
  const ENGINE_COLOR: Record<string, string> = {
    "시나리오": "#a78bfa", "패턴스크리너": "#34d399", "에이전트": "#60a5fa",
    "AI추천": "#fbbf24", "AI타점포착": "#f472b6",
  };

  // 현재가는 토스 일괄 조회 1회로 받는다(예전엔 국내 종목마다 1요청씩 보냈다).
  const tickers = useMemo(() => [...new Set(picks.map((p: any) => p.ticker))] as string[], [picks]);
  const { data: prices } = useSWR(
    tickers.length > 0 ? `cf-prices-${tickers.join(",")}` : null,
    async () => {
      try { return (await api.portfolio.tossPricesBulk(tickers)) ?? {}; } catch { return {}; }
    },
    { revalidateOnFocus: false, refreshInterval: 60000 }
  );
  const priceOf = (p: any): number => Number(prices?.[p.ticker]) || 0;
  const chgOf = (p: any): number | null => {
    const rec = Number(p.rec_price) || 0, cur = priceOf(p);
    return rec > 0 && cur > 0 ? (cur - rec) / rec * 100 : null;
  };
  const fmtPrice = (isKr: boolean, v: number) => isKr ? `₩${Math.round(v).toLocaleString()}` : `$${v.toFixed(2)}`;

  const sorted = useMemo(() => {
    const arr = [...picks];
    if (sort === "date") arr.sort((a, b) => String(b.confluence_date || "").localeCompare(String(a.confluence_date || "")));
    else if (sort === "change") arr.sort((a, b) => (chgOf(b) ?? -999) - (chgOf(a) ?? -999));
    else arr.sort((a, b) => (b.score - a.score) || ((b.strength ?? 0) - (a.strength ?? 0)));
    return arr;
  }, [picks, sort, prices]);

  const btn = (on: boolean): React.CSSProperties => ({
    fontSize: "0.68rem", fontWeight: 700, padding: "3px 9px", borderRadius: "99px", cursor: "pointer",
    border: `1px solid ${on ? "var(--color-accent)" : "var(--color-border)"}`,
    background: on ? "rgba(99,102,241,0.15)" : "transparent",
    color: on ? "var(--color-text)" : "var(--color-muted)",
  });
  const Group = ({ label, children }: { label: string; children: React.ReactNode }) => (
    <div style={{ display: "flex", alignItems: "center", gap: "5px" }}>
      <span style={{ fontSize: "0.66rem", color: "var(--color-subtle)" }}>{label}</span>{children}
    </div>
  );

  return (
    <div className="flex flex-col gap-4">
      <RegimeBanner />
      <ExitGuidance />
      <div style={{ fontSize: "0.8rem", color: "var(--color-muted)", lineHeight: 1.6 }}>
        🎯 여러 AI 엔진(시나리오·패턴스크리너·AI타점포착·에이전트·AI추천)이 <b style={{ color: "var(--color-text)" }}>최근 {days}일 내 동시에</b> 잡은 종목입니다.
        실측(12-15) 결과 <b style={{ color: "var(--color-text)" }}>2개 겹침(×2)은 단일 엔진 픽보다 7일 승률이 낮았습니다</b>(30.5% vs 42.0%) — ×2는 참고용입니다.
        3개 이상 겹침(×3+)은 지금까지 10건 모두 올랐지만 표본이 작아 계속 측정 중입니다. 점수(×N)는 겹친 엔진 수, 그 안의 순서는 신호 강도입니다.
      </div>

      <ConfluencePerformance />

      <div style={{ display: "flex", flexWrap: "wrap", gap: "12px", alignItems: "center" }}>
        <Group label="기간">
          {[3, 5, 7, 14].map(d => <button key={d} style={btn(days === d)} onClick={() => setDays(d)}>{d}일</button>)}
        </Group>
        <Group label="겹침">
          {[2, 3, 4].map(m => <button key={m} style={btn(minEngines === m)} onClick={() => setMinEngines(m)}>×{m}+</button>)}
        </Group>
        <Group label="시장">
          {([["all", "전체"], ["kr", "국내"], ["us", "미국"]] as const).map(([v, l]) =>
            <button key={v} style={btn(mkFilter === v)} onClick={() => setMkFilter(v)}>{l}</button>)}
        </Group>
        <Group label="정렬">
          {([["strength", "신호 강도"], ["date", "성립일"], ["change", "변동률"]] as const).map(([v, l]) =>
            <button key={v} style={btn(sort === v)} onClick={() => setSort(v)}>{l}</button>)}
        </Group>
        <span style={{ marginLeft: "auto", fontSize: "0.68rem", color: "var(--color-muted)" }}>{sorted.length}종목</span>
      </div>

      {sorted.length === 0 ? (
        <div className="stockcy-card p-8 text-center text-zinc-500 text-sm">
          조건에 맞는 종목이 없습니다. 기간을 늘려 보세요. (×2는 실측상 단일 엔진보다 못해 참고용입니다)
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))", gap: "12px" }}>
          {sorted.map((p: any) => {
            const isKr = p.market === "kr";
            const cur = priceOf(p);
            const rec = Number(p.rec_price) || 0;
            const chg = chgOf(p);
            return (
              <div key={p.ticker}
                onClick={() => onSelect({ code: p.ticker, name: p.name, market: isKr ? "국내" : "미국" })}
                className="stockcy-card cursor-pointer hover:border-indigo-500/40 transition-colors"
                style={{ padding: "12px 14px", display: "flex", flexDirection: "column", gap: "8px", border: "1px solid var(--color-border)" }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                  <div style={{ minWidth: "34px", textAlign: "center" }}>
                    <div style={{ fontSize: "1.1rem", fontWeight: 900, color: "var(--color-accent)", lineHeight: 1 }}>×{p.score}</div>
                    {p.strength != null && (
                      <div title="신호 강도 — 엔진별 확신도의 합(잠정 가중치)"
                           style={{ fontSize: "0.58rem", color: "var(--color-subtle)", marginTop: "2px" }}>
                        {Number(p.strength).toFixed(2)}
                      </div>
                    )}
                  </div>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div title={p.name} style={{ fontWeight: 800, fontSize: "0.92rem", display: "-webkit-box", WebkitBoxOrient: "vertical", WebkitLineClamp: 2, overflow: "hidden", wordBreak: "keep-all", lineHeight: 1.25, cursor: "default" }}>{p.name}</div>
                    <div style={{ fontSize: "0.68rem", color: "var(--color-muted)" }}>{p.ticker} · {isKr ? "🇰🇷 국내" : "🇺🇸 미국"}
                      {p.score <= 2 && <span title="12-15 실측: ×2는 단일 엔진 픽보다 7일 승률이 낮았다" style={{ marginLeft: "6px", color: "var(--color-warning)" }}>· 참고용(×2 실측 열위)</span>}
                    </div>
                  </div>
                </div>
                <div style={{ display: "flex", flexWrap: "wrap", gap: "4px" }}>
                  {p.engines.map((e: string) => (
                    <span key={e} title={p.str_detail?.[e] != null ? `신호 강도 ${p.str_detail[e]}` : undefined} style={{
                      fontSize: "0.62rem", fontWeight: 700, padding: "2px 7px", borderRadius: "99px",
                      color: ENGINE_COLOR[e] || "#9ca3af",
                      background: `${ENGINE_COLOR[e] || "#9ca3af"}22`,
                      border: `1px solid ${ENGINE_COLOR[e] || "#9ca3af"}55`,
                    }}>{e}</span>
                  ))}
                </div>
                {(p.first_date || rec > 0 || cur > 0) && (
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "3px 10px", alignItems: "center", fontSize: "0.66rem", color: "var(--color-muted)", borderTop: "1px solid var(--color-border)", paddingTop: "6px" }}>
                    {p.first_date && <span>📅 최초 포착 <b style={{ color: "var(--color-text)" }}>{p.first_date}</b></span>}
                    {p.confluence_date && <span>🎯 교차검증 성립 <b style={{ color: "#a5b4fc" }}>{p.confluence_date}</b></span>}
                    {rec > 0 && <span>당시가<span style={{ color: "var(--color-subtle)" }}>(성립일)</span> <b style={{ color: "var(--color-text)" }}>{fmtPrice(isKr, rec)}</b></span>}
                    {cur > 0 && <span>현재가 <b style={{ color: "var(--color-text)" }}>{fmtPrice(isKr, cur)}</b></span>}
                    {chg != null && <span style={{ fontWeight: 700, color: chg >= 0 ? "#ff4b4b" : "#3b82f6" }}>{chg >= 0 ? "▲" : "▼"} {Math.abs(chg).toFixed(2)}%</span>}
                    {cur <= 0 && rec > 0 && <span style={{ color: "var(--color-subtle)" }}>현재가 조회 실패</span>}
                  </div>
                )}
                {p.detail && Object.keys(p.detail).length > 0 && (
                  <div style={{ fontSize: "0.64rem", color: "var(--color-muted)", lineHeight: 1.5, borderTop: "1px solid var(--color-border)", paddingTop: "6px" }}>
                    {Object.entries(p.detail).map(([k, v]: [string, any]) => v ? (
                      <div key={k}><b style={{ color: ENGINE_COLOR[k] || "#9ca3af" }}>{k}</b> {String(v)}</div>
                    ) : null)}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default function Dashboard() {
  const router = useRouter();
  const { user } = useAuth();
  const isAdmin = user?.role === "admin";
  const [activeTab,     setActiveTab]     = useState<Tab>("picks");
  const [selectedStock, setSelectedStock] = useState<StockInfo | null>(null);

  const rotation = useSSE<string>(
    "/api/ai/sector-rotation",
    { globalId: "sector-rotation", globalTitle: "섹터 순환 분석" }
  );
  const myPickKr = useSSE<{ profile_summary: any; top_picks: any[]; ai_narrative: string }>(
    "/api/ai/pattern-screener",
    { method: "POST", globalId: "pattern-screener", globalTitle: "내 패턴 스크리너" }
  );
  // [v3.220.0] 미국 탭 — S&P500 눌림목 후보를 같은 산식으로. 국내 결과와 따로 돌고 따로 저장된다.
  const myPickUs = useSSE<{ profile_summary: any; top_picks: any[]; ai_narrative: string }>(
    "/api/ai/pattern-screener?market=us",
    { method: "POST", globalId: "pattern-screener-us", globalTitle: "내 패턴 스크리너 (미국)" }
  );
  const [patMkt, setPatMkt] = useState<"kr" | "us">("kr");
  const myPick = patMkt === "us" ? myPickUs : myPickKr;
  const isUsPat = patMkt === "us";
  const money = (v: any) => isUsPat ? `$${Number(v).toFixed(2)}` : `₩${Number(v).toLocaleString()}`;

  return (
    <div className="flex flex-col gap-6 animate-in fade-in duration-300">

      {selectedStock && <StockModal stock={selectedStock} onClose={() => setSelectedStock(null)} />}

      {/* 탭 네비게이션 */}
      <div style={{ display: "flex", gap: "6px", flexWrap: "wrap", borderBottom: "1px solid rgba(255,255,255,0.05)", paddingBottom: "1rem" }}>
        {TABS.map(tab => (
          <button
            key={tab.id}
            onClick={() => setActiveTab(tab.id)}
            className={`px-4 py-2 text-sm font-bold rounded-lg transition-colors ${
              activeTab === tab.id
                ? "bg-white/10 text-white border border-white/20"
                : "text-gray-400 hover:text-white"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* AI 타점 포착 — display:none으로 마운트 유지 (SSE 분석 중 탭 이동 가능) */}
      <div style={{ display: activeTab === "picks" ? "block" : "none" }}>
        <PicksBoard />
      </div>

      {activeTab === "confluence" && <ConfluenceTab onSelect={setSelectedStock} />}

      {/* 섹터 순환매 */}
      {activeTab === "rotation" && (
        <SSEPanel<string>
          status={rotation.status} message={rotation.message}
          result={rotation.result} fromCache={rotation.fromCache} completedAt={rotation.completedAt}
          onStart={rotation.start} startLabel="섹터 로테이션 분석"
          idleHint="실시간 시장 데이터를 기반으로 현재 주도 섹터와 다음 자금 이동 경로, 투자 성향별 추천 종목을 분석합니다. (1~2분 소요)"
        >
          {(data) => (
            <div className="stockcy-markdown">
              <ReactMarkdown
                components={{
                  h1: ({ children }) => (
                    <h1 style={{ fontSize: "1.15rem", fontWeight: 800, color: "var(--color-text)", borderBottom: "2px solid var(--color-accent)", paddingBottom: "0.5rem", marginBottom: "1.2rem", marginTop: "1.5rem" }}>{children}</h1>
                  ),
                  h2: ({ children }) => (
                    <h2 style={{ fontSize: "1rem", fontWeight: 700, color: "var(--color-accent)", marginBottom: "0.75rem", marginTop: "1.5rem", display: "flex", alignItems: "center", gap: "0.4rem" }}>{children}</h2>
                  ),
                  h3: ({ children }) => (
                    <h3 style={{ fontSize: "0.9rem", fontWeight: 700, color: "#a78bfa", marginBottom: "0.5rem", marginTop: "1rem" }}>{children}</h3>
                  ),
                  p: ({ children }) => (
                    <p style={{ fontSize: "0.87rem", lineHeight: 1.85, color: "var(--color-muted)", marginBottom: "0.6rem" }}>{children}</p>
                  ),
                  ul: ({ children }) => (
                    <ul style={{ paddingLeft: "1.2rem", marginBottom: "0.75rem", display: "flex", flexDirection: "column", gap: "0.3rem" }}>{children}</ul>
                  ),
                  li: ({ children }) => (
                    <li style={{ fontSize: "0.87rem", lineHeight: 1.8, color: "var(--color-muted)", listStyleType: "disc" }}>{children}</li>
                  ),
                  strong: ({ children }) => (
                    <strong style={{ color: "var(--color-text)", fontWeight: 700 }}>{children}</strong>
                  ),
                  blockquote: ({ children }) => (
                    <blockquote style={{ borderLeft: "3px solid var(--color-accent)", paddingLeft: "1rem", margin: "0.75rem 0", background: "rgba(255,255,255,0.03)", borderRadius: "0 6px 6px 0", padding: "0.6rem 1rem" }}>{children}</blockquote>
                  ),
                  hr: () => (
                    <hr style={{ border: "none", borderTop: "1px solid var(--color-border)", margin: "1.5rem 0" }} />
                  ),
                  code: ({ children }) => (
                    <code style={{ background: "rgba(255,255,255,0.08)", borderRadius: "4px", padding: "1px 6px", fontSize: "0.82rem", color: "#fbbf24", fontFamily: "monospace" }}>{children}</code>
                  ),
                }}
              >
                {data}
              </ReactMarkdown>
            </div>
          )}
        </SSEPanel>
      )}

      {/* 내 패턴 스크리너 */}
      {activeTab === "mypattern" && (
        <>
        {/* 국내 / 미국 */}
        <div style={{ display: "flex", gap: "6px", alignItems: "center", flexWrap: "wrap" }}>
          {([["kr", "🇰🇷 국내"], ["us", "🇺🇸 미국"]] as const).map(([k, l]) => (
            <button key={k} onClick={() => setPatMkt(k)}
              style={{ padding: "6px 16px", borderRadius: "999px", fontSize: "0.82rem", fontWeight: 800, cursor: "pointer",
                       border: `1px solid ${patMkt === k ? "var(--color-accent)" : "var(--color-border)"}`,
                       background: patMkt === k ? "rgba(255,255,255,0.08)" : "transparent",
                       color: patMkt === k ? "var(--color-text)" : "var(--color-muted)" }}>
              {l}
            </button>
          ))}
          <span style={{ fontSize: "0.74rem", color: "var(--color-subtle)" }}>
            {isUsPat ? "S&P500 전체에서 추린 눌림목 후보 · 매일 아침 7시 자동" : "코스피·코스닥 시총 1,000억+ 전체에서 추린 눌림목 후보 · 매일 아침 7시 자동"}
          </span>
        </div>
        {isUsPat && (
          <div style={{ fontSize: "0.76rem", color: "#fbbf24", background: "rgba(245,158,11,0.1)", border: "1px solid rgba(245,158,11,0.25)", borderRadius: "8px", padding: "8px 11px", lineHeight: 1.55 }}>
            ⚠️ 채점 기준은 <b>국내 매매 기록</b>에서 배운 패턴입니다(미국 매매는 1건). 미국에서도 통하는지는 12월 29일에 따로 판정합니다 — 그때까지는 참고용으로 보세요.
          </div>
        )}
        <SavedPicksPanel key={patMkt} market={patMkt} />
        <ShadowPatternTable />
        <SSEPanel key={`sse-${patMkt}`}
          status={myPick.status} message={myPick.message}
          result={myPick.result} fromCache={myPick.fromCache} completedAt={myPick.completedAt}
          onStart={myPick.start} startLabel={isUsPat ? "내 패턴으로 미국 종목 찾기" : "내 패턴으로 종목 찾기"}
          idleHint="내 거래 기록에서 승률이 높았던 매매 조건을 학습하고, 오늘 시장에서 그 조건에 가장 근접한 단기 유망 종목을 찾습니다. (1~2분 소요)"
        >
          {(data) => (
            <div style={{ display: "flex", flexDirection: "column", gap: "1.25rem" }}>

              {/* 프로필 요약 */}
              {data.profile_summary && (() => {
                const ps = data.profile_summary;
                const winRate = Number(ps.win_rate_pct ?? 0);
                const reliabilityColor = winRate >= 60 ? "#34d399" : winRate >= 50 ? "#fbbf24" : winRate >= 40 ? "#fb923c" : "#f87171";
                return (
                  <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem" }}>
                    <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: "0.75rem" }}>
                      {[
                        { label: "기반 거래",  value: `${ps.total_trades}건`,  color: "var(--color-text)" },
                        { label: "승률",       value: `${winRate}%`,            color: reliabilityColor },
                        { label: "평균 수익",  value: `+${ps.avg_profit_pct}%`, color: "#34d399" },
                        { label: "프로필 갱신", value: String(ps.updated_time ?? "").slice(0, 10), color: "var(--color-muted)" },
                      ].map(s => (
                        <div key={s.label} style={{ background: "rgba(124,58,237,0.08)", border: "1px solid rgba(124,58,237,0.2)", borderRadius: "8px", padding: "0.75rem", textAlign: "center" }}>
                          <div style={{ fontSize: "0.7rem", color: "#a78bfa", marginBottom: "4px" }}>{s.label}</div>
                          <div style={{ fontSize: "1.1rem", fontWeight: 800, color: s.color }}>{s.value}</div>
                        </div>
                      ))}
                    </div>
                    {/* 신뢰도 경고 배너 */}
                    {ps.reliability_warning && (
                      <div style={{ background: "rgba(251,146,60,0.12)", border: "1px solid rgba(251,146,60,0.35)", borderRadius: "6px", padding: "0.5rem 0.75rem", fontSize: "0.78rem", color: "#fb923c", display: "flex", alignItems: "center", gap: "0.4rem" }}>
                        ⚠️ {ps.reliability_warning}
                      </div>
                    )}
                  </div>
                );
              })()}

              {/* 매칭 종목 카드 그리드 */}
              {data.top_picks?.length > 0 && (
                <div>
                  <div style={{ fontSize: "0.8rem", fontWeight: 700, color: "var(--color-muted)", marginBottom: "0.75rem", display: "flex", alignItems: "center", gap: "0.4rem" }}>
                    🎯 패턴 매칭 상위 종목
                  </div>
                  <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))", gap: "0.75rem" }}>
                    {data.top_picks.map((p: any, i: number) => {
                      const score      = Number(p.match_score ?? 0);
                      const rankColors = ["#7c3aed", "#4f46e5", "#0369a1"];
                      const rankColor  = rankColors[i] ?? "var(--color-surface)";
                      const scoreBg    = score >= 80 ? "rgba(34,197,94,0.12)"  : score >= 60 ? "rgba(234,179,8,0.12)"  : "rgba(255,255,255,0.05)";
                      const scoreColor = score >= 80 ? "#4ade80"               : score >= 60 ? "#fbbf24"               : "var(--color-muted)";
                      const status     = getPickStatus(p.rsi, p.signal);
                      return (
                        <div key={p.code} style={{ background: "var(--color-elevated)", border: `1px solid ${i < 3 ? rankColor + "55" : "var(--color-border)"}`, borderTop: `3px solid ${rankColor}`, borderRadius: "8px", padding: "0.9rem", display: "flex", flexDirection: "column", gap: "0.6rem" }}>

                          {/* 상단: 순위 + 종목명 + 점수 */}
                          <div style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
                            <span style={{ width: "22px", height: "22px", borderRadius: "50%", background: rankColor, color: "white", display: "flex", alignItems: "center", justifyContent: "center", fontSize: "0.72rem", fontWeight: 800, flexShrink: 0 }}>{i + 1}</span>
                            <div style={{ flex: 1, minWidth: 0 }}>
                              <div title={p.name} style={{ fontWeight: 700, fontSize: "0.95rem", display: "-webkit-box", WebkitBoxOrient: "vertical", WebkitLineClamp: 2, overflow: "hidden", wordBreak: "keep-all", lineHeight: 1.25, cursor: "default" }}>{p.name}</div>
                              <div style={{ fontSize: "0.72rem", color: "var(--color-muted)" }}>{p.code}</div>
                            </div>
                            <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: "2px", flexShrink: 0 }}>
                              <div style={{ background: scoreBg, color: scoreColor, fontWeight: 800, fontSize: "0.85rem", padding: "2px 8px", borderRadius: "6px" }}>{score}점</div>
                              {isAdmin && p.personal_score != null && p.leading_score != null && (
                                <div style={{ display: "flex", gap: "3px" }}>
                                  <span style={{ fontSize: "0.62rem", padding: "1px 5px", borderRadius: "4px", background: "rgba(99,102,241,0.12)", border: "1px solid rgba(99,102,241,0.25)", color: "#a5b4fc" }}>개인 {p.personal_score}</span>
                                  <span style={{ fontSize: "0.62rem", padding: "1px 5px", borderRadius: "4px", background: "rgba(16,185,129,0.12)", border: "1px solid rgba(16,185,129,0.25)", color: "#34d399" }}>리딩 {p.leading_score}</span>
                                </div>
                              )}
                            </div>
                          </div>

                          {/* 상태 배지 + 돌파직전/추격주의 */}
                          <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap", alignItems: "center" }}>
                            <span style={{ fontSize: "0.72rem", padding: "3px 10px", borderRadius: "99px", background: status.bg, color: status.color, border: `1px solid ${status.border}`, fontWeight: 700 }}>
                              {status.label}
                            </span>
                            {p.signal === "pullback" && (
                              <span title={isUsPat ? "S&P500 전체에서 '추세 안 조정·거래량 평소 이하' 조건으로 추린 후보" : "코스피·코스닥 시총 1,000억+ 전체에서 '추세 안 조정·거래량 조용' 조건으로 추린 후보"} style={{ fontSize: "0.72rem", padding: "3px 10px", borderRadius: "99px", background: "rgba(96,165,250,0.15)", color: "#93c5fd", border: "1px solid rgba(96,165,250,0.45)", fontWeight: 700 }}>
                                🔍 시장 전체 눌림목
                              </span>
                            )}
                            {p.momentum_stage === "prebreak" && (
                              <span title={p.prebreakout_label || "돌파 직전 시그널"} style={{ fontSize: "0.72rem", padding: "3px 10px", borderRadius: "99px", background: "rgba(34,197,94,0.18)", color: "#4ade80", border: "1px solid rgba(34,197,94,0.5)", fontWeight: 800 }}>
                                🚀 돌파직전 {p.prebreakout_score}/5
                              </span>
                            )}
                            {p.momentum_stage === "runner" && (
                              <span title="오늘 올랐지만 추세가 살아있어 추가 상승 여력이 큰 대시세 후보" style={{ fontSize: "0.72rem", padding: "3px 10px", borderRadius: "99px", background: "rgba(245,158,11,0.18)", color: "#fbbf24", border: "1px solid rgba(245,158,11,0.5)", fontWeight: 800 }}>
                                🔥 강한추세
                              </span>
                            )}
                            {p.momentum_stage === "exhausted" && (
                              <span title="파라볼릭/과매수 — 추격 위험" style={{ fontSize: "0.72rem", padding: "3px 10px", borderRadius: "99px", background: "rgba(239,68,68,0.15)", color: "#f87171", border: "1px solid rgba(239,68,68,0.4)", fontWeight: 800 }}>
                                ⚠️ 추격주의
                              </span>
                            )}
                          </div>

                          {/* 모멘텀 진단 — 왜 지금 올라와 있나 / 남은 상승 여력 근거 */}
                          {p.momentum_note && (() => {
                            const st = p.momentum_stage;
                            const c = st === "prebreak" ? "#34d399" : st === "runner" ? "#fbbf24" : st === "exhausted" ? "#f87171" : "var(--color-muted)";
                            return (
                              <div style={{ fontSize: "0.74rem", lineHeight: 1.5, color: "var(--color-subtle)", background: "rgba(0,0,0,0.18)", borderLeft: `3px solid ${c}`, borderRadius: "0 6px 6px 0", padding: "6px 9px" }}>
                                {p.momentum_note}
                              </div>
                            );
                          })()}

                          {/* 지표 뱃지 */}
                          <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                            {p.rsi != null && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(255,255,255,0.06)", border: "1px solid rgba(255,255,255,0.1)", color: "var(--color-muted)" }}>RSI {p.rsi}</span>
                            )}
                            {p.vol_ratio != null && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(99,102,241,0.15)", border: "1px solid rgba(99,102,241,0.25)", color: "#a5b4fc" }}>거래량 {p.vol_ratio}배</span>
                            )}
                            {p.ma_aligned && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(5,150,105,0.15)", border: "1px solid rgba(5,150,105,0.25)", color: "#34d399" }}>MA정배열</span>
                            )}
                            {p.signal === "both" && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(245,158,11,0.15)", border: "1px solid rgba(245,158,11,0.25)", color: "#fbbf24" }}>이중신호</span>
                            )}
                            {p.scenario_count > 0 && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(168,85,247,0.15)", border: "1px solid rgba(168,85,247,0.3)", color: "#c084fc", fontWeight: 700 }} title="시나리오에 등장한 종목 (보너스 점수 적용)">
                                📋 시나리오 {p.scenario_count}건
                              </span>
                            )}
                            {p.supply_signal && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(59,130,246,0.15)", border: "1px solid rgba(59,130,246,0.35)", color: "#60a5fa", fontWeight: 700 }} title="외국인·기관 순매수 상위 (객관적 수급 신호 — 가점)">
                                🏦 {p.supply_signal}
                              </span>
                            )}
                            {p.hot_sector && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(244,63,94,0.13)", border: "1px solid rgba(244,63,94,0.35)", color: "#fb7185", fontWeight: 700 }} title="오늘의 핫섹터 소속 (객관적 모멘텀 — 가점)">
                                🔥 {p.hot_sector}
                              </span>
                            )}
                            {p.agent_adjust != null && p.agent_adjust !== 0 && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: p.agent_adjust > 0 ? "rgba(16,185,129,0.15)" : "rgba(239,68,68,0.15)", border: `1px solid ${p.agent_adjust > 0 ? "rgba(16,185,129,0.3)" : "rgba(239,68,68,0.3)"}`, color: p.agent_adjust > 0 ? "#34d399" : "#f87171", fontWeight: 700 }} title={`AI 자기학습 보정: ${p.agent_label}`}>
                                🧠 {p.agent_adjust > 0 ? "+" : ""}{p.agent_adjust}
                              </span>
                            )}
                            {p.hsh_label && (
                              <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: "rgba(56,189,248,0.15)", border: "1px solid rgba(56,189,248,0.4)", color: "#38bdf8", fontWeight: 800 }} title="하승훈式 결정론 신호 (돌파눌림목·볼린저 상단돌파·MACD 히스토 전환 — 가점)">
                                🎯 {p.hsh_label}
                              </span>
                            )}
                            {p.ml_win_proba_d7 != null && (() => {
                              const good = p.ml_win_proba_d7 >= 55;
                              const bad = p.ml_win_proba_d7 <= 42;
                              const c = good ? "#34d399" : bad ? "#f87171" : "#a5b4fc";
                              const bg = good ? "rgba(16,185,129,0.15)" : bad ? "rgba(239,68,68,0.15)" : "rgba(99,102,241,0.13)";
                              return (
                                <span style={{ fontSize: "0.72rem", padding: "2px 7px", borderRadius: "6px", background: bg, border: `1px solid ${c}55`, color: c, fontWeight: 800 }} title={`자체 ML 예측 상승확률 — 우리 매매결과로 학습·확률보정 완료 (7일 ${p.ml_win_proba_d7}%${p.ml_win_proba_d3 != null ? ` / 3일 ${p.ml_win_proba_d3}%` : ""}). 점수에 ±12점 반영됨`}>
                                  🤖 ML {p.ml_win_proba_d7}%
                                </span>
                              );
                            })()}
                          </div>

                          {/* 현재가 + 추천 매수 구간 + 과열 경고 */}
                          {p.current_price != null && (
                            <div style={{ background: p.overheated ? "rgba(239,68,68,0.06)" : "rgba(16,185,129,0.05)", border: `1px solid ${p.overheated ? "rgba(239,68,68,0.25)" : "rgba(16,185,129,0.2)"}`, borderRadius: "6px", padding: "6px 8px", display: "flex", flexDirection: "column", gap: "3px" }}>
                              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
                                <span style={{ fontSize: "0.68rem", color: "var(--color-muted)" }}>현재가</span>
                                <span style={{ fontWeight: 800, fontSize: "0.9rem" }}>
                                  {money(p.current_price)}
                                  {p.today_change_pct != null && (
                                    <span style={{ marginLeft: "5px", fontSize: "0.72rem", fontWeight: 700, color: p.today_change_pct >= 0 ? "var(--color-danger)" : "var(--color-primary)" }}>
                                      {p.today_change_pct >= 0 ? "▲" : "▼"}{Math.abs(p.today_change_pct).toFixed(2)}%
                                    </span>
                                  )}
                                </span>
                              </div>
                              {p.buy_low != null && p.buy_high != null && (
                                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
                                  <span style={{ fontSize: "0.68rem", color: "var(--color-muted)" }}>추천 매수가</span>
                                  <span style={{ fontWeight: 700, fontSize: "0.82rem", color: "#34d399" }}>
                                    {money(p.buy_low)} ~ {money(p.buy_high)}
                                  </span>
                                </div>
                              )}
                              {p.entry_comment && (
                                <div style={{ fontSize: "0.66rem", color: p.overheated ? "#f87171" : "var(--color-muted)", lineHeight: 1.4 }}>
                                  {p.overheated ? "⚠️ " : ""}{p.entry_comment}
                                </div>
                              )}
                            </div>
                          )}

                          {/* 액션 버튼 */}
                          <div style={{ display: "flex", gap: "5px" }}>
                            <button
                              className="stockcy-btn stockcy-btn-secondary"
                              style={{ flex: 1, padding: "5px 4px", fontSize: "0.71rem", display: "flex", alignItems: "center", justifyContent: "center", gap: "3px" }}
                              onClick={() => router.push(`/search?q=${p.code}&market=KR`)}
                            >
                              <BarChart2 size={11} /> 차트보기
                            </button>
                            <button
                              className="stockcy-btn stockcy-btn-secondary"
                              style={{ flex: 1, padding: "5px 4px", fontSize: "0.71rem", display: "flex", alignItems: "center", justifyContent: "center", gap: "3px" }}
                              onClick={() => {
                                const ctx = [
                                  `패턴 매칭 점수: ${p.match_score}점`,
                                  p.rsi != null   ? `RSI: ${p.rsi}` : null,
                                  p.vol_ratio != null ? `거래량 비율: ${p.vol_ratio}배` : null,
                                  p.ma_aligned    ? "MA 정배열 확인됨" : null,
                                  p.signal === "both" ? "거래량 급증+등락률 상위 이중 신호" : p.signal === "pullback" ? "시장 전체에서 추린 눌림목 후보(추세 안 조정·거래량 조용)" : `신호 유형: ${p.signal}`,
                                ].filter(Boolean).join(" / ");
                                setSelectedStock({ code: p.code, name: p.name, market: isUsPat ? "미국" : "국내", patternContext: ctx });
                              }}
                            >
                              <Zap size={11} /> AI분석
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}

              {/* AI 진입 전략 */}
              {data.ai_narrative && (
                <div style={{ background: "rgba(124,58,237,0.06)", border: "1px solid rgba(124,58,237,0.2)", borderRadius: "10px", padding: "1.1rem 1.3rem" }}>
                  <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#a78bfa", marginBottom: "0.75rem", display: "flex", alignItems: "center", gap: "0.4rem" }}>
                    🧠 AI 진입 전략 <AiCostBadge small />
                  </div>
                  <MarkdownLite text={data.ai_narrative} style={{ fontSize: "0.87rem", color: "var(--color-text)", lineHeight: 1.85 }} />
                </div>
              )}

              <PerformanceVerification />
              <DailyAlertCard />
            </div>
          )}
        </SSEPanel>
        </>
      )}

      {/* 수급 이동 감지 — KR/US 토글 */}

    </div>
  );
}
