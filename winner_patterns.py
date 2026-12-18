"""이긴 쪽 공통점 주간 리포트 (v3.232.0, VERIFY.md V35).

[왜] 지금까지의 학습은 '지는 것 피하기'뿐이었다 — 시나리오 프롬프트의 실패 사례, 사후 적중률 배지,
뒷북 제외. 사용자 방향(2026-12-18): 이기고 있는 쪽의 공통점을 계속 학습한다. 이 모듈은 그 재료를
매주 결정론으로(과금 0) 만든다:
  ① 시나리오 종목 — 역할·시장 방향·기간·섹터·테마·등장 전 5일·AI 확률·본선/대안
  ② 섀도우 확정 거래 — 매수 순간 차트 조건(shadow_pattern_stats와 같은 조건표)

채점은 승률 기준 고정 규칙(v3.214.0) 그대로다:
  시나리오 = 역할 반영 d7 시장 대비 초과(피해는 부호 반전) > 비용(국내 0.21%·미국 0.15%),
             같은 날·같은 종목·같은 역할 1회.
  섀도우   = 보유 기간 시장 대비 초과 > 비용, 같은 날 같은 종목 1회(shadow_pattern_stats.load_trades).

[신호 조건] 비교 칸이 100개 가까워 한 번의 z로는 우연이 섞인다(12-18 실측: 양자컴퓨터는 앞 시기 40%
→ 뒤 시기 86% — 유행이지 공통점이 아니었다). 그래서
  - 최근 창(시나리오 56일·섀도우 112일)에서 표본 MIN_N 이상, 창 전체 기준 대비 z ≥ Z_MIN
  - 창을 날짜 중앙값으로 둘로 나눠 **두 반쪽 모두** 그 반쪽 기준보다 HALF_GAP%p 이상 높을(낮을) 것
둘 다 통과해야 '이긴 공통점/진 공통점'으로 올린다. 장세가 바뀌면 같이 바뀌어야 하는 숫자라
고정 규칙으로 박지 않고 매주 다시 계산한다. 지난주와 비교해 새로 생김/유지/사라짐을 표시한다.

⚠️ 이 리포트는 '보기와 제안용'이다. 시나리오 프롬프트·메인 에이전트 게이트에 자동으로 넣지 않는다
   (자동 이식 금지 — 제안 → 사용자 승인). 반영 설계는 2027-01-12 V30·V35 판정에서 정한다.
"""
from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from datetime import datetime, timedelta

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_csv")
PATH = os.path.join(_DIR, "winner_patterns.json")
HISTORY = os.path.join(_DIR, "winner_patterns_history.jsonl")

WINDOW_DAYS = {"scenario": 56, "shadow": 112}   # 섀도우는 관망 브레이크(10-30) 뒤 매수가 줄어 창을 넓힌다
MIN_N = {"scenario": 40, "shadow": 25}
Z_MIN = 2.0
HALF_GAP = 3.0      # %p — 두 반쪽 각각 이만큼은 기준을 넘어야 한다
TOP_K = 8


# ── 시나리오 ────────────────────────────────────────────────────────────────
def _m5_bucket(v):
    if v is None:
        return None
    return ("-10% 이하" if v <= -10 else "-10~-3%" if v < -3 else "±3%" if v <= 3
            else "+3~10%" if v < 10 else "+10% 이상")


def _prob_bucket(v):
    if v is None:
        return None
    return "50 미만" if v < 50 else "50~64" if v < 65 else "65~79" if v < 80 else "80 이상"


_SCN_AXES = (
    ("역할", lambda r: r["role"]),
    ("시장", lambda r: r["market"]),
    ("기간", lambda r: r["horizon"]),
    ("본선/대안", lambda r: r["scenario_label"]),
    ("시장 방향", lambda r: r["market_direction"]),
    ("등장 전 5일", lambda r: _m5_bucket(r["mom5_at_capture"])),
    ("AI 확률", lambda r: _prob_bucket(r["probability_pct"])),
    ("섹터", lambda r: r["sector"]),
    ("테마", lambda r: r["theme_id"]),
    ("방향×역할", lambda r: f"{r['market_direction']}·{r['role']}" if r["market_direction"] and r["role"] else None),
    ("역할×등장 전 5일", lambda r: f"{r['role']}·{_m5_bucket(r['mom5_at_capture'])}"
                                  if r["role"] and r["mom5_at_capture"] is not None else None),
)


