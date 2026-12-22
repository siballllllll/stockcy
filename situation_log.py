"""상황 기록 — 종목이 등장·매수되는 순간의 공시·뉴스·사람들 분위기 스냅샷 (v3.233.0, VERIFY.md V35).

[왜] 이긴 쪽 공통점 리포트(winner_patterns.py)는 차트·역할·섹터까지만 본다. 첫 회 결과가
"조용할 때 산 건 이기고, 시끄러워진 뒤 따라 산 건 진다"였다 — 결국 사람들의 관심과 분위기를
재야 한다. 그런데 분위기는 **지나가면 다시 못 구한다**(토론방·뉴스 흐름은 그날 상태로 복원 불가).
그래서 학습 설계(2027-01-12)보다 먼저 기록부터 쌓는다.

기록 시점(source):
  scenario  — 시나리오 종목 등장(db.save_scenario_stocks 계열)
  shadow    — 섀도우 신규 매수(shadow_league._buy, 추매 제외)
  agent     — 메인 AI 에이전트 신규 매수(api/agent.py)
  autopsy   — 일일 승자 해부(+5%↑ 마감 뒤). ⚠️ 오른 **뒤**의 분위기라 전조가 아니다 — 분석 때 분리할 것.
같은 날 같은 종목은 한 번만 수집하고 source만 덧붙인다.

수집 항목(전부 무료, AI 호출 0):
  공시   — DART 공시 목록 최근 7일(국내만): 건수·유형(실적/수주·계약/증자·CB/자사주/지분변동/…)·제목
  뉴스   — 구글 뉴스 RSS: 24시간·72시간·7일 기사 수, 헤드라인 15개
  분위기 — 네이버 종토방(국내만, m.stock.naver.com front-api): 최근 글 최대 300개로
           · 관심량: 24시간 글 수, 시간당 글 수 vs 1~7일 전 시간당 글 수(평소 대비 배수)
           · 의견 갈림: 낙관/비관 키워드 글 수 — 주주 인증(isHolderVerified) 글과 비인증 글을 나눠서
           · 반응: 추천·비추천 평균
           · 원문 표본 40개(제목+본문 앞부분) — 키워드 채점은 거칠다. 나중에 AI로 다시 채점할 수 있게 원문을 남긴다.
  시장   — 그날 시장 판단(market_judgments.stance)

호출부를 기다리게 하지 않는다: enqueue()는 메모리 큐에 넣기만 하고, 백그라운드 스레드 하나가
자기 DB 연결로 천천히 처리한다(호출부 트랜잭션 안에서 쓰면 자기 락 데드락 — v3.156.0 전례).
SITUATION_LOG=0 으로 끈다.
"""
from __future__ import annotations

import json
import os
import queue
import re
import threading
import time
from datetime import datetime, timedelta

_Q: "queue.Queue[dict]" = queue.Queue(maxsize=1000)
_STARTED = False
_LOCK = threading.Lock()
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

_BULL = ("상한가", "가즈아", "간다", "갑니다", "오른다", "오를", "줍줍", "저점", "바닥", "반등", "호재",
         "대박", "돌파", "신고가", "불기둥", "홀딩", "존버", "추매", "풀매수", "떡상", "기대", "매집")
_BEAR = ("하한가", "손절", "폭락", "나락", "망했", "망함", "탈출", "물렸", "개미털기", "악재", "상폐",
         "떡락", "설거지", "끝났", "도망", "한강", "거품", "사기", "유증", "유상증자", "하락", "빠진다", "털린")

_DISC_TYPES = (
    ("실적", ("잠정)실적", "잠정실적", "매출액또는손익구조", "영업실적")),
    ("수주·계약", ("공급계약", "수주")),
    ("증자·CB", ("유상증자", "전환사채", "신주인수권", "교환사채")),
    ("자사주", ("자기주식",)),
    ("지분변동", ("최대주주", "대량보유", "임원ㆍ주요주주", "임원·주요주주")),
    ("무상·분할·합병", ("무상증자", "주식분할", "합병", "분할결정")),
    ("경고·제재", ("불성실", "관리종목", "투자주의", "투자경고", "거래정지", "소송", "감사의견")),
)


