"""행위자 연쇄 예측 — "A가 무엇에 묶이면 B가 어떻게 움직인다"를 기록하고 수급으로 채점 (v3.234.0)

[왜 — 12-22 사용자 질문]
"선거 때문에 연기금 리밸런싱을 막자 연기금 포지션이 외국인에게 노출됐고, 외국인이 대량
순매도했다" 같은 여러 단계 추론을 시스템이 할 수 있는가. 기존 시나리오는 "이슈 → 수혜/피해
종목" 한 단계뿐이고, 사람(주체)이 제약·유인 때문에 어떻게 움직이는지는 다루지 않았다.

[무엇을 하나]
1. 딥다이브 프롬프트가 이슈마다 actor_chain(2~4단계)을 쓴다. 뚜렷한 연쇄가 없으면 null.
   마지막 단계는 반드시 수급으로 확인 가능한 check 하나:
   (외국인/기관/개인) × (코스피/코스닥 또는 국내 종목) × (순매수/순매도) × N영업일 안.
2. record() — 생성 직후 연쇄를 저장. 같은 주체가 직전 5영업일에 이미 같은 방향이었는지
   (prior_net)도 함께 적는다. "이미 팔고 있는 걸 계속 판다"는 예측은 맞아도 가치가 낮다.
   그래서 연장(continuation)과 전환(reversal)을 따로 집계한다. 의미 있는 건 전환 쪽이다.
3. collect_market_daily() — 네이버는 시장 전체 투자자 수급을 당일 값만 준다
   (/api/index/KOSPI/trend, 억원). 그래서 매일 마감 뒤 직접 쌓는다. 지난 날은 못 채운다.
4. grade() — 기한이 찬 예측을 실제 순매수 합계로 채점한다.
   종목: data_kr.get_kr_investor_trend (KIS, 실패 시 네이버 추정 — 추정은 외국인만 유효).

[하지 않는 것]
매매 신호로 쓰지 않는다. 드문 사건이라 두 시기 재현 기준을 통과할 표본이 쌓이기 전까지는
가설 카드다. 판정은 VERIFY.md V36.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

WHO = ("외국인", "기관", "개인")
_WHO_KEY = {"외국인": "foreign", "기관": "inst", "개인": "individual"}
_MARKETS = {"KOSPI": "KOSPI", "코스피": "KOSPI", "KOSDAQ": "KOSDAQ", "코스닥": "KOSDAQ"}
PRIOR_DAYS = 5
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def _conn():
    from db import get_db_conn
    return get_db_conn()


def _ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS actor_chains (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT, start_date TEXT, issue_title TEXT, steps TEXT,
        who TEXT, target_kind TEXT, ticker TEXT, target_name TEXT,
        direction TEXT, within_days INTEGER,
        prior_net REAL, continuation INTEGER,
        status TEXT DEFAULT '대기', result_net REAL, result_unit TEXT,
        graded_at TEXT, note TEXT)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS market_investor_daily (
        trade_date TEXT, market TEXT, foreign_net REAL, inst_net REAL, individual_net REAL,
        fetched_at TEXT, PRIMARY KEY (trade_date, market))""")


# ── 1. 기록 ─────────────────────────────────────────────────────────────────

def _start_date(now: datetime) -> str:
    """예측이 시작되는 첫 거래일. 장 마감(15:30) 뒤 생성분은 다음 날부터 센다."""
    d = now.date() if (now.hour, now.minute) < (15, 30) else now.date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _parse_check(chain: dict) -> dict | None:
    """AI가 쓴 check를 채점 가능한 형태로. 못 쓰는 건 버린다(억지 해석 금지)."""
    ck = (chain or {}).get("check") or {}
    who = str(ck.get("who") or "").strip()
    who = next((w for w in WHO if w in who), "")
    d = str(ck.get("direction") or "")
    direction = "순매도" if "매도" in d else "순매수" if "매수" in d else ""
    try:
        days = int(re.sub(r"[^0-9]", "", str(ck.get("within_days") or "")) or 0)
    except ValueError:
        days = 0
    if not who or not direction or not (1 <= days <= 10):
        return None
    tk = str(ck.get("ticker") or "").strip().upper()
    name = str(ck.get("target") or "").strip()
    mk = _MARKETS.get(tk) or _MARKETS.get(name.upper()) or _MARKETS.get(name)
    if mk:
        return {"who": who, "direction": direction, "within_days": days,
                "target_kind": "market", "ticker": mk, "target_name": "코스피" if mk == "KOSPI" else "코스닥"}
    if re.fullmatch(r"[0-9A-Z]{6}", tk) and tk[0].isdigit():
        try:   # AI 종목코드 오류(국내 픽 12.3%) — 이름으로 다시 맞춘다
            from db import _resolve_kr_ticker
            tk = _resolve_kr_ticker(name, tk) or tk
        except Exception:
            pass
        return {"who": who, "direction": direction, "within_days": days,
                "target_kind": "stock", "ticker": tk, "target_name": name}
    return None


