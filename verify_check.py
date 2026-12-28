"""verify_check.py — 밀린 검증 항목 현황판.

VERIFY.md에 적어둔 "나중에 확인하기로 한 것들"을 실제 DB/설정에 대고 점검한다.
사람이 날짜를 기억할 필요가 없도록, 이 스크립트 하나가 "지금 뭘 볼 때인지"를 알려준다.

    venv/Scripts/python verify_check.py

각 항목은 (상태, 근거 수치, 다음 행동)을 출력한다. 상태 기호:
    [DUE]     기한이 됐고 판정 가능 — 지금 확인할 것
    [READY]   기한 전이지만 조건을 이미 충족 — 앞당겨 판정 가능
    [WAIT]    기한 전이고 표본도 부족 — 그대로 두면 됨
    [BLOCKED] 기한이 와도 판정 불가 — 선행 수정이 필요
    [DONE]    해결 확인됨 — VERIFY.md에서 지워도 됨
"""
import os
import sqlite3
import sys
from datetime import date, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DB_PATH") or os.path.join(BASE, "db.sqlite3")
TODAY = date.today()

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def _one(cur, sql, params=()):
    try:
        r = cur.execute(sql, params).fetchone()
        return tuple(r) if r else ()
    except Exception as e:
        return ("ERR", str(e)[:60])


def _days_to(due: str) -> int:
    return (datetime.strptime(due, "%Y-%m-%d").date() - TODAY).days


def _hdr(item_id, title, due=None):
    when = "" if not due else (
        f"  (기한 {due}, {'D-' + str(_days_to(due)) if _days_to(due) >= 0 else 'D+' + str(-_days_to(due))})")
    return f"\n{'─' * 74}\n{item_id}. {title}{when}"


