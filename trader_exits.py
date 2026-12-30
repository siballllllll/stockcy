"""섀도우 T '학습형 트레이더'의 매도 규칙 학습 (v3.236.0).

[왜] 섀도우는 전부 '산 지 N일이면 판다'(기간 청산)였다 — 측정용으로는 맞지만 실제 매매처럼
     '언제 파는가'를 배울 수가 없다. 사용자 요청(12-28): "기간에 얽매이지 말고 기준과 판단으로
     팔고, 승률 좋았던 걸 기준으로 계속 학습하라."
[근거] 12-28 되감기(섀도우 매매 522건, 일봉): 기간 청산 승률 33.9%·평균 -2.68%.
     손절-10+추적(+10→-6) 42.7%·-0.64%, 추적만 55.7%·-3.12%(폭락기 -12.4%).
     → ① 손절만 두면 승률이 바닥난다(27%) ② 승률 1등 규칙이 폭락기에 크게 잃는다
       ③ 평상시와 하락장에 맞는 규칙이 다르다. 그래서 고정 규칙이 아니라 매일 다시 고른다.

[방식]
  1. 후보 규칙 메뉴(RULES) — 전부 기간 청산이 없다. 가격(손절·본전·추적·익절)과 추세(20일선)만 본다.
  2. 매일 장 마감 뒤 최근 LOOKBACK_DAYS 동안 섀도우들이 실제로 산 자리(중복 제거)를 각 규칙으로
     되감아 채점한다. Gemini·OpenAI 호출 0.
  3. 고르는 기준: 평균 수익이 기간 청산(벤치마크)보다 나쁘지 않은 규칙 중 **승률 최고**.
     승률만 보면 꼬리 손실 규칙(추적만)이 뽑히기 때문에 평균 조건을 건다. 통과 규칙이 없으면 평균 최고.
  4. 국면별로 따로 고른다 — 매수 전날 KOSPI 종가가 20일선 아래면 '하락장', 아니면 '평상'.
     국면 표본이 MIN_N 미만이면 전체 기준 선택을 쓴다.
  5. 선택이 바뀌면 텔레그램 + trader_exit_policy 테이블에 이력(V38: 되감기 성적 vs 실제 성적).

⚠️ 되감기는 일봉이다 — 같은 날 손절선·익절선을 둘 다 건드리면 손절이 먼저라고 본다(보수적).
⚠️ 아직 규칙이 안 걸린 매매는 마지막 종가로 평가한다(미결). 최근 매수일수록 미결 비중이 크다.
"""
import json
import logging
from datetime import datetime, timedelta

logger = logging.getLogger("trader_exits")

OWNER = "SHADOW_T"
LOOKBACK_DAYS = 150          # 되감을 매수 기간(달력일) — 하락장 표본을 남기려고 넉넉히
MIN_N = 30                   # 국면별 선택에 필요한 최소 표본
HORIZON = 40                 # 되감기 최대 거래일 (규칙이 안 걸리면 미결로 평가)
FEE = 0.21
DISASTER = -20.0
DEFAULT_RULE = "S10_T10_6"

# 키: (손절%, 본전 발동%, 추적 발동%, 추적폭%, 익절%, 20일선 이탈%) — None은 미사용.
# 재난 -20%는 모든 규칙에 공통으로 깔린다.
RULES = {
    "S7_T8_5":      {"label": "손절 -7% · +8% 찍으면 고점 -5% 추적", "stop": -7, "trail_on": 8, "trail": 5},
    "S10_T10_6":    {"label": "손절 -10% · +10% 찍으면 고점 -6% 추적", "stop": -10, "trail_on": 10, "trail": 6},
    "S10_T15_8":    {"label": "손절 -10% · +15% 찍으면 고점 -8% 추적", "stop": -10, "trail_on": 15, "trail": 8},
    "S7_BE5_T8_5":  {"label": "손절 -7% · +5% 넘으면 본전 보호 · +8% 고점 -5% 추적",
                     "stop": -7, "be_on": 5, "trail_on": 8, "trail": 5},
    "S5_T6_4":      {"label": "손절 -5% · +6% 찍으면 고점 -4% 추적", "stop": -5, "trail_on": 6, "trail": 4},
    "S7_TP8":       {"label": "손절 -7% · +8% 익절", "stop": -7, "tp": 8},
    "T8_5":         {"label": "추적만 (+8% 찍으면 고점 -5%)", "trail_on": 8, "trail": 5},
    "S10_MA20_T10": {"label": "손절 -10% · 20일선 -3% 이탈 · +10% 고점 -6% 추적",
                     "stop": -10, "ma20": -3, "trail_on": 10, "trail": 6},
    "MA20":         {"label": "20일선 -3% 이탈만", "ma20": -3},
}
BENCH = {"label": "기간 청산 7거래일 (기존 섀도우)", "max_days": 7}