def _conn():
    from db import get_db_conn
    return get_db_conn()


def _ensure(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS situation_snapshots (
        snap_date TEXT, ticker TEXT, market TEXT, name TEXT,
        sources TEXT, captured_at TEXT, stance TEXT,
        disc_n7 INTEGER, disc_types TEXT, disc_titles TEXT,
        news_n24 INTEGER, news_n72 INTEGER, news_n7d INTEGER, news_titles TEXT,
        crowd_n24 INTEGER, crowd_rate_h REAL, crowd_base_rate_h REAL, crowd_ratio REAL,
        crowd_saturated INTEGER, crowd_holder_share REAL,
        crowd_bull INTEGER, crowd_bear INTEGER, crowd_holder_bull INTEGER, crowd_holder_bear INTEGER,
        crowd_reco_avg REAL, crowd_notreco_avg REAL, crowd_samples TEXT,
        errors TEXT,
        PRIMARY KEY (snap_date, ticker))""")


# ── 공개 진입점 ─────────────────────────────────────────────────────────────
def enqueue(source: str, ticker: str, name: str = "", market: str = "", ref: str = "") -> None:
    """기록 요청 — 즉시 반환. 실패해도 호출부에 영향 없음."""
    if os.getenv("SITUATION_LOG", "1") == "0" or not ticker:
        return
    try:
        tk = str(ticker).strip()
        _m = str(market or "").lower()
        mk = "kr" if (tk.isdigit() or _m in ("kr", "국내")) else ("us" if _m in ("us", "미국", "") else _m)
        if tk.isdigit():
            tk = tk.zfill(6)
        _Q.put_nowait({"source": source, "ticker": tk, "name": str(name or ""), "market": mk,
                       "ref": str(ref or "")[:80], "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        _start()
    except Exception:
        pass


def _start():
    global _STARTED
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True
    threading.Thread(target=_worker, daemon=True, name="situation-log").start()


def _worker():
    while True:
        item = _Q.get()
        try:
            _process(item)
        except Exception as e:
            print(f"[situation] {item.get('ticker')} 기록 실패: {e}")
        time.sleep(2.0)   # 외부 사이트 예의 — 시나리오 한 번에 60~80종목이 몰려도 구글 뉴스 429를 피한다


def _process(item: dict):
    day = item["at"][:10]
    src = {"src": item["source"], "at": item["at"][11:16], "ref": item["ref"]}
    conn = _conn(); cur = conn.cursor()
    try:
        _ensure(cur)
        row = cur.execute("SELECT sources FROM situation_snapshots WHERE snap_date=? AND ticker=?",
                          (day, item["ticker"])).fetchone()
        if row:   # 이미 수집됨 — 출처만 덧붙인다
            s = json.loads(row["sources"] or "[]")
            if not any(x.get("src") == src["src"] for x in s):
                s.append(src)
                cur.execute("UPDATE situation_snapshots SET sources=? WHERE snap_date=? AND ticker=?",
                            (json.dumps(s, ensure_ascii=False), day, item["ticker"]))
                conn.commit()
            return
    finally:
        conn.close()

    snap = collect(item["ticker"], item["name"], item["market"])
    conn = _conn(); cur = conn.cursor()
    try:
        _ensure(cur)
        cur.execute("""INSERT OR IGNORE INTO situation_snapshots
            (snap_date, ticker, market, name, sources, captured_at, stance,
             disc_n7, disc_types, disc_titles, news_n24, news_n72, news_n7d, news_titles,
             crowd_n24, crowd_rate_h, crowd_base_rate_h, crowd_ratio, crowd_saturated, crowd_holder_share,
             crowd_bull, crowd_bear, crowd_holder_bull, crowd_holder_bear,
             crowd_reco_avg, crowd_notreco_avg, crowd_samples, errors)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (day, item["ticker"], item["market"], item["name"], json.dumps([src], ensure_ascii=False),
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"), _stance(cur, day, item["market"]),
             snap.get("disc_n7"), _j(snap.get("disc_types")), _j(snap.get("disc_titles")),
             snap.get("news_n24"), snap.get("news_n72"), snap.get("news_n7d"), _j(snap.get("news_titles")),
             snap.get("crowd_n24"), snap.get("crowd_rate_h"), snap.get("crowd_base_rate_h"),
             snap.get("crowd_ratio"), snap.get("crowd_saturated"), snap.get("crowd_holder_share"),
             snap.get("crowd_bull"), snap.get("crowd_bear"), snap.get("crowd_holder_bull"),
             snap.get("crowd_holder_bear"), snap.get("crowd_reco_avg"), snap.get("crowd_notreco_avg"),
             _j(snap.get("crowd_samples")), _j(snap.get("errors") or None)))
        conn.commit()
    finally:
        conn.close()