def main():
    if not os.path.exists(DB):
        print(f"DB를 찾을 수 없습니다: {DB}")
        return 1
    c = _conn()
    cur = c.cursor()
    out = []

    print(f"검증 현황판 — {TODAY}   (원장: VERIFY.md)")

    # ── V1. AI 종목분석 신뢰도 (v3.138.0/1) ─────────────────────────────────
    print(_hdr("V1", "AI 종목분석 신뢰도 — 근거 팩·변동폭 앵커 도입 효과", "2026-09-25"))
    n_hist = _one(cur, "SELECT COUNT(*) FROM analysis_history")
    n_new = _one(cur, "SELECT COUNT(*) FROM analysis_history WHERE analysis_time >= '2026-09-04'")
    cols = [r[1] for r in cur.execute("PRAGMA table_info(analysis_history)")]
    has_outcome = "d7_return" in cols
    print(f"   analysis_history 총 {n_hist[0]}건 (v3.138 이후 {n_new[0]}건)")
    if not has_outcome:
        print("   [BLOCKED] 사후 수익률 컬럼이 없다 — db.init_local_db()가 안 돌았을 수 있음.")
    else:
        try:
            from ai_engine import analysis_hit_rate
            hr = analysis_hit_rate()
        except Exception as e:
            hr = {"n": 0, "error": str(e)[:60]}
        print(f"   결과 측정 완료 {hr.get('n', 0)}건 / 방향 판정 가능 {hr.get('judged', 0)}건")
        if hr.get("judged"):
            print(f"   방향 적중률 {hr['hit_rate_pct']}%  (적중 {hr['hit']} / 빗나감 {hr['miss']})")
            print(f"   예측폭 평균오차 {hr['mean_abs_error_pct']}%p · 변동폭 절단 발생 {hr['clamped_rate_pct']}%")
        if (hr.get("judged") or 0) < 20:
            print(f"   [WAIT] 방향 판정 표본 {hr.get('judged', 0)}건 — 20건 이상 쌓이면 판정.")
            print("          표본은 종목분석을 실행할수록 늘어난다(분석 1회 = 이력 1건).")
        elif (hr.get("hit_rate_pct") or 0) >= 55:
            print("   [DUE] 표본 충족, 기준 통과 — 개선이 실제로 먹혔다고 판단할 근거가 됨.")
        else:
            print("   [DUE] 표본 충족, 기준 미달 — 프롬프트/주입 데이터를 다시 손볼 것.")
    print("   통과 기준: 방향 판정 20건+ AND 단기 전망 방향 적중률 55%+")

    # ── V2. 자체 ML 복귀 게이트 ─────────────────────────────────────────────
    print(_hdr("V2", "자체 ML 판단 반영 복귀 여부 — 실전 AUC 재측정", "2026-09-24"))
    pairs = _one(cur, "SELECT COUNT(*) FROM ml_training_samples WHERE pred_d7 IS NOT NULL AND label IS NOT NULL")
    fresh = _one(cur, "SELECT COUNT(*) FROM ml_training_samples "
                      "WHERE pred_d7 IS NOT NULL AND label IS NOT NULL AND decided_at >= '2026-09-03'")
    print(f"   예측-실측 쌍 {pairs[0]}건 (09-03 재학습 이후 신규 {fresh[0]}건)")
    print("   09-03 측정치: 실전 AUC d7 0.524 / d3 0.447 → 복귀 기준 미달로 ML_DECISIONS=0 유지 중")
    if fresh[0] < 40:
        print(f"   [WAIT] 재학습 이후 신규 표본 {fresh[0]}건 — AUC 재측정에는 40건 이상 권장.")
    else:
        print("   [DUE] 신규 표본 충족 — 재학습 이후 구간만으로 AUC를 다시 계산할 것.")
    print("   통과 기준: 신규 구간 실전 AUC 0.60+ → 판단 반영 4곳 복귀.")
    print("   ⚠️ CV(교차검증) 점수로 판정 금지 — 0.705는 학습셋 점수이지 실전 성능이 아님.")

    # ── V3. 섀도우 리그 승자 이식 ───────────────────────────────────────────
    print(_hdr("V3", "섀도우 리그 — 이기는 매매형태를 메인에 이식할지"))
    rows = list(cur.execute(
        """SELECT owner, COUNT(*) n, ROUND(AVG(profit_pct), 2) avg_pct,
                  ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END) / COUNT(*), 1) win
           FROM trade_history WHERE trade_source = '섀도우'
           GROUP BY owner ORDER BY avg_pct DESC"""))
    total = sum(r["n"] for r in rows)
    print(f"   섀도우 실현 {total}건")
    for r in rows:
        print(f"     {r['owner']:<10} {r['n']:>3}건  평균 {r['avg_pct']:+6.2f}%  승률 {r['win']:>5.1f}%")
    # 1차 판정(09-04)에서 C만 유의 → v3.141.0에 국내 OR 경로로 이식. 이제 국내 C 표본만 본다.
    kr_c = _one(cur, """SELECT COUNT(*), ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END)
                               / COUNT(*), 1)
                        FROM trade_history
                        WHERE trade_source = '섀도우' AND owner = 'SHADOW_C'
                          AND ticker GLOB '[0-9]*'""")
    n_c, w_c = (kr_c + (0, 0))[:2]
    print(f"   → 이식된 C(국내): {n_c}건 승률 {w_c}%  [1차 판정 시 24건 70.8%, 대조군 28.6%, p=0.0024]")
    if (n_c or 0) < 50:
        print(f"   [WAIT] 재판정 기준선 n=50까지 {50 - (n_c or 0)}건 남음. 그대로 두면 됨.")
    elif (w_c or 0) >= 60:
        print("   [DUE] n=50 도달, 승률 60%+ 유지 — 하드 게이트 승격 검토.")
    elif (w_c or 0) < 45:
        print("   [DUE] n=50 도달, 승률 45% 미만 — OR 경로(AGENT_ISSUE_ZONE_GATE=0) 회수 검토.")
    else:
        print("   [DUE] n=50 도달, 승률 45~60% — 현행 유지하며 계속 관찰.")
    print("   이식 위치: ai_engine.issue_zone_signal() / api/agent.py 매수 게이트 OR 경로")
    print("   ⚠️ 조건식은 shadow_league._wants_buy의 SHADOW_C와 동일하게 유지할 것.")

    # ── V4. 수급 스냅샷 스케줄러 ────────────────────────────────────────────
    print(_hdr("V4", "수급 스냅샷 캐치업 수정(v3.107.1) 실적재 확인"))
    snap = _one(cur, "SELECT COUNT(*), MAX(snapshot_date) FROM frgn_inst_snapshots")
    print(f"   frgn_inst_snapshots {snap[0]}행, 최신 {snap[1]}")
    if snap[0] and snap[1] and (TODAY - datetime.strptime(snap[1], "%Y-%m-%d").date()).days <= 5:
        print("   [DONE] 정상 적재 중 — 세력 이상급증 감지(v3.107.0)의 전제 충족. 원장에서 지워도 됨.")
    else:
        print("   [DUE] 최신 적재가 5일 이상 밀렸다 — 스케줄러 재확인 필요.")

    # ── V5. 토스 Open API 접속 ──────────────────────────────────────────────
    print(_hdr("V5", "토스 Open API 접속 — 전용 IP로 해결됨(2026-09-11)"))
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(BASE, ".env"))
        import toss_api
        ok = bool(toss_api.get_token())
        print(f"   토큰 발급: {'성공' if ok else '실패'}")
        if ok:
            print("   [DONE] 호가창·최근체결·장운영 표시 정상.")
        # 429(요청 한도 초과) 추이 — v3.180.0의 5분 캐시가 실제로 줄였는지 본다.
        # 막혀도 폴백이 받아주므로 화면은 멀쩡하다. 그래서 여기서 세지 않으면 아무도 모른다.
        try:
            import collections as _c
            import re as _re
            _log = os.path.join(BASE, "backend.log")
            _by_day = _c.Counter()
            _kind = _c.Counter()
            _day = ""
            with open(_log, encoding="utf-8", errors="replace") as _f:
                for _ln in _f:
                    _m = _re.match(r"^(\d{4}-\d{2}-\d{2}) ", _ln)
                    if _m:
                        _day = _m.group(1)
                    if "[toss]" in _ln and "HTTP 429" in _ln:
                        _by_day[_day] += 1
                        _k = _re.search(r"\[toss\] ([^\s]+(?: 조회)?) 실패", _ln)
                        if _k:
                            _kind[_k.group(1)] += 1
            if _by_day:
                _recent = sorted(_by_day.items())[-4:]
                print("   429(요청 한도 초과) 최근: "
                      + " / ".join(f"{d[5:]} {n}건" for d, n in _recent))
                if _kind:
                    print("      주 발생처: "
                          + ", ".join(f"{k} {v}건" for k, v in _kind.most_common(2)))
                _latest = _recent[-1][1]
                if _latest >= 20:
                    print("      [주의] 하루 20건 이상 — 캐시 TTL이 아니라 호출부 개수를 볼 것.")
                    print("             폴백으로 화면은 멀쩡하지만 종목마다 소스가 갈린다")
                    print("             (2026-09-08 손절 5건 사고와 같은 조건).")
            else:
                print("   429(요청 한도 초과) 기록 없음 — 정상.")
        except FileNotFoundError:
            pass
        except Exception as _e:
            print(f"   429 집계 실패: {str(_e)[:60]}")

        if not ok:
            # 2026-09-11: VPN 전용(고정) IP 89.187.161.5(일본)을 등록해 해결했다.
            # 공용 출구 IP 시절의 "등록하지 말라"는 처방은 전용 IP에는 해당되지 않는다.
            print("   [정보] 전용 IP가 바뀌었거나 해지됐을 가능성이 높다.")
            print("          venv/Scripts/python scratch/toss_check.py 를 돌릴 것 —")
            print("          현재 출구 IP를 찍어주고 등록 문제/국가 차단/키 문제를 갈라준다.")
            print("          이 상태에서는 개장일에도 '오늘 휴장'으로 잘못 표시된다(UI 미해결 과제).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V7. ML 학습에 종목분석 소스 편입 여부 ───────────────────────────────
    print(_hdr("V7", "ML 학습에 종목분석 소스(stock_analysis)를 편입할지"))
    sa = _one(cur, "SELECT COUNT(*), SUM(d7_return IS NOT NULL) FROM ml_training_samples "
                   "WHERE source = 'stock_analysis'")
    n_sa, lab = (sa + (0, 0))[:2]
    print(f"   적재 {n_sa or 0}건 (결과 라벨 채워진 것 {lab or 0}건)")
    try:
        from ml_model import EXCLUDED_SOURCES
        print(f"   학습 제외 목록: {EXCLUDED_SOURCES}")
    except Exception:
        pass
    if (lab or 0) < 40:
        print(f"   [WAIT] 라벨 {lab or 0}건 — 40건 이상 쌓이면 이 소스 단독 AUC를 측정할 것.")
        print("          그때까지는 제외 상태 유지(학습 오염 없음). 적재는 계속된다.")
    else:
        print("   [DUE] 표본 충족 — stock_analysis만으로 d7 AUC를 계산할 것.")
    print("   통과 기준: 이 소스 단독 AUC 0.55+ → EXCLUDED_SOURCES에서 제거해 학습 편입.")
    print("   ⚠️ scenario 전례(예측력 0인 채 학습셋 67% 점유 → 실전 AUC 0.524) 반복 금지.")

    # ── V8. ML 학습에 스캔 후보 전체 편입 여부 ──────────────────────────────
    print(_hdr("V8", "ML 학습에 스캔 후보 전체(scan)를 편입할지"))
    sc = _one(cur, "SELECT COUNT(*), SUM(d7_return IS NOT NULL) FROM ml_training_samples "
                   "WHERE source = 'scan'")
    n_sc, lab_sc = (sc + (0, 0))[:2]
    base = _one(cur, "SELECT SUM(d7_return IS NOT NULL) FROM ml_training_samples "
                     "WHERE source = 'pattern'")
    print(f"   적재 {n_sc or 0}건 (결과 라벨 {lab_sc or 0}건)  ↔  현행 학습셋 pattern 라벨 {base[0] or 0}건")
    if (lab_sc or 0) < 200:
        print(f"   [WAIT] 라벨 {lab_sc or 0}건 — 200건 이상에서 판정(하루 30~40건이면 약 2~3주).")
        print("          그때까지 제외 상태 유지. 적재만 계속되고 학습 오염은 없다.")
    else:
        print("   [DUE] 표본 충족 — pattern 단독 AUC vs (pattern+scan) 합본 AUC를 비교할 것.")
    print("   통과 기준: 합본 AUC가 pattern 단독 대비 +0.03 이상 개선 → 편입.")
    print("   ⚠️ 유니버스가 거래대금·등락률 상위라 '시장 전체'가 아님. 볼륨이 커서 편입 시")
    print("      pattern이 묻힐 수 있고, 매일 재스캔되는 종목은 자기상관이 있다.")

    # ── V10. 촉매 모멘텀(섀도우 G·H) ────────────────────────────────────────
    print(_hdr("V10", "촉매 모멘텀(섀도우 G·H) — 사용자 실제 패턴의 전향 검증"))
    gh = list(cur.execute(
        """SELECT owner, COUNT(*) n, ROUND(AVG(profit_pct), 2) avg_pct,
                  ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END) / COUNT(*), 1) win
           FROM trade_history WHERE owner IN ('SHADOW_G','SHADOW_H')
           GROUP BY owner"""))
    e = _one(cur, """SELECT COUNT(*), ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END)
                            / COUNT(*), 1)
                     FROM trade_history WHERE owner = 'SHADOW_E'""")
    # 보유(미실현)도 같이 보여준다 — 실현 0건이어도 진입이 나오고 있는지가 먼저 관측 대상이다.
    openpos = list(cur.execute(
        """SELECT owner,
                  SUM(CASE WHEN ticker GLOB '[0-9]*' THEN 1 ELSE 0 END) kr,
                  SUM(CASE WHEN ticker GLOB '[0-9]*' THEN 0 ELSE 1 END) us
           FROM portfolio WHERE owner IN ('SHADOW_G','SHADOW_H') GROUP BY owner"""))
    for r in openpos:
        print(f"     {r['owner']} 보유 중: 국내 {r['kr']}종목 / 미국 {r['us']}종목")
    if not gh:
        if openpos:
            print("   진입은 나오고 있다(위 보유). 실현은 청산일이 지나야 잡힌다"
                  " — G는 4일, H는 10일.")
            print("   [WAIT] 실현 0건 — 표본이 쌓이는 중.")
        else:
            print("   아직 매수도 실현도 0건 — 진입 조건이 엄격하다(촉매 강도 '강'만 통과).")
            print("   [WAIT] 며칠째 매수가 0이면 조건이 과한지 점검할 것(모멘텀 대역 또는 강도 기준).")
    else:
        for r in gh:
            print(f"     {r['owner']:<10} {r['n']:>3}건  평균 {r['avg_pct']:+6.2f}%  승률 {r['win']:>5.1f}%"
                  f"  (청산 {'3거래일' if r['owner'] == 'SHADOW_G' else '7거래일'})")
        print(f"     대조군 E   {e[0]:>3}건  승률 {e[1]}%")
        tot = sum(r["n"] for r in gh)
        if tot < 30:
            print(f"   [WAIT] 합계 {tot}건 — 30건에서 판정.")
        else:
            print("   [DUE] 표본 충족 — G vs E(전략 유효성), G vs H(청산 속도), H vs A·C(진입 우열)")
            print("         세 갈래로 분해해 판정할 것.")
    # 시장별 분해 — 이 가설의 출처가 국내 데이터라 합쳐서 판정하면 안 된다.
    mk = list(cur.execute(
        """SELECT CASE WHEN ticker GLOB '[0-9]*' THEN '국내' ELSE '미국' END m,
                  COUNT(*) n,
                  ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END) / COUNT(*), 1) w
           FROM trade_history WHERE owner IN ('SHADOW_G','SHADOW_H') GROUP BY m"""))
    if mk:
        print("   시장별: " + " / ".join(f"{r['m']} {r['n']}건 승률 {r['w']}%" for r in mk))
    print("   통과 기준: 실현 30건+ 에서 랜덤 대조군(E) 대비 승률 유의(p<0.05).")
    print("   ⚠️ 시장을 갈라서 판정할 것. 이 가설의 출처는 국내 데이터다 —")
    print("      섀도우 C도 국내 70.8%(p=0.0024) / 미국 47.1%(p=0.774)로 갈렸고, 리딩방 25건은 전부 국내.")
    print("      미국 표본만 쌓이면 V10은 다른 질문에 답하게 된다(국내 30건이 본 판정).")
    print("   ⚠️ G/H는 진입이 동일하고 청산만 다른 쌍이다 — H를 지우면 청산 효과를 못 잰다.")

    # ── V11. AI 비용 감시 (2026-09-11 판정 완료 → 상시 감시기로 전환) ──────
    print(_hdr("V11", "AI 비용 — 월 1만원 문턱 감시"))
    # 09-04 측정치는 작업일(벤치마크·테스트)이 섞여 부풀려져 있었다. 09-07(월)부터 다시 센다.
    # 수동 스크립트 실행분(source=<module>)은 평상시 비용이 아니므로 제외.
    import collections as _col
    import json as _json
    CLEAN_FROM = "2026-09-07"
    RATE = 1450  # 원/달러 (대략)
    log = os.path.join(BASE, "data_csv", "ai_usage.jsonl")
    daily = _col.defaultdict(lambda: _col.defaultdict(float))
    by_src = _col.Counter()
    calls = _col.Counter()
    try:
        with open(log, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = _json.loads(line)
                except Exception:
                    continue
                d = str(r.get("ts", ""))[:10]
                if d < CLEAN_FROM or r.get("source") == "<module>":
                    continue
                _c = float(r.get("cost_usd") or 0)
                daily[d][r.get("provider", "?")] += _c
                by_src[(r.get("provider", "?"), r.get("source") or "?")] += _c
                calls[d] += 1
    except FileNotFoundError:
        print(f"   로그 없음: {log}")
        daily = {}
    active = sorted(d for d in daily if calls[d] >= 50)   # 주말·휴장일 제외
    print(f"   기준: {CLEAN_FROM} 이후, 호출 50건 이상인 날만 (수동 실행분 제외)")
    print(f"   집계된 영업일 {len(active)}일")
    if active:
        for d in active[-7:]:
            o = daily[d].get("openai", 0) * RATE
            g = daily[d].get("gemini", 0) * RATE
            print(f"     {d}  OpenAI {o:>5,.0f}원  Gemini {g:>5,.0f}원  합계 {o + g:>5,.0f}원  ({calls[d]}회)")
        ao = sum(daily[d].get("openai", 0) for d in active) / len(active) * RATE
        ag = sum(daily[d].get("gemini", 0) for d in active) / len(active) * RATE
        print(f"   일평균  OpenAI {ao:,.0f}원 / Gemini {ag:,.0f}원 / 합계 {ao + ag:,.0f}원")
        print(f"   월 환산(영업일 22일)  OpenAI {ao * 22:,.0f}원 / Gemini {ag * 22:,.0f}원 "
              f"/ 합계 {(ao + ag) * 22:,.0f}원")
    month = ((ao + ag) * 22) if active else 0
    if active:
        tot = sum(by_src.values()) or 1e-9
        top = by_src.most_common(5)
        print("   비용 상위 출처")
        for (prov, src), usd in top:
            print(f"     {prov:<7} {src:<30} {usd * RATE:>6,.0f}원  {usd / tot * 100:>4.1f}%")
    if len(active) < 5:
        print(f"   [WAIT] 영업일 {len(active)}일 — 5일 이상 쌓이면 판정.")
    elif month > 10000:
        print(f"   [DUE] 월 환산 {month:,.0f}원 — 1만원 문턱을 넘었다. 위 상위 출처부터 줄일 것.")
        print("         실측상 비용의 9할은 Gemini 시나리오·리서치 계열이다. 자율매매 스캔")
        print("         (OpenAI, 호출 55%)은 호출만 많고 비용 비중은 1할 미만이라 여기가 아니다.")
    else:
        print(f"   [DONE] 월 환산 {month:,.0f}원 — 1만원 문턱 아래. 넘으면 다시 알림이 뜬다.")
        print("          2026-09-11 판정: 일평균 442원 / 월 9,731원. 비용의 91%가 Gemini이고")
        print("          그중 시나리오(analyze_custom_issue·_deep_dive_issue) 44% + 리서치")
        print("          워처 22%가 본체다. 자율매매 스캔은 호출의 55%인데 비용은 9%뿐 —")
        print("          ⚠️ 원장에 적어뒀던 'INTERVAL_SECONDS를 줄여라'는 틀린 처방이었다.")

    # ── V14. 교차검증이 정말 승률을 올리는가 ────────────────────────────────
    print(_hdr("V14", "교차검증(컨플루언스) — 겹친 픽이 대조군보다 나은가"))
    try:
        from db import confluence_hit_rate
        perf = confluence_hit_rate()
        rows = [g for g in perf.get("groups", []) if g.get("n")]
        if not rows:
            print("   [WAIT] 원장이 비어 있다 — 일일 작업이 한 번 돌면 쌓인다.")
        else:
            for g in rows:
                d7 = g.get("d7") or {}
                d3 = g.get("d3") or {}
                base = d7 if d7.get("n") else d3
                tag = "d7" if d7.get("n") else "d3"
                if base.get("n"):
                    print(f"   {g['label']:<22} {tag} n={base['n']:<3} 승률 {base['win_pct']:>5.1f}%  "
                          f"중앙 {base['median_pct']:+.2f}%   ({g.get('period') or ''})")
                else:
                    print(f"   {g['label']:<22} 적재 {g['n']}건 — 아직 사후 수익률 없음")
            n7 = max((g.get("d7") or {}).get("n", 0) for g in rows)
            if n7 < 20:
                print(f"   [WAIT] d7 표본 {n7}건 — 20건 이상에서 판정. 그전 숫자는 우연과 구분되지 않는다.")
            else:
                cf = next((g for g in rows if g["label"].startswith("교차검증 ×2")), None)
                ctl = next((g for g in rows if g["label"].startswith("대조군")), None)
                if cf and ctl and (cf.get("d7") or {}).get("n") and (ctl.get("d7") or {}).get("n"):
                    better = cf["d7"]["win_pct"] > ctl["d7"]["win_pct"]
                    verdict = "가설 지지" if better else "가설 반증 — 화면 문구·가중치를 손볼 것"
                    print(f"   [DUE] 표본 충족 — 교차검증 {cf['d7']['win_pct']}% vs "
                          f"대조군 {ctl['d7']['win_pct']}% → {verdict}")
                else:
                    print("   [WAIT] 한쪽 그룹의 d7 표본이 비어 비교 불가.")
        print("   통과 기준: d7 20건+ 에서 교차검증(×2+) 승률이 대조군(단일 엔진 픽)보다 높을 것.")
        print("   ⚠️ 시나리오는 7일 400종목이 통과해 신호가 약하다 — 가중치 0.30은 잠정치.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V15. 타점 가격 앵커(v3.189.0)가 괴리를 줄였는가 ─────────────────────
    print(_hdr("V15", "AI 타점이 현재가 근처에서 나오는가 — 가격 앵커 도입 효과"))
    try:
        rows = list(cur.execute(
            """SELECT picked_at, ticker, name, price, entry
               FROM realtime_picks WHERE price > 0 AND entry > 0 ORDER BY picked_at"""))
        # 날짜가 아니라 **시각**으로 가른다 — 앵커를 넣은 당일 오전에도 픽이 있었고,
        # 날짜로 자르면 그 픽이 '도입 후'로 잡혀 판정이 오염된다.
        CUT = "2026-09-16 13:44:59"          # v3.189.0 배포 시각
        before = [r for r in rows if (r["picked_at"] or "") <  CUT]
        after  = [r for r in rows if (r["picked_at"] or "") >= CUT]

        def _bad(rs):
            return [r for r in rs if abs(r["entry"] - r["price"]) / r["price"] > 0.15]

        for label, rs in (("도입 전", before), ("도입 후", after)):
            if not rs:
                print(f"   {label}: 표본 0건")
                continue
            b = _bad(rs)
            print(f"   {label}: {len(rs)}건 중 괴리 15% 초과 {len(b)}건 "
                  f"({len(b) / len(rs) * 100:.0f}%)")
            for r in b:
                gap = (r["entry"] - r["price"]) / r["price"] * 100
                print(f"       {r['picked_at']} {r['name'][:12]}({r['ticker']}) "
                      f"현재가 {r['price']:,.0f} / 진입 {r['entry']:,.0f}  {gap:+.1f}%")

        if len(after) < 20:
            print(f"   [WAIT] 도입 후 표본 {len(after)}건 — 20건 이상에서 판정(픽 1회 = 최대 3건).")
        else:
            rate = len(_bad(after)) / len(after) * 100
            if rate <= 5:
                print(f"   [DONE] 괴리율 {rate:.0f}% — 앵커가 먹혔다. 원장에서 지워도 된다.")
            else:
                print(f"   [DUE] 괴리율 {rate:.0f}% — 프롬프트만으로는 부족하다. 서버에서 "
                      f"타점을 강제 보정하거나 픽을 탈락시킬지 결정할 것.")
        print("   통과 기준: 도입 후 20건+ 에서 괴리 15% 초과가 5% 이하.")
        print("   ⚠️ 도입 전 표본은 7건뿐이다(2/7 = 29%). 비율 비교의 근거로는 약하다 —")
        print("      '줄었다'가 아니라 '도입 후 자체가 5% 이하인가'로 판정할 것.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V16. 추매 짝 전략이 원본을 이기는가 ─────────────────────────────────
    print(_hdr("V16", "추매(근거유지 물타기) — 짝이 원본보다 나은가"))
    try:
        from shadow_league import SHADOW_ADDON
        pairs = [(a, c["base"]) for a, c in SHADOW_ADDON.items()]
        # [중요] 같은 기간으로 잘라서 비교한다.
        # 짝 owner는 보유 0·현금 10,000,000원에서 새로 시작하는 반면 원본은 몇 달치
        # 보유와 소진된 현금을 안고 있다. 실측(2026-09-18 첫날): A는 041190·035420을
        # 이미 보유해 `tk in held`로 건너뛴 반면 A2는 미보유라 그 둘을 새로 샀다 —
        # 같은 날 교집합이 0이었다. 원본의 과거 거래 전체와 짝의 신규 거래를 맞대면
        # 추매 효과가 아니라 '시기와 포지션 상태의 차이'를 재게 된다.
        since = {}
        for a in SHADOW_ADDON:
            r = cur.execute("SELECT MIN(substr(sell_date,1,10)) d FROM trade_history "
                            "WHERE owner = ?", (a,)).fetchone()
            since[a] = (r["d"] if r and r["d"] else None)

        def _stats(owner, frm):
            q = ("""SELECT COUNT(*) n, ROUND(AVG(profit_pct), 2) avg_pct,
                           ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END)
                                 / COUNT(*), 1) win,
                           ROUND(AVG(COALESCE(add_count, 0)), 2) adds
                    FROM trade_history WHERE owner = ?""")
            args = [owner]
            if frm:
                q += " AND substr(sell_date,1,10) >= ?"
                args.append(frm)
            r = cur.execute(q, args).fetchone()
            return dict(r) if r and r["n"] else None
        ready = 0
        for addon, base in pairs:
            frm = since.get(addon)
            a, b = _stats(addon, frm), _stats(base, frm)
            tag = f"({frm} 이후 동일 구간)" if frm else "(짝 거래 없음)"
            bn = f"{b['n']}건 {b['avg_pct']:+.2f}% 승률 {b['win']}%" if b else "표본 0"
            an = (f"{a['n']}건 {a['avg_pct']:+.2f}% 승률 {a['win']}% (평균 추매 {a['adds']}회)"
                  if a else "표본 0")
            print(f"   {base:<10} {tag}: {bn}")
            print(f"   {addon:<10} : {an}")
            if a and a["n"] >= 30:
                ready += 1
                delta = a["avg_pct"] - (b["avg_pct"] if b else 0)
                print(f"      → 차이 {delta:+.2f}%p")
            print()
        if ready < len(pairs):
            print(f"   [WAIT] 30건 이상 쌓인 짝 {ready}/{len(pairs)} — 그전 숫자는 우연과 구분되지 않는다.")
        else:
            print("   [DUE] 표본 충족 — 짝이 원본보다 나은지 판정할 것.")
        print("   통과 기준: 짝의 실현 30건+ 에서 평균 수익률이 원본보다 높을 것.")
        print("   ⚠️ 재현(scratch/shadow_addon_backtest.py)은 현금 제약을 무시해 추매에")
        print("      공짜 자금을 줬다. 재현 순증(A +3.80p · F +4.06p · D +0.78p)보다")
        print("      실전이 낮게 나오는 것이 정상 — 얼마나 남는지가 이 항목의 본체다.")
        print("   ⚠️ 진입 규칙은 원본과 동일하게 위임돼 있지만(_wants_buy) **포지션 상태는**")
        print("      다르다 — 짝은 보유 0에서 시작하므로, 원본이 이미 들고 있어 건너뛰는")
        print("      종목을 짝은 새로 산다. 완전한 A/B가 아니라 '같은 규칙·다른 출발점'이다.")
        print("      그래서 위 비교는 짝의 첫 거래일 이후로 구간을 맞춰 자른다.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V17. 급등 후 편입 종목을 제외할 것인가 ──────────────────────────────
    print(_hdr("V17", "시나리오 급등주 — 7일엔 나쁜데 20·60일엔 어떤가"))
    try:
        r = _one(cur, """SELECT COUNT(d20_return), COUNT(d60_return), COUNT(*)
                         FROM scenario_stocks WHERE d7_return IS NOT NULL""")
        n20, n60, tot = (r + (0, 0, 0))[:3]
        print(f"   장기 창 적재: d20 {n20 or 0}건 · d60 {n60 or 0}건 (대상 {tot or 0}건)")
        if (n60 or 0) < 2000:
            print(f"   [WAIT] d60 {n60 or 0}건 — 2,000건 이상에서 판정. 일일 작업이 회당 600행씩 채운다.")
            print("          ⚠️ 지금 찬 것은 **가장 오래된 포착분부터**라 특정 시기에 쏠려 있다.")
            print("             적재 도중의 수치는 그 시기의 장세를 재는 것이지 결론이 아니다.")
        else:
            # [v3.195.0] mom5_at_capture 컬럼이 생겨 네트워크 없이 DB만으로 판정한다.
            #   종전에는 포착 시점 모멘텀이 저장돼 있지 않아 매번 시세를 다시 받아야 했고,
            #   그래서 이 항목은 표본이 찬 뒤에도 판정되지 않은 채 남아 있었다.
            mr = _one(cur, """SELECT COUNT(*), COUNT(mom5_at_capture) FROM scenario_stocks""")
            m_tot, m_have = (mr + (0, 0))[:2]
            print(f"   포착 시점 5일 모멘텀 적재: {m_have or 0}/{m_tot or 0}"
                  f" ({(m_have or 0) / (m_tot or 1) * 100:.1f}%)")
            # [v3.199.0] 왕복 비용을 **시장 컬럼**으로 가른다. 종전은 `ticker GLOB '[0-9]*'`였는데
            # `8035.T`(도쿄일렉트론)처럼 숫자로 시작하는 해외 심볼이 국내 수수료 0.21%로 잡혔다.
            # market이 비어 있는 과거 행은 '전부 숫자면 국내'로 되짚는다(종전과 같은 결과).
            _FEE = ("(CASE WHEN COALESCE(market, '') = 'kr' "
            "        OR (COALESCE(market, '') = '' AND ticker NOT GLOB '*[^0-9]*') "
            "      THEN 0.21 ELSE 0.15 END)")
            HOT = "mom5_at_capture >= 10"
            rows_ok = True
            for col, bcol, lab in (("d7_return", "bench_d7_return", "d7"),
                                   ("d20_return", "bench_d20_return", "d20"),
                                   ("d60_return", "bench_d60_return", "d60")):
                win = (f"((COALESCE(role,'') != '피해' AND {col} > COALESCE({bcol},0) + {_FEE}) OR "
                       f"(role = '피해' AND {col} < COALESCE({bcol},0) - {_FEE}))")
                parts = []
                for tag, cond in (("급등", HOT), ("비급등", f"NOT ({HOT})")):
                    rr = _one(cur, f"""SELECT COUNT(*), AVG({col} - COALESCE({bcol},0)),
                                              100.0 * SUM(CASE WHEN {win} THEN 1 ELSE 0 END) / COUNT(*)
                                       FROM scenario_stocks
                                       WHERE {col} IS NOT NULL AND mom5_at_capture IS NOT NULL
                                         AND {cond}""")
                    if not rr or rr[0] in (0, "ERR") or rr[1] is None:
                        parts.append(f"{tag} 표본부족")
                        rows_ok = False
                    else:
                        parts.append(f"{tag} n={rr[0]} 초과 {rr[1]:+.2f}%p 승률 {rr[2]:.1f}%")
                print(f"     {lab:<4} " + " · ".join(parts))
            # 판정 — 급등 구간이 d20/d60에서 양수로 돌아서는지
            hot = {}
            for col, bcol, lab in (("d7_return", "bench_d7_return", "d7"),
                                   ("d20_return", "bench_d20_return", "d20"),
                                   ("d60_return", "bench_d60_return", "d60")):
                rr = _one(cur, f"""SELECT COUNT(*), AVG({col} - COALESCE({bcol},0))
                                   FROM scenario_stocks
                                   WHERE {col} IS NOT NULL AND {HOT}""")
                hot[lab] = (rr[0], rr[1]) if rr and rr[0] and rr[1] is not None else (0, None)
            if (m_have or 0) < 4000:
                print(f"   [WAIT] 모멘텀 적재 {m_have or 0}행 — 4,000행 이상에서 판정."
                      " 일일 작업이 회당 티커 120개씩 채운다.")
            elif not rows_ok:
                print("   [WAIT] 구간별 표본이 아직 얇다.")
            else:
                long_pos = [lab for lab in ("d20", "d60")
                            if hot[lab][1] is not None and hot[lab][1] > 0]
                on = os.environ.get("SCENARIO_EXCLUDE_CHASE", "1") != "0"
                if long_pos:
                    print(f"   [DUE] 급등 구간이 {'·'.join(long_pos)}에서 양수로 돌아선다 →")
                    print("         답은 '제외'가 아니라 **보유기간을 늘린다**. 편입은 유지하고")
                    print("         d7 기준 판단·청산에서만 급등분을 분리할 것.")
                    if on:
                        print("         ⚠️ 그런데 지금 제외가 켜져 있다(SCENARIO_EXCLUDE_CHASE=1) — 재검토할 것.")
                elif on:
                    print("   [DONE] 급등 구간이 d20·d60에서도 음수 → 재료 집계에서 제외 적용 중")
                    print("          (v3.195.0 · SCENARIO_EXCLUDE_CHASE=0으로 끔). 행은 그대로 쌓인다.")
                    print("          효과 범위: linked_n 11,912→10,477. binary linked는 거의 불변 —")
                    print("          같은 날 매수 차단은 issue_zone_signal의 not_hot이 이미 맡고 있었다.")
                else:
                    print("   [DUE] 급등 구간이 d20·d60에서도 음수인데 제외가 꺼져 있다"
                          " (SCENARIO_EXCLUDE_CHASE=0) — 켤 것.")
        print("   통과 기준: 급등 구간의 초과수익이 d20 또는 d60에서 양수로 돌아서면")
        print("             '제외'가 아니라 '보유기간을 늘린다'가 답이다. 계속 음수면 제외.")
        print("   ⚠️ d7만 보고 자르지 말 것 — 7거래일로는 대세 상승 초입을 관측할 수 없다.")
        print("      d7 실측: 급등 구간 초과 -3.68%p·승률 33.9% (비급등 44.6%), 상위 20위 승자 0건.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V18. 테마 이름표 — 테마별 승률이 다음 구간에도 유지되는가 ──────────────
    print(_hdr("V18", "테마 이름표 — 과거에 잘 된 테마가 계속 잘 되는가"))
    try:
        r = _one(cur, """SELECT COUNT(*), COUNT(theme_id),
                                COUNT(DISTINCT theme_id)
                         FROM scenario_stocks WHERE d7_return IS NOT NULL""")
        tot, labeled, kinds = (r + (0, 0, 0))[:3]
        print(f"   이름표 붙은 픽: {labeled or 0}/{tot or 0}"
              f" ({(labeled or 0) / (tot or 1) * 100:.1f}%) · 테마 {kinds or 0}종")
        # ── 전향 검정 ─────────────────────────────────────────────────────────
        # "과거 성적이 좋은 축을 고르면 실제로 이기나"를 그 픽 이전 정보만으로 재구성한다.
        #
        # 두 가지 함정을 둘 다 막아야 숫자가 뜻을 갖는다.
        #  (1) 장세 — 같은 날 포착된 픽끼리만 비교한다(날짜 내 편차로 중심화). 안 그러면
        #      상관이 '지수가 오른 날이었나'를 잰다.
        #  (2) 관측창 겹침 — d7 픽의 어제 픽은 수익률 구간이 6일 겹친다. 그 상태로 재면
        #      같은 기간을 두 번 세어 "과거가 미래를 안다"는 착시가 생긴다. 실측으로
        #      이 차이가 결론을 뒤집었다(종목 축 d20: 겹침 허용 +0.509 → 제거 -0.284).
        #      그래서 **창이 이미 닫힌 과거만** 점수에 쓴다.
        from collections import defaultdict as _dd
        from datetime import datetime as _dtm

        def _prospective(key, col, bcol, gap_days, min_prior=10):
            rs = cur.execute(
                f"""SELECT {key} AS k, substr(captured_at, 1, 10) AS d,
                           {col} - COALESCE({bcol}, 0) AS ex
                    FROM scenario_stocks
                    WHERE {col} IS NOT NULL AND {key} IS NOT NULL
                    ORDER BY captured_at"""
            ).fetchall()
            hist, byday = _dd(list), _dd(list)
            for x in rs:
                try:
                    t = _dtm.strptime(x["d"], "%Y-%m-%d")
                except Exception:
                    continue
                past = [e for (pt, e) in hist[x["k"]] if (t - pt).days >= gap_days]
                if len(past) >= min_prior:
                    byday[x["d"]].append((sum(past) / len(past), x["ex"]))
                hist[x["k"]].append((t, x["ex"]))
            xs, ys = [], []
            for _d, items in byday.items():
                if len(items) < 4:
                    continue
                ms = sum(i[0] for i in items) / len(items)
                mv = sum(i[1] for i in items) / len(items)
                for s, v in items:
                    xs.append(s - ms)
                    ys.append(v - mv)
            if len(xs) < 200:
                return None, len(xs)
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
            den = (sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys)) ** 0.5
            return (num / den if den else 0.0), len(xs)

        verdicts = {}
        print("   전향 검정 r (같은 날 내 비교 · 관측창 닫힌 과거만):")
        for key, label in (("theme_id", "테마"), ("sector", "섹터"), ("ticker", "종목")):
            line = []
            for col, bcol, gap, w in (("d7_return", "bench_d7_return", 10, "d7"),
                                      ("d20_return", "bench_d20_return", 28, "d20")):
                rho, npair = _prospective(key, col, bcol, gap)
                verdicts[(key, w)] = rho
                line.append(f"{w} {('%+.3f' % rho) if rho is not None else '표본부족':>7} (쌍 {npair})")
            print(f"     {label:4} " + " · ".join(line))

        vals = [v for v in verdicts.values() if v is not None]
        best = max(vals) if vals else None
        if best is None:
            print("   [WAIT] 비교쌍 200 미만 — 표본이 더 쌓여야 판정된다.")
        elif best >= 0.15:
            print(f"   [DUE] 최고 r = {best:+.3f} — 추종 신호가 있다. 테마/섹터 승률을")
            print("         시나리오 가중치에 반영할 것.")
        elif min(vals) <= -0.10:
            print(f"   [DUE] 부호가 음수다 (최저 r = {min(vals):+.3f}) — '과거에 잘 된 것을")
            print("         따라가기'는 역효과다. 같은 값을 **역방향**으로 쓸 것:")
            print("         최근 부진한 테마/종목이 낫다 = 눌림목. 뒷북 필터가 본 처방이다.")
        else:
            print(f"   [DUE] r이 0 근처다 (최고 {best:+.3f}) — 이 축에 추종 신호가 없다.")
            print("         테마 선택이 아니라 진입 시점을 손댈 것.")
        print("   통과 기준: 전향 r ≥ +0.15 → 테마 승률을 가중치/게이트에 반영")
        print("             r ≤ -0.10 → 역방향(눌림) 신호로 반영 · 그 사이 → 이 축은 버림")
        print("   ⚠️ 겹침을 허용하면 숫자가 부풀어 결론이 반대로 나온다 —")
        print("      종목 d20: 겹침 허용 +0.509 vs 제거 -0.284 (2026-09-29 실측).")
        print("   ⚠️ 사전(theme_taxonomy.py)을 고치면 과거 집계가 바뀐다.")
        print("      고친 직후 `POST /api/ai/scenario-tracking/backfill-themes?force=true` 1회.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V19. 규칙 짝 — 반복 등장 픽을 재료에서 빼는 게 나은가 ─────────────────
    print(_hdr("V19", "반복 등장 픽 제외 — 짝(C2)이 원본(C)보다 나은가"))
    try:
        from shadow_league import SHADOW_RULEPAIR
        # V16과 같은 방식으로 구간을 맞춘다 — 짝은 보유 0·현금 만액에서 새로 출발하므로
        # 원본의 과거 거래 전체와 맞대면 '규칙 차이'가 아니라 '출발점 차이'를 재게 된다.
        ready = 0
        for pair, cfg in SHADOW_RULEPAIR.items():
            base = cfg["base"]
            r = cur.execute("SELECT MIN(substr(sell_date,1,10)) d FROM trade_history "
                            "WHERE owner = ?", (pair,)).fetchone()
            frm = r["d"] if r and r["d"] else None

            def _st(owner):
                q = """SELECT COUNT(*) n, ROUND(AVG(profit_pct), 2) avg_pct,
                              ROUND(100.0 * SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END)
                                    / COUNT(*), 1) win
                       FROM trade_history WHERE owner = ?"""
                args = [owner]
                if frm:
                    q += " AND substr(sell_date,1,10) >= ?"
                    args.append(frm)
                x = cur.execute(q, args).fetchone()
                return dict(x) if x and x["n"] else None

            a, b = _st(pair), _st(base)
            tag = f"({frm} 이후 동일 구간)" if frm else "(짝 거래 없음 — 대기)"
            print(f"   {base:<10} {tag}: "
                  + (f"{b['n']}건 {b['avg_pct']:+.2f}% 승률 {b['win']}%" if b else "표본 0"))
            what = ("[시나리오 조건 면제 — 구간만으로 매수]" if cfg.get("ignore_linked")
                    else "[시장 판단 '관망'일 신규 매수 휴식 — V22]" if cfg.get("judgment_brake")
                    else f"[재료 판정: 직전 {cfg.get('min_gap_days')}일 내 반복 등장 제외]")
            print(f"   {pair:<10} : "
                  + (f"{a['n']}건 {a['avg_pct']:+.2f}% 승률 {a['win']}%" if a else "표본 0")
                  + f"   {what}")
            if a and a["n"] >= 30:
                ready += 1
                print(f"      → 평균 차이 {a['avg_pct'] - (b['avg_pct'] if b else 0):+.2f}%p")
        if ready < len(SHADOW_RULEPAIR):
            print(f"   [WAIT] 30건 이상 쌓인 짝 {ready}/{len(SHADOW_RULEPAIR)} —"
                  " 그전 숫자는 우연과 구분되지 않는다.")
        else:
            print("   [DUE] 표본 충족 — 짝이 원본보다 나은지 판정할 것.")
        print("   통과 기준: 짝의 실현 30건+ 에서 평균 수익률·승률이 원본보다 높을 것.")
        print("             C2가 이기면 본선 게이트(issue_zone_signal)의 linked 정의를 바꾼다.")
        print("             C3가 이기면 **시나리오를 매수 재료에서 뺀다** — C의 70.8%가")
        print("             시나리오 덕이 아니라 눌림 덕이었다는 뜻이다.")
        print("             C3가 지면 시나리오는 명단이 나빠도 필터로는 값이 있다는 뜻이다.")
        print("   근거(사후 관찰): 직전 등장이 1~3일 전인 픽 d7 -1.49%p·승률 40.8% vs")
        print("             15~45일 전 +0.68%p·50.1%. 재료합 9,978 → 3,148로 줄지만")
        print("             재료가 0이 되는 티커는 없다(첫 등장은 남긴다).")
        print("   ⚠️ 위 근거는 사후 관찰이지 진입 규칙이 아니다 — 그래서 짝으로 재는 것이다.")
        print("      같은 함정을 V18에서 밟았다(겹침 허용 +0.509 → 제거 -0.284).")
        print("   ⚠️ 본선 C를 먼저 고치지 말 것. 전체 픽의 73%가 반복분이라 정의가 통째로")
        print("      바뀌고, C의 실측 근거(국내 승률 70.8%·p=0.0024)를 인용할 수 없게 된다.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V20. 시나리오 종목코드 오염 감시 ──────────────────────────────────────
    print(_hdr("V20", "시나리오 종목코드 — AI가 적은 코드가 실제 그 종목인가"))
    try:
        import db as _db
        rep = _db.repair_scenario_tickers(dry_run=True)
        if rep.get("error"):
            print(f"   [BLOCKED] 확인 실패: {str(rep['error'])[:70]}")
        else:
            bad = rep.get("rows_to_fix") or 0
            measured = rep.get("measured_rows_reset") or 0
            tot = _one(cur, "SELECT COUNT(*) FROM scenario_stocks WHERE ticker GLOB '[0-9]*'")
            tot = (tot or (0,))[0] or 0
            print(f"   국내 픽 {tot}행 중 코드가 이름과 어긋난 것: {bad}행"
                  f" ({bad / (tot or 1) * 100:.1f}%)")
            if bad == 0:
                print("   [DONE] 오염 없음. 저장 시점 교정이 작동 중(v3.196.0).")
            else:
                print(f"   [DUE] {bad}행 — 그중 {measured}행은 이미 엉뚱한 종목 주가로 승률이 계산됐다.")
                print("         `venv/Scripts/python -c \"import db; print(db.repair_scenario_tickers(False))\"`")
                for s in (rep.get("samples") or [])[:5]:
                    print(f"           {s['name']}: {s['wrong']} → {s['correct']} ({s['rows']}행)")
        # ── 미국 파트 (v3.198.0) ────────────────────────────────────────────
        us = _one(cur, """SELECT COUNT(*),
                                 SUM(CASE WHEN COALESCE(track_attempts,0) >= 5 THEN 1 ELSE 0 END),
                                 SUM(CASE WHEN d7_return IS NOT NULL THEN 1 ELSE 0 END)
                          FROM scenario_stocks WHERE ticker NOT GLOB '[0-9]*'""")
        u_tot, u_out, u_meas = (us + (0, 0, 0))[:3]
        print(f"   미국 픽 {u_tot or 0}행: 측정됨 {u_meas or 0} · 추적 불가로 접은 것 {u_out or 0}")
        nont = _one(cur, """SELECT COUNT(*) FROM scenario_stocks
                            WHERE ticker GLOB '*[가-힣]*' OR ticker LIKE '% %'
                               OR upper(trim(ticker)) IN ('N/A','NA','NONE','TBD','-','--','?')""")
        print(f"   티커 자리가 종목이 아닌 행: {(nont or (0,))[0]}"
              " (비상장 회사를 픽으로 낸 것 — 저장 시점에 거른다)")
        print("   ⚠️ 미국은 이름→티커 재해결을 하지 않는다. 상장 목록(FDR 7,082종)에 ETF·ADR이")
        print("      빠져 SPY·GLD·BRK-B·RHHBY가 '없는 종목'으로 나오고, us_kr_names 맵은")
        print("      커버리지 108/548종에 그 자체 오류도 있었다. 표기 정규화(BRK.B→BRK-B)만 한다.")
        print("   ⚠️ 해외 거래소 표기는 점이 맞다 — 8035.T·1211.HK·2222.SR을 하이픈으로 바꾸면")
        print("      멀쩡한 심볼이 깨진다. '영문 1~4자+점+한 글자'(미국 클래스주)만 교정한다.")
        print("   통과 기준: 어긋난 코드 0행. 저장 시점 교정이 막고 있으니 늘어나면 경로가 새는 것이다.")
        print("   ⚠️ 사명 변경은 오염이 아니다 — POSCO홀딩스/포스코홀딩스, NAVER/네이버는 같은 회사다.")
        print("      이름이 상장 목록에 있으면서 다른 코드를 가리킬 때만 센다.")
        print("   ⚠️ 교정하면 그 행의 측정값(가격·수익률·벤치마크)은 NULL로 되돌아간다 —")
        print("      잘못된 주가로 계산된 값을 남기면 승률이 계속 오염된다. 추적 job이 다시 잰다.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V21. 시나리오 진입가 = 등장 순간 (v3.203.0) ──────────────────────────
    print(_hdr("V21", "시나리오 진입가 — 장중 등장 종목에 '등장 순간 시세'가 붙고 있나", "2026-10-26"))
    q = _one(cur, """SELECT COUNT(*), COUNT(quote_price),
                            SUM(CASE WHEN entry_basis = 'quote' THEN 1 ELSE 0 END),
                            SUM(CASE WHEN entry_basis = 'close' THEN 1 ELSE 0 END)
                     FROM scenario_stocks
                     WHERE captured_at >= '2026-10-20'
                       AND (ticker GLOB '[0-9]*' OR ticker NOT LIKE '%.%')""")
    if q and q[0] == "ERR":
        print(f"   [BLOCKED] 확인 실패: {q[1]}")
    else:
        q_tot, q_has, q_used, q_close = [(x or 0) for x in (q + (0, 0, 0, 0))[:4]]
        left = _one(cur, """SELECT COUNT(*) FROM scenario_stocks
                            WHERE entry_basis IS NULL AND d3_return IS NOT NULL
                              AND COALESCE(rebase_attempts,0) < 3""")
        print(f"   10/20 이후 국내·미국 픽 {q_tot}행: 시세 저장 {q_has} · 진입가로 사용 {q_used}"
              f" · 장중인데 시세 없어 종가로 간 것 {q_close}")
        print(f"   과거 행 재계산 대기: {(left or (0,))[0]}행 (일일 작업이 회당 티커 150개씩)")
        if q_tot < 20:
            print("   [WAIT] 새 픽이 아직 적다.")
        elif q_has == 0:
            print("   [DUE] 시세가 한 건도 안 붙는다 — db._capture_scenario_quotes(토스 토큰·IP 허용목록) 확인.")
        elif q_close > q_used:
            print("   [DUE] 장중 등장인데 종가로 간 행이 더 많다 — 시세가 그날 고저 범위를 벗어나는지 확인.")
        else:
            print("   [DONE] 등장 순간 시세가 진입가로 쓰이고 있다.")
    # 넥스트레이드(v3.204.0): 프리·애프터 시간대 등장분에 그 시간대 체결가가 붙는가
    nx = _one(cur, """SELECT
          SUM(CASE WHEN substr(captured_at,12,5) >= '15:40' AND substr(captured_at,12,5) < '20:00'
                    AND quote_ts IS NOT NULL THEN 1 ELSE 0 END),
          SUM(CASE WHEN substr(captured_at,12,5) >= '15:40' AND substr(captured_at,12,5) < '20:00'
                    AND substr(quote_ts,12,5) > '15:30' THEN 1 ELSE 0 END),
          SUM(CASE WHEN entry_basis IN ('quote_pre','quote_after') THEN 1 ELSE 0 END)
        FROM scenario_stocks WHERE captured_at >= '2026-10-20' AND ticker GLOB '[0-9]*'""")
    if nx and nx[0] != "ERR":
        a_tot, a_live, nxt_used = [(x or 0) for x in (nx + (0, 0, 0))[:3]]
        print(f"   넥스트레이드: 애프터 시간대 국내 시세 {a_tot}건 중 15:30 이후 체결 {a_live}건"
              f" · 프리/애프터 체결가로 진입 {nxt_used}건")
        if a_tot >= 10 and a_live == 0:
            print("   [DUE] 애프터 시간대인데 체결 시각이 전부 15:30 이전이다 — 토스가 NXT 체결가를"
                  " 안 준다. 그 시간대는 계속 다음날 시가로 잡힌다(틀린 건 아니지만 의도와 다름).")
    print("   통과 기준: 장중 등장 행의 대부분이 basis='quote'. 'close'는 시세 조회 실패분이다.")
    # ── V22. 그날 시장 판단 (v3.208.0) ─────────────────────────────────────
    print(_hdr("V22", "그날 시장 판단 — AI가 조정(기회)과 붕괴(관망)를 가르는가", "2026-12-15"))
    try:
        import market_judgment as _mj
        _js = _mj.load_judgment_stats()
        _g = _js.get("groups") or []
        for g in _g:
            print(f"   {g['market']} {g['stance']:<5} {g['days']}일 · 지수 당일 {g['idx_d1_avg']} / 5일 {g['idx_d5_avg']}"
                  f" · 그날 섀도우 매수 {g['shadow_trades']}건 승률 {g['shadow_win_rate']}")
        _watch = sum(g["days"] for g in _g if g["stance"] == "관망")
        _days = sum(g["days"] for g in _g)
        if _days == 0:
            print("   [WAIT] 장 전 판단이 아직 없다 — 평일 아침 시나리오 생성 뒤 자동으로 적힌다.")
        elif _watch < 8:
            print(f"   [WAIT] 장 전 판단 {_days}일 · 그중 관망 {_watch}일 — 관망일 8일+ 필요.")
        else:
            print("   [DUE] 관망일 표본 충족 — 관망일 지수 5일 수익이 다른 날보다 낮은가, C4가 C보다 나은가(V19 줄).")
        print("   통과 기준: ① 관망일의 지수 5일 평균이 매수 기회일보다 낮다(방향을 맞힌다)")
        print("             ② 관망일 섀도우 매수 승률이 다른 날보다 낮다(쉬는 게 이득)")
        print("             ③ C4 실현 30건+에서 평균·승률이 C보다 높다. 셋 다 맞으면 메인 브레이크로 옮긴다.")
        print("   ⚠️ 관망을 남발하면 ①②는 맞아도 수익 기회를 같이 버린다 — 관망 비율도 같이 볼 것.")
        print("   ⚠️ 틀렸을 때는 evidence 칸(헤드라인)을 먼저 본다: 재료가 틀렸나(보도 없음·오래된 기사)")
        print("      vs 해석이 틀렸나. 10-19 첫 판단은 국내 보도가 거의 없던 '부채한도'를 근거로 관망했다.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V23. ML 시나리오 라벨 재설계 (v3.208.0) ─────────────────────────────
    print(_hdr("V23", "ML 학습에 시나리오를 다시 넣을까 — 라벨을 시장 대비·20일로"))
    print("   배경: 시나리오는 ML에서 '예측력 0'으로 빠졌다(v3.136.1). 그런데 그 라벨은 '3·7일 뒤")
    print("         절대수익 > 0'이었고 피해 종목도 같은 기준이었다. 재채점(v3.208.0, 중복 제거·비급등)은")
    print("         7일 -0.17%p · 20일 +1.61%p · 60일 +4.76%p(중앙 +3.59)로 기간이 길수록 신호가 선다.")
    print("   [WAIT] 재설계 전 — 할 일: 시나리오 소스만 d20 '시장 대비 초과 > 비용' 라벨로 따로 학습해")
    print("          단독 AUC를 잰다(피해 제외). CV가 아니라 실전 예측으로 0.55+일 때만 편입.")
    print("   ⚠️ 60일 근거는 05-30~07-21 편입분 한 시기다. CV는 실전을 ~0.08 과대평가해 왔다.")

    # ── V24. 신형 모델 그림자 비교 (v3.209.0) ──────────────────────────────
    print(_hdr("V24", "신형 모델로 갈아탈까 — 그림자 비교(3.8-flash · gpt-6-luna)", "2026-11-02"))
    try:
        import model_shadow as _ms
        _rep = _ms.get_model_shadow_report(days=14)
        for p in _rep["by_provider"]:
            print(f"   {p['provider']:6} {p['primary_model']} → {p['shadow_model']} {p['n']}건(실패 {p['shadow_fail']})"
                  f" · 판단일치 {p['action_agree_pct']}%({p['action_n']}) · JSON {p['primary_json_ok_pct']}/{p['shadow_json_ok_pct']}%"
                  f" · 지연 {p['latency_primary']}→{p['latency_shadow']}s · 비용 x{p['cost_ratio']}")
        for b in _ms.get_graded_report(days=30)["by_provider"]:
            for h in (3, 7):
                x = b[f"d{h}"]
                if x["n"]:
                    print(f"   {b['provider']:6} d{h} 채점 {x['n']}건 · 정답률 현행 {x['primary_acc_pct']}% / 신형 {x['shadow_acc_pct']}%"
                          f" · 갈림 {x['disagree_n']}건(현행 맞음 {x['disagree_primary_right']} / 신형 {x['disagree_shadow_right']})"
                          f" · 매수픽 평균 {x['primary_buys']['avg_ret']}% / {x['shadow_buys']['avg_ret']}%")
        _n = _rep["sample"]
        if _n == 0:
            print("   [BLOCKED] 표본 0 — MODEL_SHADOW=0이거나 백엔드가 v3.209.0 이전 코드로 떠 있다(재시작 필요).")
        else:
            print("   [DONE] 11-03 판정 — Gemini 유지(V32로 채점), OpenAI는 종료일 때문에 전환(V31).")
        print("   ⚠️ gpt-6-luna 전환 시 _call_openai의 temperature/max_tokens/검색+JSON 처리를 같이 고칠 것.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V25. 시나리오 방향 신호 유지 여부 (v3.212.0) ─────────────────────────
    print(_hdr("V25", "약세 시나리오 종목이 강세 시나리오 종목보다 계속 잘 맞나 — 실측 적중률 배지", "2026-11-24"))
    print("   배경: 10-27 분해에서 AI 확률은 무의미(본선·대안 둘 다 d7 46%). 갈린 축은 방향이었다 —")
    print("         강세 시나리오 수혜주 39% vs 약세 시나리오 수혜주 57%·피해주 60%(09-03~ 8주, 하락장 하나).")
    print("         배지는 최근 8주 롤링이라 자동으로 따라가지만, '방향이 신호'라는 결론은 새 표본으로 확인한다.")
    try:
        from ai_engine import _scenario_win_sql
        _w = _scenario_win_sql("d7_return", "bench_d7_return")
        _rows = cur.execute(
            f"""SELECT ticker, substr(captured_at,1,10) d, role, market_direction dir, {_w} w
                FROM scenario_stocks
                WHERE d7_return IS NOT NULL AND market_direction IS NOT NULL
                  AND captured_at >= '2026-10-28' ORDER BY id""").fetchall()
        _seen, _g = set(), {"강세·수혜": [], "약세(수혜+피해)": []}
        for r in _rows:
            k = (r["ticker"], r["d"], r["role"])
            if k in _seen:
                continue
            _seen.add(k)
            if r["dir"] == "강세" and r["role"] == "수혜":
                _g["강세·수혜"].append(r["w"])
            elif r["dir"] == "약세" and r["role"] in ("수혜", "피해"):
                _g["약세(수혜+피해)"].append(r["w"])
        _rate = {k: (round(sum(v) / len(v) * 100, 1) if v else None) for k, v in _g.items()}
        for k, v in _g.items():
            print(f"   10-28 이후 {k}: {len(v)}건 · d7 적중 {_rate[k]}%")
        print("   통과 기준: 양쪽 40건+에서 약세 쪽이 8%p 이상 높으면 유지. 3%p 미만·역전이면 장세 의존 → 결론 철회.")
        _na, _nb = len(_g["강세·수혜"]), len(_g["약세(수혜+피해)"])
        if _days_to("2026-11-24") > 0:
            print(f"   [WAIT] 새 표본 {_na}/{_nb}건 — 11-24까지(d7이 쌓일 시간).")
        elif min(_na, _nb) < 40:
            print(f"   [BLOCKED] 새 표본 부족({_na}/{_nb}) — 방향 컬럼 저장이 도는지, 시나리오 생성이 됐는지 확인.")
        else:
            print(f"   [DUE] 약세 {_rate['약세(수혜+피해)']}% vs 강세 수혜 {_rate['강세·수혜']}% — 기준대로 유지/철회 결정(VERIFY.md V25).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")


    # ── V26. 기관 꾸준히 매수 배지 (v3.213.0) ───────────────────────────────
    print(_hdr("V26", "'기관 꾸준히 매수' 시나리오 종목이 '기관 이탈' 종목보다 계속 잘 맞나", "2026-11-24"))
    print("   배경: 10-27 수급 스냅샷 검증 — 기관 하루 순매수는 무의미(44 vs 43%), 최근 5개 스냅샷일 중")
    print("         3일+ 순매수는 10일 뒤 시장 대비 52%(하락 구간 62%), 3일+ 순매도 42%. 표본 55~95로 작다.")
    try:
        from ai_engine import _scenario_win_sql
        _w = _scenario_win_sql("d7_return", "bench_d7_return")
        _days = [r[0] for r in cur.execute("SELECT DISTINCT snapshot_date FROM frgn_inst_snapshots ORDER BY 1").fetchall()]
        _flow, _frg = {}, {}
        for r in cur.execute("SELECT snapshot_date, ticker, orgn_ntby, frgn_ntby FROM frgn_inst_snapshots WHERE snapshot_date >= '2026-10-15'"):
            _flow[(r[1], r[0])] = r[2] or 0
            _frg[(r[1], r[0])] = r[3] or 0
        _rows = cur.execute(
            f"""SELECT ticker, substr(captured_at,1,10) d, role, mom5_at_capture m5, {_w} w FROM scenario_stocks
                WHERE d7_return IS NOT NULL AND captured_at >= '2026-10-28' AND role IN ('수혜','테마')
                ORDER BY id""").fetchall()
        _seen, _g = set(), {"기관 꾸준히 매수": [], "기관 이탈": [], "그 외(스냅샷 종목)": []}
        # 방어 매수 의심(10-28 사용자 지적): 기관은 사는데 주가는 5일 -2%↓, 외국인은 팔지 않음 = 기관 혼자 받치는 중.
        # 10-27 과거 데이터는 이 경우 43%(후반 27%, 21건), 외국인 매도를 받아낸 경우는 76%(17건) — 표본 작아 판정 대상.
        _d = {"방어 의심(주가 밀림·외국인 안 팖)": [], "그 외 기관 매수": []}
        for r in _rows:
            k = (r["ticker"], r["d"])
            if k in _seen or not str(r["ticker"]).isdigit():
                continue
            _seen.add(k)
            _win = [x for x in _days if x < r["d"]][-5:]   # 등장 전날까지 — 배지가 보여준 그대로
            if not _win or not any((r["ticker"], x) in _flow for x in _win):
                continue
            _v = [_flow.get((r["ticker"], x), 0) for x in _win]
            _b, _s = sum(v > 0 for v in _v), sum(v < 0 for v in _v)
            _g["기관 꾸준히 매수" if _b >= 3 else "기관 이탈" if _s >= 3 else "그 외(스냅샷 종목)"].append(r["w"])
            if _b >= 3:
                _fs = sum(_frg.get((r["ticker"], x), 0) < 0 for x in _win)
                _weak = r["m5"] is not None and r["m5"] <= -2
                _d["방어 의심(주가 밀림·외국인 안 팖)" if _weak and _fs < 3 else "그 외 기관 매수"].append(r["w"])
        for k, v in _g.items():
            print(f"   10-28 이후 {k}: {len(v)}건 · d7 적중 {round(sum(v) / len(v) * 100, 1) if v else None}%")
        for k, v in _d.items():
            print(f"   └ {k}: {len(v)}건 · d7 적중 {round(sum(v) / len(v) * 100, 1) if v else None}%")
        print("   통과 기준: 매수·이탈 각 25건+에서 매수 쪽이 8%p 이상 높으면 배지 유지. 3%p 미만·역전이면 배지 제거.")
        print("   방어 의심: 15건+에서 그 외 기관 매수보다 8%p 이상 낮으면 배지를 '🏦 기관 매수 중 (주가는 밀림)' 주의 표시로 바꾼다.")
        _na, _nb = len(_g["기관 꾸준히 매수"]), len(_g["기관 이탈"])
        if _days_to("2026-11-24") > 0:
            print(f"   [WAIT] 새 표본 {_na}/{_nb}건 — 11-24까지.")
        elif min(_na, _nb) < 25:
            print(f"   [BLOCKED] 새 표본 부족({_na}/{_nb}) — 판정 12-22로 미루고 수급 스냅샷 적재 확인.")
        else:
            print("   [DUE] 기준대로 배지 유지/제거 결정(VERIFY.md V26).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")


    # ── V27. 20일 보유 가설 (v3.214.1) ─────────────────────────────────────
    print(_hdr("V27", "시나리오 종목을 20일 들고 가면 7일보다 정말 더 맞나 — 새 표본으로만", "2026-12-08"))
    print("   배경: 10-28 과거 표본(급등 제외) 7일 46% → 20일 51% → 60일 57%. 점수판은 7일 고정(VERIFY.md 🔒),")
    print("         보유 기간 효과는 10-28 이후 등장 종목으로만 확인한다.")
    try:
        from ai_engine import _scenario_win_sql
        _w7, _w20 = _scenario_win_sql("d7_return", "bench_d7_return"), _scenario_win_sql("d20_return", "bench_d20_return")
        _rows = cur.execute(
            f"""SELECT ticker, substr(captured_at,1,10) d, role, {_w7} w7, {_w20} w20 FROM scenario_stocks
                WHERE d20_return IS NOT NULL AND d7_return IS NOT NULL AND captured_at >= '2026-10-28'
                  AND mom5_at_capture IS NOT NULL AND mom5_at_capture < 10 ORDER BY id""").fetchall()
        _seen, _a7, _a20 = set(), [], []
        for r in _rows:
            k = (r["ticker"], r["d"], r["role"])
            if k in _seen:
                continue
            _seen.add(k); _a7.append(r["w7"]); _a20.append(r["w20"])
        _n = len(_a20)
        _r7 = round(sum(_a7) / _n * 100, 1) if _n else None
        _r20 = round(sum(_a20) / _n * 100, 1) if _n else None
        print(f"   10-28 이후 급등 제외 {_n}건(20일 결과 찬 것) · 같은 행 7일 {_r7}% vs 20일 {_r20}%")
        print("   통과 기준: 300건+, 20일이 7일보다 5%p+ 높고 50%+ → '몇 주 보유용' 안내 제안. 2%p 미만·역전 → 기각.")
        if _days_to("2026-12-08") > 0:
            print(f"   [WAIT] 새 표본 {_n}건 — 12-08까지(20거래일이 지나야 쌓인다).")
        elif _n < 300:
            print(f"   [BLOCKED] 새 표본 부족({_n}) — 2027-01-05로 연기.")
        else:
            print("   [DUE] 기준대로 채택/기각 결정(VERIFY.md V27). 점수판 기준은 바꾸지 않는다.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")



    # ── V28. 패턴 스크리너 후보 = 시장 전체 눌림목 (v3.219.0) ─────────────────
    print(_hdr("V28", "스크리너를 즐겨찾기 대신 시장 전체 눌림목에서 고르면 성적이 버티나", "2026-12-15"))
    print("   배경: 10-29까지 픽 91%가 즐겨찾기 25종목(7일 시장 대비 58.3%, 254건이지만 24종목 반복).")
    print("         거래량·등락률 순위 픽은 26~34%. 사용자 요청으로 시장 전체(시총 1,000억+)에서 같은 눌림목 조건으로 추린다.")
    try:
        _rows = cur.execute(
            """SELECT b.ticker, b.d7_return - COALESCE(b.bench_d7_return, 0) ex
               FROM screener_backtest_results b JOIN screener_picks p
                 ON p.ticker = b.ticker AND p.picked_date = b.picked_date
               WHERE p.signal = 'pullback' AND b.d7_return IS NOT NULL AND b.picked_date >= '2026-10-29' AND COALESCE(p.market, 'kr') = 'kr'""").fetchall()
        _n = len(_rows)
        _uniq = len({r["ticker"] for r in _rows})
        _wr = round(sum(1 for r in _rows if r["ex"] > 0.21) / _n * 100, 1) if _n else None
        _avg = round(sum(r["ex"] for r in _rows) / _n, 2) if _n else None
        print(f"   시장 전체 눌림목 픽 {_n}건({_uniq}종목) · 7일 시장 대비 승률 {_wr}% · 평균 {_avg}%p")
        print("   기준: 80건+·30종목+에서 50%+ → 유지. 45~50% → 유지하되 즐겨찾기 1~2칸 섞기 제안.")
        print("         45% 미만 → 사용자에게 즐겨찾기 고정 칸 복귀 여부를 묻는다(혼자 되돌리지 않는다).")
        if _days_to("2026-12-15") > 0:
            print(f"   [WAIT] 새 표본 {_n}건 — 12-15까지.")
        elif _n < 80 or _uniq < 30:
            print(f"   [BLOCKED] 표본 부족({_n}건·{_uniq}종목) — 2027-01-12로 연기.")
        else:
            print("   [DUE] 기준대로 유지/혼합/복귀 결정(VERIFY.md V28).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")


    # ── V29. 미국 패턴 스크리너 (v3.220.0) ──────────────────────────────────
    print(_hdr("V29", "국내 매매에서 배운 눌림목 패턴이 미국(S&P500)에서도 통하나", "2026-12-29"))
    print("   배경: 사용자 매매 기록은 국내 27건·미국 1건 — 채점 패턴이 사실상 국내산. 미국은 탭을 따로 두고 따로 잰다.")
    print("         미국만 거래량 조건 1.0배 이하(국내 0.8) — 10-29 실적 시즌에 0.8이면 503종목 중 1개만 통과.")
    try:
        _rows = cur.execute(
            """SELECT b.ticker, b.d7_return - COALESCE(b.bench_d7_return, 0) ex
               FROM screener_backtest_results b
               WHERE COALESCE(b.market, 'kr') = 'us' AND b.d7_return IS NOT NULL""").fetchall()
        _n = len(_rows)
        _uniq = len({r["ticker"] for r in _rows})
        _wr = round(sum(1 for r in _rows if r["ex"] > 0.15) / _n * 100, 1) if _n else None
        _avg = round(sum(r["ex"] for r in _rows) / _n, 2) if _n else None
        print(f"   미국 픽 {_n}건({_uniq}종목) · 7일 S&P500 대비 승률 {_wr}% · 평균 {_avg}%p (비용 0.15%)")
        print("   기준: 60건+·25종목+에서 50%+ → 유지. 45~50% → 유지하되 '참고용' 표시. 45% 미만 → 미국 탭을 내릴지 사용자에게 묻는다.")
        if _days_to("2026-12-29") > 0:
            print(f"   [WAIT] 새 표본 {_n}건 — 12-29까지.")
        elif _n < 60 or _uniq < 25:
            print(f"   [BLOCKED] 표본 부족({_n}건·{_uniq}종목) — 2027-01-26으로 연기.")
        else:
            print("   [DUE] 기준대로 유지/참고용/내림 결정(VERIFY.md V29).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")


    # ── V30. 섀도우 '관망' 브레이크 (v3.221.0) ───────────────────────────────
    print(_hdr("V30", "시장 '관망' 날 쉬기(재료+저점·무릎만 예외)가 섀도우 손실을 줄였나", "2026-12-15"))
    print("   배경: 9/28~10/16 폭락장 매수 500여 건 승률 15~16%. 브레이크 = A·A2·B·D·D2·F·F2·G·H. 대조 = C·C2·C3·E(브레이크 없음).")
    try:
        _since = "2026-10-31"
        _rows = cur.execute(
            """SELECT owner, profit_pct, buy_reason FROM trade_history
               WHERE owner LIKE 'SHADOW_%' AND buy_date >= ?""", (_since,)).fetchall()
        _brk = ("SHADOW_A", "SHADOW_A2", "SHADOW_B", "SHADOW_D", "SHADOW_D2", "SHADOW_F", "SHADOW_F2", "SHADOW_G", "SHADOW_H")
        _ctl = ("SHADOW_C", "SHADOW_C2", "SHADOW_C3", "SHADOW_E")
        def _st(rs):
            if not rs:
                return "0건"
            return f"{len(rs)}건 · 승률 {round(sum(1 for r in rs if r['profit_pct'] > 0) / len(rs) * 100, 1)}% · 평균 {round(sum(r['profit_pct'] for r in rs) / len(rs), 2)}%"
        _b = [r for r in _rows if r["owner"] in _brk]
        _k = [r for r in _rows if r["owner"] in _ctl]
        _x = [r for r in _b if "관망 예외" in str(r["buy_reason"] or "")]
        print(f"   브레이크 군: {_st(_b)}  (그중 관망 예외 매수 {_st(_x)})")
        print(f"   대조 군:     {_st(_k)}")
        print("   기준: 브레이크 군 평균이 대조 군보다 낫고 예외 매수가 손실이 아니면 유지. 예외 매수가 손실이면 예외를 없앤다.")
        print("         관망 날이 거의 없었으면(시장이 좋았으면) 판정 불가 → 2027-01-12로 연기.")
        if _days_to("2026-12-15") > 0:
            print(f"   [WAIT] 새 표본 {len(_rows)}건 — 12-15까지.")
        else:
            print("   [DUE] 기준대로 유지/예외 제거 결정(VERIFY.md V30).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V31. gpt-4o-mini 종료 전 전환 (V24 판정) ─────────────────────────────
    print(_hdr("V31", "gpt-4o-mini → gpt-6-luna 전환 (공식 종료 2027-01-14)", "2026-12-04"))
    try:
        from dotenv import load_dotenv as _ld
        _ld()
        _om = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        print(f"   현재 설정 모델: {_om} · 공식 종료까지 {_days_to('2027-01-14')}일")
        if "gpt-4o-mini" not in _om:
            print("   [DONE] 전환됨 — 전환일을 VERIFY.md V31에 기록했는지 확인할 것.")
        elif _days_to("2026-12-04") > 0:
            print("   [WAIT] 12-04까지 _call_openai 수정·전환(VERIFY.md V31).")
        else:
            print("   [DUE] 전환할 것 — 늦어지면 2027-01-14에 에이전트 매매 판단이 멈춘다.")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    # ── V32. Gemini 현행 vs 신형 무과금 채점 (V24 후속) ──────────────────────
    print(_hdr("V32", "Gemini 현행 vs 신형 — 쌓인 리서치 감시 기록으로 7일 성적 비교", "2026-11-16"))
    if _days_to("2026-11-16") > 0:
        print("   [WAIT] 7일 결과가 찰 때까지 — 11-16에 scratch/grade_gemini_shadow.py 실행.")
    else:
        print("   [DUE] venv/Scripts/python scratch/grade_gemini_shadow.py 돌려 판정(VERIFY.md V32).")

    # ── V33. 패턴 스크리너 근거 교체 — 섀도우 실측 과열 필터·조용한 눌림 가점 (v3.225.0) ──
    print(_hdr("V33", "섀도우 실측 과열 필터 유지? 조용한 눌림 가점 넣을까? (11-19 이후 새 표본)", "2026-12-29"))
    try:
        import shadow_pattern_stats as _sps
        _rows = _sps.load_trades(since="2026-11-19")
        _all = _sps.summarize(_rows, min_n=1)
        _hot = _sps.summarize([x for x in _rows if _sps.is_hot(x)], min_n=1)
        _calm = _sps.summarize([x for x in _rows if _sps.is_calm(x)], min_n=1)
        _kbi = _sps.summarize([x for x in _rows if x["tk"].isdigit() and x.get("bb") is not None
                               and x["bb"] < 0.3 and x.get("issue")], min_n=1)
        _f = lambda s: f"{s['n']}건 {s['win_rate']}%" if s else "0건"
        print(f"   새 표본(시장 대비): 전체 {_f(_all)} · 과열 {_f(_hot)} · 조용한 눌림 {_f(_calm)} · 국내 볼린저<0.3·이슈 {_f(_kbi)}")
        print("   기준: ① 과열 30건+·전체보다 5%p+ 낮으면 필터 유지, 2%p 미만이면 끔 ② 조용한 눌림 40건+·5%p+ 높으면 +5점 가점")
        print("         ③ 국내 볼린저<0.3·이슈 25건+·8%p+ 높으면 V34 설계. 모자라면 2027-01-26 연기.")
        if _days_to("2026-12-29") > 0:
            print(f"   [WAIT] 12-29까지 — 새 표본 {len(_rows)}건.")
        elif (_hot or {}).get("n", 0) < 30 or (_calm or {}).get("n", 0) < 40:
            print("   [BLOCKED] 표본 부족 — 2027-01-26으로 연기(VERIFY.md V33).")
        else:
            print("   [DUE] 기준대로 필터 유지/해제·가점 추가 결정(VERIFY.md V33).")
    except Exception as e:
        print(f"   [BLOCKED] 확인 실패: {str(e)[:80]}")

    c.close()
    print(f"\n{'─' * 74}")
    _js = [(k, v) for k, v in JUDGED.items() if _snoozed(k)]
    if _js:
        print("판정 완료 — 다음 확인일까지 알림 제외:")
        for k, (d, note) in _js:
            print(f"   {k:4s} ~{d}  {note}")
        print(f"{'─' * 74}")
    print("자세한 배경과 판정 기준은 VERIFY.md 참조.")
    return 0


# ── 판정 기록 (다음 확인일 전에는 텔레그램 알림에서 뺀다) ─────────────────────
# [DUE]는 '판정할 때가 됐다'일 뿐 판정했는지는 모른다 — 그래서 판정한 항목이 매일 다시 울렸다.
# 판정하면 여기에 (다음 확인일, 한 줄 결론)을 적는다. 상세는 VERIFY.md. 날짜가 지나면 다시 울린다.
JUDGED = {
    "V2":  ("2027-01-26", "12-15 실전 AUC d7 0.397·d3 0.413(591건) — 0.5 미만, ML 판단 반영 꺼둔 채 유지"),
    "V3":  ("2027-01-12", "12-15 이식된 C 국내 74건 51.4% — 현행 유지·관찰"),
    "V8":  ("2027-03-15", "12-15 기각 — 합본 AUC 0.455 < pattern 단독 0.522, scan 제외 유지"),
    "V10": ("2027-03-15", "12-15 기각 — G 33.0% vs 랜덤 E 32.0% 차이 없음. 청산은 3일(G)이 7일(H)보다 덜 잃음"),
    "V11": ("2027-01-05", "12-15 최근 6일 실비 월 ~5천원(55일 평균이 옛 고비용일 포함). OpenAI 재개 후 재측정"),
    "V14": ("2027-01-26", "12-15 반증 — ×2 30.5% < 단일 42.0%. 화면 ×2 참고용·기본 ×3+. ×3+ 20건에서 재판정"),
    "V16": ("2027-03-15", "12-15 기각 — 평균 추매 0.06~0.13회라 차이는 출발점 차이. 메인 이식 안 함"),
    "V17": ("2027-03-15", "12-15 제외 유지 — d60 급등 +0.39%p지만 비급등 +2.67%p보다 열위·승률 43%"),
    "V18": ("2027-03-15", "12-15 재확인 — r 최고 +0.022, 테마 추종 축은 버림"),
    "V22": ("2027-01-12", "12-15 판정 불가 — C4 10건(<30)·비관망일 국내 매수 0건. 관망 24일 중 17일 실제 하락"),
    "V27": ("2027-01-05", "12-15 회색 — 20일 60.7% vs 7일 55.8%(+4.9%p, 문턱 5%p). 채택도 기각도 아님"),
    "V35": ("2027-01-12", "12-18 신규: 이긴 쪽 공통점 학습(시나리오·메인) 설계 확정 — 1차 실측은 VERIFY.md V35"),
    "V36": ("2027-02-02", "12-22 신규: 행위자 연쇄 예측 — 전환 예측 적중률·연쇄 작성 비율 확인"),
    "V37": ("2027-01-12", "12-23 신규: AI 타점 포착 국내 자동 실행 성적 → 미국 확장 여부 결정"),
    "V38": ("2027-02-08", "12-28 신규: 섀도우 T 학습형 매도 vs A 기간 청산 (01-12 V30 때 중간 확인)"),
    "V30": ("2027-01-12", "12-15 사용자 결정: 예외 유지(관망이 90%라 예외 제거 시 매수·표본 정지). 관망 정확도와 함께 재판정. 12-18 추가: 메인 에이전트를 섀도우 성적으로 발전시키는 정기 절차도 함께 결정"),
    "V32": ("2027-01-05", "12-15 미실행 — 시세 조회가 Claude 셸에서 막힘. Google이 12-01부터 2.5-flash를 3.5-flash-lite로 자동 재라우팅 — 3.5-flash-lite vs 3.8-flash로 재설계"),
}


def _snoozed(vid: str) -> bool:
    import datetime as _d
    j = JUDGED.get(vid)
    return bool(j) and _d.date.today().isoformat() < j[0]


def due_summary() -> tuple:
    """[DUE] 상태인 항목만 뽑아 (항목ID 집합, 텔레그램용 텍스트) 반환.

    main()의 출력을 그대로 파싱한다 — 판정 로직을 두 벌로 두면 반드시 어긋나므로
    단일 진실 원천을 유지하기 위해서다. 백엔드 일일 작업이 이 함수를 호출한다.
    """
    import contextlib
    import io as _io
    import re as _re
    buf = _io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            main()
    except Exception as e:
        return set(), f"현황판 실행 실패: {str(e)[:100]}"

    ids, blocks = set(), []
    cur_id = cur_title = None
    body = []

    def _is_due(line: str) -> bool:
        """상태 태그는 줄머리에만 온다 — 설명문에 적힌 '[DUE]' 글자에 속지 않게."""
        return line.lstrip().startswith("[DUE]")

    def _flush():
        if cur_id and not _snoozed(cur_id) and any(_is_due(b) for b in body):
            ids.add(cur_id)
            keep = [b.strip() for b in body
                    if _is_due(b) or b.strip().startswith("통과 기준")]
            blocks.append(f"▸ {cur_id}. {cur_title}\n   " + "\n   ".join(keep[:3]))

    for line in buf.getvalue().split("\n"):
        m = _re.match(r"^(V\d+)\. (.+?)(?:  \(기한|$)", line)
        if m:
            _flush()
            cur_id, cur_title = m.group(1), m.group(2).strip()
            body = []
        elif cur_id:
            body.append(line)
    _flush()

    if not blocks:
        return set(), ""
    return ids, ("🔔 검증 항목이 판정 시점에 도달했습니다\n\n"
                 + "\n\n".join(blocks)
                 + "\n\n자세한 기준은 VERIFY.md, 전체 현황은\n"
                   "venv/Scripts/python verify_check.py")


if __name__ == "__main__":
    raise SystemExit(main())