def _conn():
    from db import get_db_conn
    return get_db_conn()


def _ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS trader_exit_policy (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        learned_at TEXT, regime TEXT, rule_key TEXT, n INTEGER,
        win REAL, avg REAL, bench_win REAL, bench_avg REAL, table_json TEXT)""")


# ── 시세 ──────────────────────────────────────────────────────────────────────
_OHLC = {}


def _daily(tk: str):
    """종목 일봉 — 하루 한 번만 받는다(학습 범위 전체를 한 번에). 종목마다 시작일을 달리 받으면
    같은 종목을 매수 건수만큼 다시 받아 학습이 7분 넘게 걸렸다."""
    key = (tk, datetime.now().strftime("%Y-%m-%d"))
    if key in _OHLC:
        return _OHLC[key]
    start = (datetime.now() - timedelta(days=LOOKBACK_DAYS + 60)).strftime("%Y-%m-%d")
    import time as _t
    for attempt in range(2):
        try:
            import FinanceDataReader as fdr
            df = fdr.DataReader(tk, start)
            if df is not None and not df.empty:
                _OHLC[key] = df          # 성공만 캐시한다 — 실패를 캐시하면 그날 내내 빈손(v3.236.1)
                return df
            _FETCH_ERR[tk] = "빈 응답"
        except Exception as e:
            _FETCH_ERR[tk] = f"{type(e).__name__}: {str(e)[:120]}"
        _t.sleep(1.0 + attempt)
    return None


_FETCH_ERR = {}   # 종목별 마지막 시세 실패 사유 — 학습 결과에 표본 몇 개를 실어 원인을 보이게 한다


def regime_on(date_str: str) -> str:
    """그 날짜 '전날까지' KOSPI 종가가 20일선 아래면 하락장. 데이터가 없으면 평상."""
    try:
        df = _daily("KS11")
        sub = df[df.index < date_str]["Close"]
        if len(sub) < 20:
            return "평상"
        return "하락장" if float(sub.iloc[-1]) < float(sub.iloc[-20:].mean()) else "평상"
    except Exception:
        return "평상"


# ── 되감기 ────────────────────────────────────────────────────────────────────
def simulate(bars: list, bp: float, rule: dict):
    """bars: [(close_ma20_or_None, o, h, l, c)] 매수 다음 거래일부터. → (수익%, 보유거래일, 사유, 확정여부)"""
    peak = bp
    for i, (ma20, o, h, l, c) in enumerate(bars):
        days = i + 1
        lv = [bp * (1 + DISASTER / 100)]
        if rule.get("stop") is not None:
            lv.append(bp * (1 + rule["stop"] / 100))
        if rule.get("be_on") and peak >= bp * (1 + rule["be_on"] / 100):
            lv.append(bp * 1.005)
        if rule.get("trail_on") and peak >= bp * (1 + rule["trail_on"] / 100):
            lv.append(peak * (1 - rule["trail"] / 100))
        line = max(lv)
        if o <= line:
            return o / bp * 100 - 100 - FEE, days, "갭하락", True
        if l <= line:
            return line / bp * 100 - 100 - FEE, days, "손절/추적", True
        if rule.get("tp") is not None and h >= bp * (1 + rule["tp"] / 100):
            return max(o, bp * (1 + rule["tp"] / 100)) / bp * 100 - 100 - FEE, days, "익절", True
        peak = max(peak, h)
        if rule.get("ma20") is not None and ma20 and c < ma20 * (1 + rule["ma20"] / 100):
            return c / bp * 100 - 100 - FEE, days, "20일선 이탈", True
        if rule.get("max_days") and days >= rule["max_days"]:
            return c / bp * 100 - 100 - FEE, days, "기간", True
    if not bars:
        return None
    return bars[-1][4] / bp * 100 - 100 - FEE, len(bars), "미결", False


# 섀도우 owner → 매수 전략 키. 짝 전략은 매수 규칙이 원본과 같으므로 원본으로 묶는다.
# E(랜덤)는 '운이냐 실력이냐'의 눈금자라 T의 매수 후보가 될 수 없다(매도 규칙 학습 표본으로만 쓴다).
STRAT_OF = {"SHADOW_A": "SHADOW_A", "SHADOW_A2": "SHADOW_A", "SHADOW_B": "SHADOW_B",
            "SHADOW_C": "SHADOW_C", "SHADOW_C4": "SHADOW_C", "SHADOW_C2": "SHADOW_C2",
            "SHADOW_C3": "SHADOW_C3", "SHADOW_D": "SHADOW_D", "SHADOW_D2": "SHADOW_D",
            "SHADOW_F": "SHADOW_F", "SHADOW_F2": "SHADOW_F", "SHADOW_G": "SHADOW_G", "SHADOW_H": "SHADOW_G"}
STRAT_LABEL = {"SHADOW_A": "A 순수 눌림목", "SHADOW_B": "B ML 순종", "SHADOW_C": "C 이슈×구간",
               "SHADOW_C2": "C2 이슈×구간(반복 제외)", "SHADOW_C3": "C3 구간만", "SHADOW_D": "D 수급 추종",
               "SHADOW_F": "F 모멘텀 추격", "SHADOW_G": "G/H 촉매 모멘텀"}
STRAT_MIN_N = 20      # 전략 활성에 필요한 최소 표본
STRAT_MIN_WIN = 45.0  # 활성 조건 — 고른 매도 규칙으로 승률 45%+ 이고 평균 플러스


def _entries(cur, since: str) -> list:
    """섀도우들이 실제로 산 자리 (국내·첫 진입만). 같은 날 같은 종목은 한 번만 세고,
    그 자리를 산 전략들(strats)을 함께 단다 — 전략별 채점용. T 자신의 매수는 전략에 넣지 않는다."""
    idx, out = {}, []
    q = [("""SELECT owner, ticker, buy_price, buy_date AS d FROM trade_history
             WHERE owner LIKE 'SHADOW%' AND COALESCE(add_count,0)=0 AND buy_date >= ?""", (since,)),
         ("""SELECT owner, ticker, COALESCE(first_buy_price, buy_price) AS buy_price, updated_time AS d FROM portfolio
             WHERE owner LIKE 'SHADOW%' AND updated_time >= ?""", (since,))]
    for sql, args in q:
        cur.execute(sql, args)
        for r in cur.fetchall():
            tk = str(r["ticker"]); d = str(r["d"] or "")[:10]
            if not tk.isdigit() or not d:
                continue
            e = idx.get((tk, d))
            if e is None:
                e = {"ticker": tk, "bp": float(r["buy_price"] or 0), "date": d, "strats": set()}
                idx[(tk, d)] = e
                out.append(e)
            st = STRAT_OF.get(str(r["owner"]).upper())
            if st:
                e["strats"].add(st)
    return out


def _bars_after(tk: str, date: str):
    df = _daily(tk)
    if df is None or df.empty:
        return None
    ma = df["Close"].rolling(20).mean()
    rows = []
    for idx, x in df[df.index > date].iloc[:HORIZON].iterrows():
        m = ma.loc[idx]
        rows.append((None if m != m else float(m), float(x.Open), float(x.High), float(x.Low), float(x.Close)))
    return rows


def _stat(lst: list) -> dict:
    if not lst:
        return {"n": 0}
    p = [x[0] for x in lst]
    return {"n": len(p), "win": round(100 * sum(1 for v in p if v > 0) / len(p), 1),
            "avg": round(sum(p) / len(p), 2), "hold": round(sum(x[1] for x in lst) / len(lst), 1),
            "open": sum(1 for x in lst if not x[3])}


def _pick(table: dict):
    """평균이 벤치마크 이상인 규칙 중 승률 최고 → 없으면 평균 최고."""
    b = table.get("BENCH", {})
    cands = [(k, v) for k, v in table.items() if k != "BENCH" and v.get("n")]
    if not cands:
        return DEFAULT_RULE
    ok = [(k, v) for k, v in cands if v["avg"] >= b.get("avg", -999)]
    if ok:
        return max(ok, key=lambda kv: (kv[1]["win"], kv[1]["avg"]))[0]
    return max(cands, key=lambda kv: kv[1]["avg"])[0]


def learn(notify: bool = True) -> dict:
    """후보 규칙 전부를 되감아 채점하고 국면별 규칙을 고른다. 하루 한 번(장 마감 뒤)."""
    conn = _conn(); cur = conn.cursor()
    try:
        _ensure(cur)
        since = (datetime.now() - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
        res = {g: {k: [] for k in list(RULES) + ["BENCH"]} for g in ("전체", "평상", "하락장")}
        sres = {}   # 전략 → 국면 → 규칙 → [결과]
        used = skipped = no_data = 0
        _FETCH_ERR.clear()
        entries = _entries(cur, since)
        for e in entries:
            bars = _bars_after(e["ticker"], e["date"])
            if bars is None:
                no_data += 1
                continue
            if len(bars) < 3 or e["bp"] <= 0:
                continue
            if abs(bars[0][1] / e["bp"] - 1) > 0.15:     # 코드 오류·액면분할 등 데이터 불일치
                skipped += 1
                continue
            used += 1
            g = regime_on(e["date"])
            for k, rule in list(RULES.items()) + [("BENCH", BENCH)]:
                out = simulate(bars, e["bp"], rule)
                if out:
                    res["전체"][k].append(out); res[g][k].append(out)
                    for st in e["strats"]:
                        sg = sres.setdefault(st, {gg: {kk: [] for kk in list(RULES) + ["BENCH"]}
                                                  for gg in ("전체", "평상", "하락장")})
                        sg["전체"][k].append(out); sg[g][k].append(out)
        tables = {g: {k: _stat(v) for k, v in rs.items()} for g, rs in res.items()}
        diag = {"entries": len(entries), "used": used, "skipped": skipped, "no_data": no_data,
                "errors": dict(list(_FETCH_ERR.items())[:3])}
        # [v3.236.1] 시세를 못 받아 표본이 비면 **기존 규칙을 유지**한다. 12-29엔 0건, 12-30엔 17건으로
        # 학습해 '20일선 이탈만'(평소 승률 27%짜리)이 뽑혔다 — 데이터 실패가 규칙 교체로 번지면 안 된다.
        if used < MIN_N:
            logger.error(f"[trader exits] 표본 부족 — 기존 규칙 유지 {diag}")
            return {"kept": True, **diag}
        prev = current_policy(cur)
        prev_strats = {"active": sorted({st for g in ("평상", "하락장")
                                         for st in active_strategies(g, cur)})}
        picks = {}
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for g in ("평상", "하락장", "전체"):
            t = tables[g] if tables[g]["BENCH"].get("n", 0) >= MIN_N else tables["전체"]
            k = _pick(t)
            picks[g] = k
            s = t.get(k, {}); b = t.get("BENCH", {})
            cur.execute("""INSERT INTO trader_exit_policy (learned_at, regime, rule_key, n, win, avg,
                           bench_win, bench_avg, table_json) VALUES (?,?,?,?,?,?,?,?,?)""",
                        (now, g, k, s.get("n"), s.get("win"), s.get("avg"), b.get("win"), b.get("avg"),
                         json.dumps(t, ensure_ascii=False)))
        strat = _save_strategies(cur, now, sres)
        conn.commit()
        changed = {g: (prev.get(g, {}).get("rule_key"), picks[g]) for g in ("평상", "하락장")
                   if prev.get(g, {}).get("rule_key") != picks[g]}
        if notify and changed:
            _notify(changed, tables)
        prev_active = set(prev_strats.get("active", []))
        new_active = set(strat.get("active", []))
        if notify and prev_active != new_active:
            _notify_strats(prev_active, new_active, strat)
        return {**diag, "picks": picks, "changed": changed, "strategies": strat}
    finally:
        conn.close()


def _ensure_strat(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS trader_strategy_policy (
        id INTEGER PRIMARY KEY AUTOINCREMENT, learned_at TEXT, strategy TEXT, regime TEXT,
        rule_key TEXT, n INTEGER, win REAL, avg REAL, bench_win REAL, bench_avg REAL,
        active INTEGER, table_json TEXT)""")