def _j(v):
    return None if v is None else json.dumps(v, ensure_ascii=False)


def _stance(cur, day: str, mk: str):
    try:
        r = cur.execute("SELECT stance FROM market_judgments WHERE judge_date=? AND market=?",
                        (day, "kr" if mk == "kr" else "us")).fetchone()
        return r["stance"] if r else None
    except Exception:
        return None


# ── 수집 ────────────────────────────────────────────────────────────────────
def collect(ticker: str, name: str, market: str) -> dict:
    out: dict = {"errors": []}
    for fn in ((_disclosures,) if market == "kr" else ()) + (_news,) + ((_crowd,) if market == "kr" else ()):
        try:
            out.update(fn(ticker, name, market))
        except Exception as e:
            out["errors"].append(f"{fn.__name__}: {str(e)[:120]}")
    return out


def _disclosures(ticker: str, name: str, market: str = "kr") -> dict:
    import requests
    import dart
    key = dart._dart_key()
    if not key:
        return {}
    cc = dart.get_corp_code(ticker)
    if not cc:
        return {"disc_n7": None}
    end = datetime.now()
    r = requests.get("https://opendart.fss.or.kr/api/list.json", timeout=8, params={
        "crtfc_key": key, "corp_code": cc, "page_count": 30,
        "bgn_de": (end - timedelta(days=7)).strftime("%Y%m%d"), "end_de": end.strftime("%Y%m%d")}).json()
    items = (r.get("list") or []) if r.get("status") == "000" else []   # 013 = 해당 기간 공시 없음
    titles = [f"{x.get('rcept_dt')} {str(x.get('report_nm') or '').strip()}" for x in items]
    types = sorted({lab for lab, kws in _DISC_TYPES for t in titles if any(k in t for k in kws)})
    return {"disc_n7": len(items), "disc_types": types, "disc_titles": titles[:15]}


def _news(ticker: str, name: str, market: str = "") -> dict:
    import requests
    import urllib.parse
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    # 국내 판정은 market으로 — 신형 KRX 코드는 영문이 섞인다(0015S0 등). 숫자 여부로 가르면 영문 검색이 나간다.
    if market == "kr" or ticker.isdigit():
        q, loc = f'"{name or ticker}"', "hl=ko&gl=KR&ceid=KR:ko"
    else:
        q, loc = f'"{ticker}" stock', "hl=en&gl=US&ceid=US:en"
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}+when:7d&{loc}"
    resp = requests.get(url, headers=_UA, timeout=8)
    if resp.status_code == 429:   # 구글 뉴스 요청 한도 — 한 번 물러섰다 다시
        time.sleep(30)
        resp = requests.get(url, headers=_UA, timeout=8)
    resp.raise_for_status()
    now = datetime.now().astimezone()
    arts = []
    for it in ET.fromstring(resp.content).findall(".//item"):
        try:
            ts = parsedate_to_datetime(it.findtext("pubDate"))
        except Exception:
            continue
        arts.append((ts, (it.findtext("title") or "").strip()))
    arts.sort(key=lambda x: x[0], reverse=True)
    age_h = lambda ts: (now - ts).total_seconds() / 3600
    return {"news_n24": sum(1 for ts, _ in arts if age_h(ts) <= 24),
            "news_n72": sum(1 for ts, _ in arts if age_h(ts) <= 72),
            "news_n7d": sum(1 for ts, _ in arts if age_h(ts) <= 168),
            "news_titles": [f"{ts.strftime('%m-%d %H:%M')} {t}" for ts, t in arts[:15]]}