def _steps(chain: dict) -> list:
    out = []
    for s in (chain or {}).get("steps") or []:
        if isinstance(s, dict) and (s.get("actor") or s.get("action")):
            out.append({k: str(s.get(k) or "").strip() for k in ("actor", "bind", "action")})
    return out[:5]


def record(issues: list, now: datetime | None = None) -> int:
    """딥다이브 이슈들의 actor_chain을 저장. 이월 이슈는 부르지 말 것(같은 예측 중복)."""
    now = now or datetime.now()
    rows = []
    for it in issues or []:
        chain = ((it or {}).get("deep_analysis") or {}).get("actor_chain")
        if not isinstance(chain, dict):
            continue
        ck, steps = _parse_check(chain), _steps(chain)
        if not ck or len(steps) < 2:
            continue
        rows.append((str(it.get("title") or ""), steps, ck))
    if not rows:
        return 0
    start = _start_date(now)
    conn = _conn(); cur = conn.cursor()
    n = 0
    try:
        _ensure(cur)
        for title, steps, ck in rows:
            dup = cur.execute(
                "SELECT 1 FROM actor_chains WHERE start_date=? AND ticker=? AND who=? AND direction=?",
                (start, ck["ticker"], ck["who"], ck["direction"])).fetchone()
            if dup:
                continue
            prior = _prior_net(ck, start, cur)
            sign = -1 if ck["direction"] == "순매도" else 1
            cont = None if prior is None else int(prior * sign > 0)
            cur.execute("""INSERT INTO actor_chains (created_at, start_date, issue_title, steps, who,
                target_kind, ticker, target_name, direction, within_days, prior_net, continuation)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (now.strftime("%Y-%m-%d %H:%M:%S"), start, title, json.dumps(steps, ensure_ascii=False),
                 ck["who"], ck["target_kind"], ck["ticker"], ck["target_name"], ck["direction"],
                 ck["within_days"], prior, cont))
            n += 1
        conn.commit()
    finally:
        conn.close()
    return n


# ── 2. 수급 데이터 ──────────────────────────────────────────────────────────

def _to_num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").replace("+", ""))
    except (TypeError, ValueError):
        return None


def collect_market_daily() -> int:
    """코스피·코스닥 투자자별 순매수(억원) 당일 값을 저장. 같은 날은 최신 값으로 덮어쓴다."""
    import requests
    conn = _conn(); cur = conn.cursor()
    n = 0
    try:
        _ensure(cur)
        for mk in ("KOSPI", "KOSDAQ"):
            j = requests.get(f"https://m.stock.naver.com/api/index/{mk}/trend", headers=_UA, timeout=8).json()
            bd = str(j.get("bizdate") or "")
            vals = [_to_num(j.get(k)) for k in ("foreignValue", "institutionalValue", "personalValue")]
            if len(bd) != 8 or not any(vals):
                continue   # 장 시작 전 0으로 비어 있는 값은 확정값으로 덮어쓰지 않는다
            cur.execute("INSERT OR REPLACE INTO market_investor_daily VALUES (?,?,?,?,?,?)",
                        (f"{bd[:4]}-{bd[4:6]}-{bd[6:]}", mk, _to_num(j.get("foreignValue")),
                         _to_num(j.get("institutionalValue")), _to_num(j.get("personalValue")),
                         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            n += 1
        conn.commit()
    finally:
        conn.close()
    return n


def _closed(date_str: str, now: datetime) -> bool:
    """그날 수급이 확정됐는가 — 오늘 값은 18시 이후만 쓴다."""
    today = now.strftime("%Y-%m-%d")
    return date_str < today or (date_str == today and now.hour >= 18)


def _series(ck: dict, cur, now: datetime) -> tuple[list, str]:
    """[(date, net)] 오래된 순 + 단위. 기관·개인을 추정치(네이버)로는 채점하지 않는다."""
    key = _WHO_KEY[ck["who"]]
    if ck["target_kind"] == "market":
        rows = cur.execute(f"SELECT trade_date, {key}_net FROM market_investor_daily WHERE market=? "
                           "ORDER BY trade_date", (ck["ticker"],)).fetchall()
        return [(r[0], r[1]) for r in rows if r[1] is not None and _closed(r[0], now)], "억원"
    from data_kr import get_kr_investor_trend
    t = get_kr_investor_trend(ck["ticker"]) or []
    if not isinstance(t, list):
        return [], "주"
    if any(r.get("_estimated") for r in t) and ck["who"] != "외국인":
        return [], "주"   # 네이버 추정은 외국인 보유율 변화만 — 기관·개인은 0으로 와서 채점 불가
    out = [(r["date"], r.get(key)) for r in t if r.get("date") and _closed(r["date"], now)]
    return sorted(out), "주"


def _prior_net(ck: dict, start: str, cur) -> float | None:
    try:
        s, _ = _series(ck, cur, datetime.now())
    except Exception:
        return None
    before = [v for d, v in s if d < start][-PRIOR_DAYS:]
    return sum(before) if len(before) >= 3 else None


# ── 3. 채점 ─────────────────────────────────────────────────────────────────

def grade(now: datetime | None = None) -> dict:
    now = now or datetime.now()
    conn = _conn(); cur = conn.cursor()
    done = {"적중": 0, "빗나감": 0, "채점불가": 0, "대기": 0}
    try:
        _ensure(cur)
        pend = cur.execute("SELECT * FROM actor_chains WHERE status='대기'").fetchall()
        for r in pend:
            ck = dict(r)
            try:
                s, unit = _series(ck, cur, now)
            except Exception as e:
                print(f"[actor chain] 수급 조회 실패 {ck['ticker']}: {e}")
                done["대기"] += 1
                continue
            win = [(d, v) for d, v in s if d >= ck["start_date"]][: ck["within_days"]]
            span = (now.date() - datetime.strptime(ck["start_date"], "%Y-%m-%d").date()).days
            if len(win) < ck["within_days"]:
                # 종목 API는 최근 10영업일만 준다 — 그 창을 지나면 영영 못 채운다
                if span > ck["within_days"] * 2 + 9:
                    cur.execute("UPDATE actor_chains SET status='채점불가', graded_at=?, note=? WHERE id=?",
                                (now.strftime("%Y-%m-%d %H:%M"), f"수급 {len(win)}/{ck['within_days']}일만 확보", ck["id"]))
                    done["채점불가"] += 1
                else:
                    done["대기"] += 1
                continue
            net = sum(v for _, v in win)
            hit = net < 0 if ck["direction"] == "순매도" else net > 0
            st = "적중" if hit else "빗나감"
            cur.execute("UPDATE actor_chains SET status=?, result_net=?, result_unit=?, graded_at=? WHERE id=?",
                        (st, net, unit, now.strftime("%Y-%m-%d %H:%M"), ck["id"]))
            done[st] += 1
        conn.commit()
    finally:
        conn.close()
    return done


# ── 4. 조회·보고 ────────────────────────────────────────────────────────────

def load(limit: int = 60) -> dict:
    conn = _conn(); cur = conn.cursor()
    try:
        _ensure(cur)
        rows = [dict(r) for r in cur.execute("SELECT * FROM actor_chains ORDER BY id DESC LIMIT ?", (limit,))]
        allr = [dict(r) for r in cur.execute("SELECT status, continuation FROM actor_chains")]
    finally:
        conn.close()
    for r in rows:
        r["steps"] = json.loads(r.get("steps") or "[]")

    def _rate(sub):
        g = [x for x in sub if x["status"] in ("적중", "빗나감")]
        h = sum(1 for x in g if x["status"] == "적중")
        return {"graded": len(g), "hit": h, "hit_rate": round(h / len(g) * 100, 1) if g else None}

    return {"chains": rows,
            "stats": {"all": _rate(allr),
                      "reversal": _rate([x for x in allr if x["continuation"] == 0]),
                      "continuation": _rate([x for x in allr if x["continuation"] == 1]),
                      "pending": sum(1 for x in allr if x["status"] == "대기"),
                      "total": len(allr)}}


def format_telegram(d: dict | None = None) -> str:
    d = d or load(20)
    st = d["stats"]
    if not st["total"]:
        return ""

    def f(x):
        return f"{x['hit_rate']}% ({x['hit']}/{x['graded']})" if x["graded"] else "채점 전"

    lines = ["<b>🧩 행위자 연쇄 예측</b>",
             f"전체 {f(st['all'])} · 대기 {st['pending']}건",
             f"전환 예측 {f(st['reversal'])} · 이미 하던 방향 연장 {f(st['continuation'])}",
             "<i>의미 있는 건 전환 예측 쪽 — 연장은 맞아도 당연한 경우가 많다</i>"]
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    for r in [x for x in d["chains"] if (x.get("graded_at") or "") >= week_ago][:5]:
        mark = "✅" if r["status"] == "적중" else "❌" if r["status"] == "빗나감" else "·"
        net = r.get("result_net")
        lines.append(f"{mark} {r['target_name']} {r['who']} {r['direction']} {r['within_days']}일"
                     + (f" → {net:+,.0f}{r.get('result_unit') or ''}" if net is not None else "")
                     + f" — {r['issue_title'][:30]}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    if "--collect" in sys.argv:
        print("market daily:", collect_market_daily())
    if "--grade" in sys.argv:
        print("grade:", grade())
    print(json.dumps(load(10)["stats"], ensure_ascii=False))