def _save_strategies(cur, now: str, sres: dict) -> dict:
    """전략마다 국면별로 매도 규칙을 고르고, 그 조합이 '지금 먹히는가'(활성)를 판정해 저장한다.
    국면 표본이 MIN_N 미만이면 그 전략의 전체 기준 선택을 쓴다."""
    _ensure_strat(cur)
    summary = {"active": [], "rows": {}}
    for st, groups in sres.items():
        tables = {g: {k: _stat(v) for k, v in rs.items()} for g, rs in groups.items()}
        for g in ("평상", "하락장", "전체"):
            t = tables[g] if tables[g]["BENCH"].get("n", 0) >= MIN_N else tables["전체"]
            k = _pick(t)
            s = t.get(k, {}); b = t.get("BENCH", {})
            act = int((s.get("n") or 0) >= STRAT_MIN_N and (s.get("avg") or 0) > 0
                      and (s.get("win") or 0) >= STRAT_MIN_WIN)
            cur.execute("""INSERT INTO trader_strategy_policy (learned_at, strategy, regime, rule_key, n, win,
                           avg, bench_win, bench_avg, active, table_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (now, st, g, k, s.get("n"), s.get("win"), s.get("avg"), b.get("win"), b.get("avg"),
                         act, json.dumps(t, ensure_ascii=False)))
            summary["rows"].setdefault(st, {})[g] = {"rule": k, "n": s.get("n"), "win": s.get("win"),
                                                     "avg": s.get("avg"), "active": act}
            if act and g in ("평상", "하락장") and st not in summary["active"]:
                summary["active"].append(st)
    return summary


def strategy_policy(cur=None) -> dict:
    """최신 학습분의 전략별 정책 → {전략: {국면: row}}"""
    own = cur is None
    if own:
        conn = _conn(); cur = conn.cursor()
    try:
        _ensure_strat(cur)
        cur.execute("SELECT MAX(learned_at) AS m FROM trader_strategy_policy")
        r = cur.fetchone()
        if not r or not r["m"]:
            return {}
        cur.execute("""SELECT strategy, regime, rule_key, n, win, avg, bench_win, bench_avg, active, learned_at
                       FROM trader_strategy_policy WHERE learned_at=?""", (r["m"],))
        out = {}
        for x in cur.fetchall():
            d = dict(x); d["label"] = RULES.get(d["rule_key"], {}).get("label", d["rule_key"])
            out.setdefault(d["strategy"], {})[d["regime"]] = d
        return out
    finally:
        if own:
            conn.close()


def active_strategies(regime: str, cur=None) -> list:
    """오늘 국면에서 '지금 먹히는' 전략들 — 그 매도 규칙 기준 평균이 높은 순."""
    pol = strategy_policy(cur)
    rows = [(st, g.get(regime) or g.get("전체")) for st, g in pol.items()]
    rows = [(st, r) for st, r in rows if r and r.get("active")]
    rows.sort(key=lambda x: -(x[1].get("avg") or 0))
    return [st for st, _ in rows]


def rule_for_strategy(strategy: str, regime: str, cur=None) -> tuple:
    """그 전략으로 산 포지션의 매도 규칙 → (규칙키, 규칙). 전략 정책이 없으면 전체 규칙."""
    g = (strategy_policy(cur).get(strategy) or {})
    r = g.get(regime) or g.get("전체")
    if r and r.get("rule_key") in RULES:
        return r["rule_key"], RULES[r["rule_key"]]
    _, k, rule = rule_for_today(cur)
    return k, rule


def _notify_strats(prev: set, new: set, strat: dict):
    try:
        from telegram_bot import send_message
        lab = lambda s: STRAT_LABEL.get(s, s)
        lines = ["🎓 섀도우 T 매수 전략 변경 (학습 결과)"]
        if new - prev:
            lines.append("➕ 새로 씀: " + ", ".join(lab(s) for s in sorted(new - prev)))
        if prev - new:
            lines.append("➖ 그만 씀: " + ", ".join(lab(s) for s in sorted(prev - new)))
        for s in sorted(new):
            r = strat["rows"].get(s, {}).get("전체", {})
            lines.append(f"  · {lab(s)}: {RULES.get(r.get('rule'), {}).get('label', r.get('rule'))}"
                         f" — {r.get('n')}건 승률 {r.get('win')}% 평균 {r.get('avg')}%")
        if not new:
            lines.append("지금 먹히는 전략이 없어 T는 새로 사지 않고 쉽니다.")
        lines.append("\n※ 가상매매. 섀도우 전략별 최근 매수 자리를 매도 규칙과 함께 매일 다시 채점합니다.")
        send_message("\n".join(lines))
    except Exception as e:
        logger.error(f"[trader exits] 전략 알림 실패: {e}")


def current_policy(cur=None) -> dict:
    """국면별 최신 선택 → {'평상': {...}, '하락장': {...}, '전체': {...}}"""
    own = cur is None
    if own:
        conn = _conn(); cur = conn.cursor()
    try:
        _ensure(cur)
        out = {}
        for g in ("평상", "하락장", "전체"):
            cur.execute("""SELECT learned_at, rule_key, n, win, avg, bench_win, bench_avg FROM trader_exit_policy
                           WHERE regime=? ORDER BY id DESC LIMIT 1""", (g,))
            r = cur.fetchone()
            if r:
                d = dict(r); d["label"] = RULES.get(d["rule_key"], {}).get("label", d["rule_key"])
                out[g] = d
        return out
    finally:
        if own:
            conn.close()


def rule_for_today(cur=None) -> tuple:
    """오늘 국면과 그 국면의 규칙 → (국면, 규칙키, 규칙)."""
    g = regime_on(datetime.now().strftime("%Y-%m-%d") + " 23:59")
    pol = current_policy(cur)
    k = (pol.get(g) or pol.get("전체") or {}).get("rule_key") or DEFAULT_RULE
    return g, k, RULES.get(k, RULES[DEFAULT_RULE])


def ma20_of(tk: str):
    """전일까지 종가 20일 평균 (라이브 20일선 이탈 판정용, 하루 캐시)."""
    try:
        df = _daily(tk)
        sub = df[df.index < datetime.now().strftime("%Y-%m-%d")]["Close"]
        return float(sub.iloc[-20:].mean()) if len(sub) >= 20 else None
    except Exception:
        return None


def exit_reason(rule_key: str, rule: dict, regime: str, bp: float, px: float, peak: float,
                ma20=None, near_close: bool = False):
    """라이브 매도 판정 — simulate와 같은 순서. 기간은 보지 않는다. → 사유 또는 None."""
    net = (px - bp) / bp * 100 - FEE
    tag = f"[{regime}·{rule_key}]"
    if net <= DISASTER:
        return f"재난 손절 {net:+.2f}% {tag}"
    if rule.get("stop") is not None and px <= bp * (1 + rule["stop"] / 100):
        return f"손절 {net:+.2f}% (기준 {rule['stop']}%) {tag}"
    if rule.get("be_on") and peak >= bp * (1 + rule["be_on"] / 100) and px <= bp * 1.005:
        return f"본전 보호 {net:+.2f}% (고점 {peak / bp * 100 - 100:+.1f}%까지 갔다 되돌림) {tag}"
    if rule.get("trail_on") and peak >= bp * (1 + rule["trail_on"] / 100) \
            and px <= peak * (1 - rule["trail"] / 100):
        return (f"추적 익절 {net:+.2f}% (고점 {peak / bp * 100 - 100:+.1f}%에서 "
                f"{(1 - px / peak) * 100:.1f}% 내려옴) {tag}")
    if rule.get("tp") is not None and px >= bp * (1 + rule["tp"] / 100):
        return f"익절 {net:+.2f}% (기준 +{rule['tp']}%) {tag}"
    # 20일선 이탈은 종가 기준 규칙이라 장 마감 무렵(15:00~)에만 본다 — 장중 흔들림에 팔지 않게.
    if near_close and rule.get("ma20") is not None and ma20 and px < ma20 * (1 + rule["ma20"] / 100):
        return f"20일선 이탈 {net:+.2f}% (20일선 {ma20:,.0f} 대비 {(px / ma20 - 1) * 100:+.1f}%) {tag}"
    return None


def _notify(changed: dict, tables: dict):
    try:
        from telegram_bot import send_message
        lines = ["🎓 섀도우 T 매도 규칙 변경 (학습 결과)"]
        for g, (old, new) in changed.items():
            t = tables[g] if tables[g]["BENCH"].get("n", 0) >= MIN_N else tables["전체"]
            s = t.get(new, {}); b = t.get("BENCH", {})
            _f = lambda v: "—" if v is None else f"{v:+.2f}"
            lines.append(f"\n[{g}] {RULES.get(old, {}).get('label', old or '없음')}\n→ {RULES[new]['label']}"
                         f"\n  되감기 {s.get('n')}건 승률 {s.get('win')}% 평균 {_f(s.get('avg'))}%"
                         f" (기간 청산 {b.get('win')}% / {_f(b.get('avg'))}%)")
        lines.append("\n※ 가상매매. 섀도우들이 산 자리를 매일 되감아 다시 고릅니다.")
        send_message("\n".join(lines))
    except Exception as e:
        logger.error(f"[trader exits] 알림 실패: {e}")


def status() -> dict:
    """화면용 — 국면별 현재 규칙 + 최신 채점표."""
    conn = _conn(); cur = conn.cursor()
    try:
        _ensure(cur)
        pol = current_policy(cur)
        cur.execute("SELECT table_json FROM trader_exit_policy WHERE regime='전체' ORDER BY id DESC LIMIT 1")
        r = cur.fetchone()
        table = json.loads(r["table_json"]) if r else {}
        labels = {k: v["label"] for k, v in RULES.items()}; labels["BENCH"] = BENCH["label"]
        sp = strategy_policy(cur)
        today = regime_on(datetime.now().strftime("%Y-%m-%d") + " 23:59")
        strategies = []
        for st, g in sp.items():
            r = g.get(today) or g.get("전체") or {}
            strategies.append({"strategy": st, "label": STRAT_LABEL.get(st, st), "rule_key": r.get("rule_key"),
                               "rule_label": r.get("label"), "n": r.get("n"), "win": r.get("win"),
                               "avg": r.get("avg"), "bench_win": r.get("bench_win"),
                               "bench_avg": r.get("bench_avg"), "active": bool(r.get("active"))})
        strategies.sort(key=lambda x: (not x["active"], -(x["avg"] or -99)))
        return {"policy": pol, "table": table, "labels": labels, "strategies": strategies,
                "today_regime": regime_on(datetime.now().strftime("%Y-%m-%d") + " 23:59")}
    finally:
        conn.close()


if __name__ == "__main__":
    import sys
    r = learn(notify="--notify" in sys.argv)
    print(json.dumps(r, ensure_ascii=False))
    st = status()
    for k, v in st["table"].items():
        print(f"{st['labels'].get(k, k):40s} {v}")