def _strip(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def _tone(text: str) -> int:
    b = sum(1 for k in _BULL if k in text)
    s = sum(1 for k in _BEAR if k in text)
    return 1 if b > s else (-1 if s > b else 0)


def _crowd(ticker: str, name: str, market: str = "kr") -> dict:
    import requests
    posts, offset = [], None
    for _ in range(3):   # 최대 300개
        params = {"discussionType": "domesticStock", "itemCode": ticker, "pageSize": 100}
        if offset:
            params["offset"] = offset
        try:
            r = requests.get("https://m.stock.naver.com/front-api/discussion/list",
                             params=params, headers=_UA, timeout=8).json()
        except requests.exceptions.ConnectionError:   # 장 초반 네이버 연결 끊김 — 한 번 물러섰다 다시
            time.sleep(20)
            r = requests.get("https://m.stock.naver.com/front-api/discussion/list",
                             params=params, headers=_UA, timeout=8).json()
        res = r.get("result") or {}
        batch = res.get("posts") or []
        posts += batch
        offset = res.get("lastOffset")
        if len(batch) < 100 or not offset:
            break
        try:   # 7일을 넘었으면 더 받을 필요 없다
            if datetime.fromisoformat(batch[-1]["writtenAt"]) < datetime.now() - timedelta(days=7):
                break
        except Exception:
            break
    now = datetime.now()
    rows = []
    for p in posts:
        try:
            ts = datetime.fromisoformat(str(p.get("writtenAt"))[:19])
        except Exception:
            continue
        text = f"{p.get('title') or ''} {_strip(p.get('contentSwReplacedButImg') or '')}"
        rows.append({"h": (now - ts).total_seconds() / 3600, "holder": bool(p.get("isHolderVerified")),
                     "tone": _tone(text), "reco": int(p.get("recommendCount") or 0),
                     "noreco": int(p.get("notRecommendCount") or 0), "text": text[:160],
                     "at": ts.strftime("%m-%d %H:%M")})
    if not rows:
        return {"crowd_n24": 0}
    last24 = [x for x in rows if x["h"] <= 24]
    oldest_h = max(x["h"] for x in rows)
    saturated = 1 if (len(posts) >= 300 and oldest_h <= 24) else 0
    # 관심량: 시간당 글 수. 300개가 24시간 안에 다 들어오면(대형주) 받은 구간의 속도로 잰다.
    rate = (len(rows) / max(oldest_h, 0.5)) if saturated else (len(last24) / 24.0)
    base = [x for x in rows if 24 < x["h"] <= 168]
    base_span = (min(oldest_h, 168) - 24) if oldest_h > 24 else 0
    base_rate = (len(base) / base_span) if base_span >= 12 else None
    hold = [x for x in last24 if x["holder"]]
    pool = last24 or rows[:50]
    return {
        "crowd_n24": len(last24),
        "crowd_rate_h": round(rate, 2),
        "crowd_base_rate_h": round(base_rate, 2) if base_rate is not None else None,
        "crowd_ratio": round(rate / base_rate, 2) if base_rate else None,
        "crowd_saturated": saturated,
        "crowd_holder_share": round(len(hold) / len(last24), 2) if last24 else None,
        "crowd_bull": sum(1 for x in last24 if x["tone"] > 0),
        "crowd_bear": sum(1 for x in last24 if x["tone"] < 0),
        "crowd_holder_bull": sum(1 for x in hold if x["tone"] > 0),
        "crowd_holder_bear": sum(1 for x in hold if x["tone"] < 0),
        "crowd_reco_avg": round(sum(x["reco"] for x in pool) / len(pool), 2),
        "crowd_notreco_avg": round(sum(x["noreco"] for x in pool) / len(pool), 2),
        "crowd_samples": [{"at": x["at"], "holder": x["holder"], "t": x["text"]} for x in pool[:40]],
    }


if __name__ == "__main__":
    import sys
    tk = sys.argv[1] if len(sys.argv) > 1 else "010140"
    nm = sys.argv[2] if len(sys.argv) > 2 else "삼성중공업"
    s = collect(tk, nm, "kr" if tk.isdigit() else "us")
    s.pop("crowd_samples", None)
    print(json.dumps(s, ensure_ascii=False, indent=1))