def load_scenario_rows(since: str | None = None) -> list:
    from db import get_db_conn
    conn = get_db_conn(); cur = conn.cursor()
    try:
        sql = ("SELECT substr(captured_at,1,10) AS d, ticker, role, market, horizon, scenario_label, "
               "probability_pct, sector, theme_id, mom5_at_capture, market_direction, d7_return, bench_d7_return "
               "FROM scenario_stocks WHERE d7_return IS NOT NULL AND bench_d7_return IS NOT NULL")
        args = ()
        if since:
            sql += " AND captured_at >= ?"
            args = (since,)
        rows = [dict(r) for r in cur.execute(sql, args).fetchall()]
    finally:
        conn.close()
    seen, out = set(), []
    for r in rows:
        k = (r["d"], r["ticker"], r["role"])
        if k in seen:
            continue
        seen.add(k)
        sign = -1.0 if (r["role"] or "") == "피해" else 1.0
        fee = 0.21 if str(r["ticker"]).isdigit() else 0.15
        e = sign * (float(r["d7_return"]) - float(r["bench_d7_return"]))
        r["e"], r["win"] = e, e > fee
        out.append(r)
    return out


# ── 섀도우 ──────────────────────────────────────────────────────────────────
def load_shadow_rows(since: str | None = None) -> tuple[list, list]:
    import shadow_pattern_stats as sps
    rows = sps.load_trades(since=since)
    for x in rows:
        x["win"] = x["e"] > x["fee"]
    axes = [(lab, (lambda f: (lambda x: "해당" if f(x) else None))(f))
            for key, lab, f in sps._conditions() if key not in ("all", "not_hot")]
    return rows, axes


# ── 공통 채점 ───────────────────────────────────────────────────────────────
def _rate(L):
    return sum(1 for x in L if x["win"]) / len(L) if L else 0.0


def _scan(rows: list, axes, source: str, min_n: int) -> list:
    if len(rows) < min_n * 2:
        return []
    s = sorted(rows, key=lambda x: x["d"])
    split = s[len(s) // 2]["d"]
    first = [x for x in s if x["d"] < split]
    second = [x for x in s if x["d"] >= split]
    base, b1, b2 = _rate(s), _rate(first), _rate(second)
    cells = []
    for axis, f in axes:
        groups = defaultdict(list)
        for x in s:
            try:
                v = f(x)
            except Exception:
                v = None
            if v not in (None, ""):
                groups[v].append(x)
        for v, L in groups.items():
            n = len(L)
            if n < min_n:
                continue
            p = _rate(L)
            z = (p - base) / math.sqrt(max(base * (1 - base), 1e-9) / n)
            h1 = [x for x in L if x["d"] < split]
            h2 = [x for x in L if x["d"] >= split]
            p1 = _rate(h1) if h1 else None
            p2 = _rate(h2) if h2 else None
            label = axis if v == "해당" else f"{axis} = {v}"
            cells.append({
                "source": source, "label": label, "n": n,
                "win_rate": round(p * 100, 1), "base": round(base * 100, 1),
                "excess": round(sum(x["e"] for x in L) / n, 2), "z": round(z, 2),
                "first": round(p1 * 100, 1) if p1 is not None else None, "first_n": len(h1),
                "first_base": round(b1 * 100, 1),
                "second": round(p2 * 100, 1) if p2 is not None else None, "second_n": len(h2),
                "second_base": round(b2 * 100, 1),
                "split": split,
            })
    return cells


def _passes(c: dict, side: str) -> bool:
    if c["first"] is None or c["second"] is None or min(c["first_n"], c["second_n"]) < 10:
        return False
    if side == "win":
        return (c["z"] >= Z_MIN and c["first"] - c["first_base"] >= HALF_GAP
                and c["second"] - c["second_base"] >= HALF_GAP)
    return (c["z"] <= -Z_MIN and c["first_base"] - c["first"] >= HALF_GAP
            and c["second_base"] - c["second"] >= HALF_GAP)


def _fad(c: dict) -> bool:
    """한쪽 반에서만 튄 것 — '유행'으로 따로 보여준다(공통점 아님)."""
    if c["first"] is None or c["second"] is None or abs(c["z"]) < Z_MIN:
        return False
    return not (_passes(c, "win") or _passes(c, "lose"))


def load() -> dict:
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def build(save: bool = True) -> dict:
    since = (datetime.now() - timedelta(days=WINDOW_DAYS["scenario"])).strftime("%Y-%m-%d")
    since_shd = (datetime.now() - timedelta(days=WINDOW_DAYS["shadow"])).strftime("%Y-%m-%d")
    prev = load()
    prev_win = {c["label"] for c in prev.get("winners", [])}
    prev_lose = {c["label"] for c in prev.get("losers", [])}

    scn = load_scenario_rows(since)
    shd, shd_axes = load_shadow_rows(since_shd)
    cells = (_scan(scn, _SCN_AXES, "시나리오", MIN_N["scenario"])
             + _scan(shd, shd_axes, "섀도우", MIN_N["shadow"]))

    winners = sorted([c for c in cells if _passes(c, "win")], key=lambda c: -c["z"])
    losers = sorted([c for c in cells if _passes(c, "lose")], key=lambda c: c["z"])
    fads = sorted([c for c in cells if _fad(c)], key=lambda c: -abs(c["z"]))
    for c in winners:
        c["status"] = "유지" if c["label"] in prev_win else "새로 생김"
    for c in losers:
        c["status"] = "유지" if c["label"] in prev_lose else "새로 생김"
    gone_win = sorted(prev_win - {c["label"] for c in winners})
    gone_lose = sorted(prev_lose - {c["label"] for c in losers})

    out = {
        "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window_since": {"시나리오": since, "섀도우": since_shd},
        "rule": f"최근 시나리오 {WINDOW_DAYS['scenario']}일·섀도우 {WINDOW_DAYS['shadow']}일 · z≥{Z_MIN} · 두 반쪽 모두 기준 대비 {HALF_GAP}%p 이상 · "
                f"표본 시나리오 {MIN_N['scenario']}/섀도우 {MIN_N['shadow']}건+",
        "n": {"시나리오": len(scn), "섀도우": len(shd)},
        "base": {"시나리오": round(_rate(scn) * 100, 1) if scn else None,
                 "섀도우": round(_rate(shd) * 100, 1) if shd else None},
        "winners": winners, "losers": losers, "fads": fads[:TOP_K],
        "gone_winners": gone_win, "gone_losers": gone_lose,
    }
    if save:
        os.makedirs(_DIR, exist_ok=True)
        with open(PATH, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        with open(HISTORY, "a", encoding="utf-8") as f:
            f.write(json.dumps({"built_at": out["built_at"], "n": out["n"], "base": out["base"],
                                "winners": [(c["label"], c["win_rate"], c["n"]) for c in winners],
                                "losers": [(c["label"], c["win_rate"], c["n"]) for c in losers]},
                               ensure_ascii=False) + "\n")
    return out


def format_telegram(r: dict) -> str:
    def line(c):
        tag = " 🆕" if c.get("status") == "새로 생김" else ""
        return (f"• [{c['source']}] {c['label']} — <b>{c['win_rate']}%</b> (기준 {c['base']}%, {c['n']}건)"
                f" · 앞 {c['first']}% / 뒤 {c['second']}%{tag}")
    L = [f"🏆 <b>이긴 쪽 공통점 주간 리포트</b> ({r['built_at'][:10]})",
         f"시나리오 최근 {WINDOW_DAYS['scenario']}일 {r['n']['시나리오']}건(기준 {r['base']['시나리오']}%) · "
         f"섀도우 최근 {WINDOW_DAYS['shadow']}일 {r['n']['섀도우']}건(기준 {r['base']['섀도우']}%)",
         "두 시기 모두에서 이긴(진) 것만 올립니다.", ""]
    L.append("✅ <b>이긴 쪽</b>")
    L += [line(c) for c in r["winners"][:TOP_K]] or ["• (조건 통과 없음)"]
    L += ["", "❌ <b>진 쪽</b>"]
    L += [line(c) for c in r["losers"][:TOP_K]] or ["• (조건 통과 없음)"]
    if r["fads"]:
        L += ["", "⚠️ <b>한 시기에만 튄 것(유행 — 공통점 아님)</b>"]
        L += [f"• [{c['source']}] {c['label']} — 앞 {c['first']}% / 뒤 {c['second']}% ({c['n']}건)"
              for c in r["fads"][:5]]
    if r["gone_winners"]:
        L += ["", "📉 지난주엔 이겼는데 이번 주 빠진 것: " + ", ".join(r["gone_winners"][:6])]
    L += ["", "※ 보기·제안용 — 시나리오·에이전트에 자동 반영하지 않습니다(V35, 01-12 설계)."]
    return "\n".join(L)


if __name__ == "__main__":
    import sys
    r = build(save="--dry" not in sys.argv)
    print(format_telegram(r))
