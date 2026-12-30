"""섀도우 리그 (v3.118.0) — 사용자에게 안 보이는 대조군 AI 트레이더들.

목적: 메인 에이전트(Gemini 하이브리드)와 같은 시장·같은 시각에 서로 다른 전략으로
가상매매하는 섀도우 2개를 병행 운용 → "어떤 매매 형태의 승률이 실제로 높은가"를
대조군으로 실측. 성적이 검증되면(전략당 실현 30건+) 승자 규칙의 메인 이식을 제안.

원칙:
- Gemini 호출 0 (결정론 규칙 + 로컬 ML만) → 추가 과금 없음.
- 메인 스캔이 이미 수집한 지표(decision._indicators)를 재사용 — 신규 다운로드는
  섀도우 보유 종목 시세 조회(종목당 1회)뿐.
- 저장은 기존 테이블 재사용(portfolio/trade_history/virtual_balances, owner=SHADOW_*).
  UI는 AI_AGENT만 조회하므로 화면에 자동으로 안 보임.

전략 프로파일:
- SHADOW_A "순수 눌림목": 실측 승률 62~71% 구간(볼린저 하단+눌림+조용한 거래량)을
  기계적으로 매수. 감·해설 없이 데이터 규칙만.
- SHADOW_B "ML 순종": 자체 ML 7일 확률 55%+ 종목만, 확률로 사이징. ML을 그대로
  믿으면 얼마나 버는지 측정(사후검증의 실전판).
- SHADOW_C "이슈×구간" (v3.119.0): 재료(최근 시나리오 등장 종목)가 있으면서 차트상
  지지 구간(볼린저 하단권 또는 20일선 ±3% 재접근)에 온 종목만 매수 — 사용자 실제
  매매 스타일(재료 보고 눌림 대기 진입)의 결정론 재현.
- SHADOW_D "수급 추종" (v3.120.0): 외국인·기관 순매수 상위(KR)만 매수(과열 배제).
  스마트머니 단독 축의 첫 실측 — 지금까지 스크리너 가점으로만 쓰이던 데이터.
- SHADOW_E "랜덤 베이스라인" (v3.120.0): 후보 중 무작위 매수. 과학적 대조군 —
  모든 전략의 성적이 '운인지 실력인지'를 가리는 눈금자. 날짜+티커 시드로 결정론화.
- SHADOW_F "모멘텀 추격" (v3.120.0): 5일 +10%↑ 강세주 추격 — 실측 22% 구간의
  실시간 확인사살용 악마의 변호인. 다른 전략이 금지하는 바로 그 구간만 산다.
- SHADOW_G/H "촉매 모멘텀" (v3.145.0): 오르고 있으면서(5일 +3~60%) **검색으로 확인된
  강한 촉매**가 있는 종목만 매수. 사용자 리딩방 실거래 25건을 사후 복원해 나온 가설의
  전향 검증이다 — 같은 날·비슷한 모멘텀인데 안 산 종목 16개(대조군)와 비교했을 때
  강한 촉매 보유가 58% vs 25%로 갈렸다(z=+2.08, p=0.038). 모멘텀은 양쪽 다 있었으므로
  갈린 축은 촉매의 강도였다. G와 H는 **진입 조건이 완전히 동일**하고 청산만 다르다.
청산(공통, 결정론) — v3.124.0 개정: **7거래일(≈10일) 순수 타임스탑 + 재난용 -20%만.**
  단 하나의 예외: SHADOW_G는 4일(≈3거래일) 타임스탑이다. 리딩방 실거래를 기계적으로
  보유했을 때 d3 +7.59%/승률 64% → d7 +1.60%/승률 60%로 edge가 반감되는 것이 실측돼,
  "모멘텀은 빨리 식는다"는 가설 자체를 재려면 청산 기간이 변수여야 하기 때문이다.
  H가 동일 진입·기존 청산으로 함께 돌아가므로 **G vs H = 청산 효과, H vs 나머지 = 진입 효과**로
  분해된다. 이 쌍을 깨지 말 것 — H를 지우면 G의 성적이 진입 덕인지 청산 덕인지 알 수 없게 된다.
이전(-5%/+8% 중간청산)은 측정 기준과 모순이었음: 근거 데이터(눌림목 62~71%)는
'7거래일 무손절 보유' 결과인데 섀도우에 -5% 손절을 달아 급락일 노이즈에 잘려나감
(2026-07-07 첫날 전원 당일 손절 사태, 사용자 지적). 매수 근거는 기간 만료까지
지켜보는 게 이 리그의 측정 원칙 — 가상 자금이라 손실 방어보다 측정이 목적.
⚠️ 청산 규칙 통일 원칙은 유지한다 — G/H 쌍처럼 청산 효과 자체를 측정하려는 의도적
설계가 아니면 전략별 청산을 바꾸지 말 것.
"""
import logging
import os
from datetime import datetime

logger = logging.getLogger("shadow_league")

SHADOW_START_CASH = 10_000_000.0
SHADOW_DAILY_BUY_CAP = 5      # 메인(3회)보다 완화 — 가상이므로 표본 축적 우선
SHADOW_BUDGET_FRAC = 0.12     # 포지션당 현금 12% (메인과 동일 기준)
EXIT_DISASTER = -20.0         # 재난용 손절 % (상폐급 폭락만 차단 — 측정 왜곡 최소화)
EXIT_DAYS = 10                # 타임스탑 (달력일 ≈ 7거래일, d7 호라이즌 정합) — 주 청산 수단
EXIT_DAYS_FAST = 4            # SHADOW_G 전용 (달력일 ≈ 3거래일) — 아래 주석 참조
CATALYST_MOM_LO = 3.0         # G/H 진입 모멘텀 하한 (리딩방 실측 p25 +0.2 ~ p75 +43)
CATALYST_MOM_HI = 60.0        # 상한 — 이미 너무 간 것은 배제
CATALYST_DAILY_LOOKUPS = 40   # 하루 검색 판정 상한 (비용 가드) — 아래 _catalyst_budget_today 참조

# [v3.172.0] 하루 단위 예산. 이전에는 이 리스트를 run_shadow_cycle이 사이클마다 새로
# 만들어 상한이 사실상 '사이클당 12건'이었다 — 장중 사이클이 10회 넘게 돌므로 가드가
# 없는 것과 같았다(09-07~09-11 실측 26~36건/일, 의도는 12건/일).
# 값을 12로 되돌리지 않고 40으로 둔 것은 의도적이다: 실측 비용이 하루 30원(전체의 6.9%)로
# 작은 반면, V10(촉매 모멘텀)이 실현 9건으로 표본 기근 상태라 조회를 3분의 1로 줄이면
# 판정이 더 밀린다. V10이 끝나면 12로 내릴 것.
_CATALYST_BUDGET = {"date": None, "left": [CATALYST_DAILY_LOOKUPS]}


def _catalyst_budget_today() -> list:
    """오늘자 촉매 조회 예산(잔여 1칸 리스트). 날짜가 바뀌면 자동 리셋."""
    today = datetime.now().strftime("%Y-%m-%d")
    if _CATALYST_BUDGET["date"] != today:
        _CATALYST_BUDGET["date"] = today
        _CATALYST_BUDGET["left"] = [CATALYST_DAILY_LOOKUPS]
    return _CATALYST_BUDGET["left"]

# ── 추매(분할 진입) 짝 전략 — v3.191.0 ────────────────────────────────────
#
# [근거] scratch/shadow_addon_backtest.py로 청산 285건을 되감은 결과(2026-09-18).
# 지표는 Σ손익/Σ투입(투입자본 대비)이고, 랜덤 대조군(E)의 개선폭을 뺀 순증이다 —
# 무작위 진입에도 먹히는 개선은 전략 효과가 아니라 재현 산물이기 때문이다.
#
#   전략      무조건-4%2회   재진입-4%2회   근거유지-4%2회
#   A            +2.53p        -2.16p        +3.80p   ← 채택
#   F            +4.26p        +3.51p        +4.06p   ← 채택
#   D            +1.58p        +0.27p        +0.78p   ← 채택(약함)
#   C            +0.13p        -0.14p        +0.07p   ← 효과 없음, 제외
#
# [왜 '근거유지'인가] 진입 조건을 그대로 추매 조건으로 쓰면(=재진입형) A가 +2.53p →
# -2.16p로 뒤집힌다. 승률은 오히려 올랐는데(66.1%→67.9%) 수익이 떨어졌다 — 반등
# 초입에서 조건이 깨져 **평단을 낮추기 좋았던 자리를 놓쳤기** 때문이다.
# 추매는 "지금 새로 들어갈 자리인가"가 아니라 "들어간 근거가 무너졌는가"를 물어야 한다.
# 그래서 _thesis_intact는 '무너졌다는 증거'만 보고, 증거가 없으면 통과시킨다.
#
# [왜 불타기가 없나] 8개 전략 전부에서 악화됐다. 모멘텀 전략(F·G·H)에서도 그랬다.
# [왜 B·G·H가 없나] ML 예측·유료 촉매 검색은 과거 시점 복원이 안 돼 측정하지 못했다.
#
# ⚠️ 재현은 현금 제약을 무시해 추매에 공짜 자금을 준다 — 실전 개선폭은 이보다 작다.
#    그 차이를 재는 것이 이 짝 owner들의 존재 이유다(VERIFY.md V16).
SHADOW_ADDON = {
    "SHADOW_A2": {"base": "SHADOW_A", "trigger": -4.0, "max_adds": 2, "size": 1.0},
    "SHADOW_F2": {"base": "SHADOW_F", "trigger": -4.0, "max_adds": 2, "size": 1.0},
    "SHADOW_D2": {"base": "SHADOW_D", "trigger": -4.0, "max_adds": 2, "size": 1.0},
}

# ── 규칙 짝 (v3.197.0) — 원본과 **규칙 한 줄만** 다른 쌍둥이 ────────────────
# [추매 짝(SHADOW_ADDON)과 다른 점] 저쪽은 진입을 원본에 위임하고 '추매'만 다르다.
# 이쪽은 진입 규칙 자체의 한 조각을 바꿔 그 조각의 값을 잰다.
#
# SHADOW_C2 = C에서 `linked`(재료 있음) 판정만 '직전 3일 내 반복 등장은 안 셈'으로 바꿘 것.
# [왜] 실측(2026-09-29): 그 종목의 직전 등장이 1~3일 전이면 d7 -1.49%p·승률 40.8%,
#      15~45일 전이면 +0.68%p·50.1%. 며칠 연속 시나리오에 박히는 종목은 그냥 지금
#      뜨거운 종목이다. 재료합이 9,978 → 3,148로 줄지만 재료가 0이 되는 티커는 없다
#      (첫 등장은 남긴다).
# [왜 본선을 바로 안 고치나] 전체 픽의 73%가 반복분이라 C의 정의가 통째로 바뀌고,
#      C의 실측 근거(국내 승률 70.8%·p=0.0024)를 더는 인용할 수 없게 된다. 그리고 위
#      근거는 **사후 관찰**이라 진입 규칙으로 옮겼을 때 재현될지 모른다 — VERIFY.md V19.
# SHADOW_C3 = C에서 **시나리오 조건만** 뺀 것. 구간·과열배제·청산·사이징은 C와 공유한다.
# [왜] C의 실측 승률 70.8%가 '시나리오 덕'인지 '눌림 덕'인지 구분되지 않았다. A(순수 눌림목)와
#      비교하려 했지만 A는 눌림 조건 자체가 더 깐깐하다(bb<0.25·5일≤-3%·RSI<55 vs
#      bb≤0.35 or MA20근처·5일<5%) — 두 변수가 같이 달라져 답이 안 나온다.
#      C3는 시나리오 한 조각만 빼므로 C−C3 = 시나리오가 기여하는 값이다.
# [근거] 시나리오 명단 자체는 같은 시총·같은 날 종목보다 일관되게 나빴다(2026-09-30 실측:
#      d7 -6.6%p · d20 -7.3%p, 4개월 모두 음수). 그런데 그 명단을 쓰는 C는 최고 전략이다.
#      둘 다 참이려면 '눌림 조건이 명단의 해악을 상쇄하고도 남는다'여야 한다 — 이걸 잰다.
# SHADOW_C4 (v3.208.0) = C와 진입 규칙이 똑같고, 그날 시장 판단(market_judgment)이 '관망'인
#      시장에서만 신규 매수를 쉰다. 보유 청산은 C와 같다.
# [왜] 10월 급락(KOSPI 7,004→5,675) 동안 섀도우 국내 승률이 16%였다. 숫자 브레이크(지수 20일
#      모멘텀 -3%)는 너무 늦게 걸렸고, '빠진 날 = 매수 금지'도 답이 아니었다(고점 대비 -8% 이하
#      구간은 승률 46%). 원인을 보고 판단하는 AI가 실제로 조정과 붕괴를 가르는지 C−C4로 잰다.
SHADOW_RULEPAIR = {
    "SHADOW_C2": {"base": "SHADOW_C", "min_gap_days": 3},
    "SHADOW_C3": {"base": "SHADOW_C", "ignore_linked": True},
    "SHADOW_C4": {"base": "SHADOW_C", "judgment_brake": True},
}

# ── 학습형 트레이더 (v3.236.0) — 기간이 아니라 기준과 판단으로 판다 ─────────────────
# SHADOW_T = A와 **매수가 완전히 같고**, 매도만 기간 청산 대신 trader_exits가 매일 고르는
# 규칙(손절·본전 보호·추적 익절·익절·20일선 이탈 중 국면별 최적)을 따른다. 기간 청산은 없다.
# [왜] 사용자 요청(12-28): "기간에 얽매이지 말고 실제 트레이드처럼 기준과 판단으로 팔고,
#      승률 좋았던 걸 기준으로 계속 학습하라." A − T = 매도 방식의 효과(VERIFY.md V38).
# ⚠️ 이 owner는 위 '청산 규칙 통일 원칙'의 의도적 예외다 — G/H처럼 청산 자체가 측정 대상.
SHADOW_TRADER = {"SHADOW_T": {"base": "SHADOW_A"}}
TRADER_STOP_BLOCK = -5.0      # T가 이 이하로 판 종목은 EXIT_DAYS 동안 재진입 금지(손절 직후 되사기 방지)
# [v3.237.0] 사용자(12-30): "A뿐 아니라 전체적으로." → 매수도 학습한다. trader_exits가 매일
# 전략×매도 규칙을 채점해 '지금 먹히는' 전략(활성)을 고르고, T는 그 전략들의 매수 신호로 산 뒤
# **그 전략에 맞게 학습된 매도 규칙**으로 판다. 'base'(A)는 학습 기록이 아직 없을 때의 대체값.
# ⚠️ 이로써 A−T는 더 이상 '매도 효과'만이 아니다 — 비교 대상은 섀도우 전체·랜덤(E)이다(V38).


def _trader_via(buy_reason) -> str:
    """T 보유분이 어느 전략 신호로 샀는지 — buy_reason JSON의 via. 없으면 A(초기 보유분)."""
    import json as _json
    br = str(buy_reason or "")
    if " | {" in br and not br.startswith("{"):
        br = br.split(" | ", 1)[1]
    try:
        return _json.loads(br).get("via") or "SHADOW_A"
    except Exception:
        return "SHADOW_A"


def _trader_strategies(ctx: dict, cur) -> list:
    """오늘 국면에서 T가 따를 매수 전략들 (사이클당 1회 조회). 학습 기록이 없으면 A."""
    if "trader_strats" not in ctx:
        try:
            import trader_exits as _tx
            g = _tx.regime_on(datetime.now().strftime("%Y-%m-%d") + " 23:59")
            if _tx.strategy_policy(cur):
                ctx["trader_strats"] = _tx.active_strategies(g, cur)
            else:
                ctx["trader_strats"] = [SHADOW_TRADER["SHADOW_T"]["base"]]
        except Exception as e:
            logger.error(f"[shadow] T 전략 조회 실패: {e}")
            ctx["trader_strats"] = []
    return ctx["trader_strats"]

SHADOWS = ("SHADOW_A", "SHADOW_B", "SHADOW_C", "SHADOW_D", "SHADOW_E", "SHADOW_F",
           "SHADOW_G", "SHADOW_H") + tuple(SHADOW_ADDON) + tuple(SHADOW_RULEPAIR) + tuple(SHADOW_TRADER)

# ── 시장 '관망' 브레이크 (v3.221.0) ──────────────────────────────────────────
# 그날 시장 판단이 '관망'이면 신규 매수를 쉰다. 단 **재료(시나리오 등장) + 저점·무릎 자리
# (볼린저 하단권 또는 20일선 -3~+1%) + 급등 아님(5일 < +5%)**이면 예외로 산다.
# [왜] 9/28~10/16 폭락장에서 섀도우가 하루 30~60건씩 계속 샀고, 그 구간 매수 500여 건의
#      승률이 15~16%(평균 -5~-10%)였다. 13개 전략이 전부 무너졌고 랜덤(E)도 7% —
#      전략이 아니라 '나쁜 장에서도 산 것'이 원인이었다(10-30 실측). 사용자 요청:
#      "재료가 있고 저점·무릎이면 사는 게 맞고, 아니면 쉬자."
# [제외] C 계열(C·C2·C3)은 C4(예외 없는 브레이크)의 대조군이고 서로가 규칙 한 줄 짝이라
#      손대면 기존 비교가 깨진다. E는 '운이냐 실력이냐'를 가리는 눈금자라 그대로 둔다.
#      추매 짝(A2·D2·F2)은 원본과 같이 걸린다 — 진입이 같아야 차이가 '추매'만 남는다.
_BRAKE_FREE = ("SHADOW_C", "SHADOW_C2", "SHADOW_C3", "SHADOW_C4", "SHADOW_E")
JUDGMENT_BRAKE_OWNERS = tuple(o for o in SHADOWS if o not in _BRAKE_FREE)


def _brake_exception(ind: dict, tk: str, ctx: dict) -> bool:
    """'관망' 날에도 살 만한가 — 재료가 있고, 저점·무릎이고, 이미 뛰지 않았을 때."""
    bb = ind.get("bb_pctb"); m5 = ind.get("mom_5"); ma20d = ind.get("ma20_dist")
    linked = int((ctx or {}).get("scenario_map", {}).get(tk, 0)) > 0
    zone = ((bb is not None and bb <= 0.35)
            or (ma20d is not None and -3.0 <= ma20d <= 1.0))
    not_hot = m5 is None or m5 < 5.0
    return linked and zone and not_hot

# 전략별 타임스탑 (미지정은 EXIT_DAYS). G만 예외인 이유는 모듈 docstring 참조.
_EXIT_DAYS_BY_OWNER = {"SHADOW_G": EXIT_DAYS_FAST}
# 짝 전략의 청산은 원본과 같아야 한다 — 추매 효과만 남기려면 다른 변수를 건드리면 안 된다.
for _a, _c in SHADOW_ADDON.items():
    if _c["base"] in _EXIT_DAYS_BY_OWNER:
        _EXIT_DAYS_BY_OWNER[_a] = _EXIT_DAYS_BY_OWNER[_c["base"]]
# 규칙 짝도 마찬가지 — 청산이 다르면 두 owner의 차이가 '그 규칙 한 줄'이 아니게 된다.
for _a, _c in SHADOW_RULEPAIR.items():
    if _c["base"] in _EXIT_DAYS_BY_OWNER:
        _EXIT_DAYS_BY_OWNER[_a] = _EXIT_DAYS_BY_OWNER[_c["base"]]


def _exit_days(owner: str) -> int:
    return _EXIT_DAYS_BY_OWNER.get(owner, EXIT_DAYS)


# 매수 시 텔레그램으로 알릴 전략. G/H는 사용자 실제 패턴의 전향 검증(VERIFY.md V10)이라
# "매수가 나오는지"부터가 관측 대상이다. 나머지 섀도우는 하루 수십 건이라 알리지 않는다.
NOTIFY_OWNERS = ("SHADOW_G", "SHADOW_H")


def _conn():
    from db import get_db_conn
    return get_db_conn()


def _notify_buy(owner: str, ticker: str, name: str, market: str, price: float, note: str):
    """검증 대상 섀도우가 매수하면 텔레그램으로 알린다. 실패해도 매매에는 영향 없음."""
    try:
        from telegram_bot import send_message
        tag = "3거래일 청산" if owner == "SHADOW_G" else "7거래일 청산"
        unit = "원" if market == "국내" else "달러"
        send_message(
            f"🧪 섀도우 {owner[-1]} 매수 ({tag})\n"
            f"{name}({ticker}) {price:,.0f}{unit}\n"
            f"근거: {str(note)[:160]}\n\n"
            f"※ 가상매매입니다. 촉매 모멘텀 전략 검증용 — /performance 섀도우 리그에서 확인."
        )
    except Exception as e:
        logger.error(f"[shadow] 매수 알림 실패 {owner}/{ticker}: {e}")


def _fee(market: str) -> float:
    return 0.21 if market == "국내" else 0.15   # 왕복 수수료+거래세 %


def _cash(cur, owner: str) -> float:
    cur.execute("SELECT balance FROM virtual_balances WHERE owner=?", (owner,))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT OR REPLACE INTO virtual_balances (owner, balance, updated_time) VALUES (?, ?, ?)",
                    (owner, SHADOW_START_CASH, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        return SHADOW_START_CASH
    return float(row["balance"])


def _set_cash(cur, owner: str, amount: float):
    cur.execute("INSERT OR REPLACE INTO virtual_balances (owner, balance, updated_time) VALUES (?, ?, ?)",
                (owner, float(amount), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))


def _holdings(cur, owner: str) -> list:
    cur.execute("SELECT ticker, name, quantity, buy_price, updated_time, buy_reason, "
                "add_count, first_buy_price, add_log, peak_price FROM portfolio WHERE UPPER(owner)=?",
                (owner.upper(),))
    return [dict(r) for r in cur.fetchall()]


def _today_buys(cur, owner: str) -> int:
    cur.execute("SELECT COUNT(*) AS n FROM portfolio WHERE UPPER(owner)=? AND substr(updated_time,1,10)=?",
                (owner.upper(), datetime.now().strftime("%Y-%m-%d")))
    row = cur.fetchone()
    return int(row["n"] if row else 0)


def _is_new_catalyst(prev_reason: str, cs: dict) -> bool:
    """차단 당시의 매수 근거(prev_reason)와 지금 촉매(cs)가 다른 재료인지 (v3.160.0).

    같은 재료면 False(계속 차단), 새 재료면 True(재진입 허용).
    휴리스틱이다 — 촉매 문장의 앞부분이 그대로 들어 있거나, 유형과 테마가 모두 같으면
    같은 재료로 본다. 애매하면 **차단 유지(False) 쪽으로 기운다**: 잘못 풀어주면 같은
    손실을 반복하지만, 잘못 막으면 기회 하나를 놓칠 뿐이라 손실 비대칭이 크다.
    """
    prev = str(prev_reason or "")
    cat = str(cs.get("catalyst") or "").strip()
    if not cat:
        return False                      # 촉매를 못 읽으면 새 재료라고 볼 수 없다
    if not prev:
        return True                       # 비교 대상이 없으면 새 재료로 본다
    if cat[:20] and cat[:20] in prev:
        return False                      # 같은 문장 → 같은 재료
    ctype = str(cs.get("catalyst_type") or "").strip()
    theme = str(cs.get("theme") or "").strip()
    if ctype and theme and ctype in prev and theme[:10] in prev:
        return False                      # 유형·테마가 모두 같으면 같은 재료로 본다
    return True


def _blocked_reentry(cur, owner: str) -> dict:
    """재진입 금지 종목 → {티커: 그때의 매수 근거} (v3.160.0).

    [왜] 2026-09-08 실측: SHADOW_H가 빛과전자(069540)를 14:06에 -23.24%로 재난 손절하고
    **1분 뒤 14:07에 같은 값에 다시 사서** 또 -23.24%를 맞았다. 같은 종목에서 손실을
    두 번 낸 것이다. held 집합은 사이클 시작 시점의 보유분만 담아서, 매도된 종목은
    다음 사이클에 아무 제약 없이 다시 후보가 된다.

    규칙 두 가지:
      · 같은 날 청산한 종목은 그날 재진입 금지 — 청산 규칙(타임스탑·손절)의 의미를 지킨다.
      · 재난 손절(-20% 이하)한 종목은 EXIT_DAYS 동안 금지 — 그 종목은 진입 근거가
        무너진 상태이고, 급락 중에 다시 들어가면 손실만 반복된다.

    [v3.160.0 예외] G/H는 **그때와 다른 새 촉매**가 확인되면 재진입을 허용한다.
    "손절 직후 극호재가 나올 수 있지 않나"는 지적이 타당하기 때문이다. 다만 같은
    재료로 다시 들어가는 것(실측: 빛과전자를 같은 촉매로 1분 뒤 재매수)은 계속 막는다.
    판단은 _is_new_catalyst가 하고, 그 근거로 여기서 buy_reason을 함께 돌려준다.
    """
    from datetime import datetime as _dt
    try:
        cur.execute(
            """SELECT ticker, sell_date, profit_pct, buy_reason FROM trade_history
               WHERE UPPER(owner)=? AND sell_date >= date('now', ?)""",
            (owner.upper(), f"-{EXIT_DAYS} day"))
        rows = cur.fetchall()
    except Exception as e:
        logger.error(f"[shadow] 재진입 금지 조회 실패 {owner}: {e}")
        return set()

    today = _dt.now().strftime("%Y-%m-%d")
    blocked = {}
    for r in rows:
        tk = str(r["ticker"])
        sold_on = str(r["sell_date"] or "")[:10]
        try:
            pct = float(r["profit_pct"] or 0)
        except (TypeError, ValueError):
            pct = 0.0
        stopped = owner.upper() in SHADOW_TRADER and pct <= TRADER_STOP_BLOCK
        if sold_on == today or pct <= EXIT_DISASTER or stopped:
            # 차단 사유와 함께, 그때 어떤 근거로 들어갔었는지(buy_reason)를 남긴다.
            # G/H는 '그때와 다른 새 재료'면 재진입을 허용하므로 비교 대상이 필요하다.
            blocked[tk] = str(r["buy_reason"] or "")
    return blocked


def _buy(cur, owner: str, tk: str, name: str, market: str, price: float, qty: int, note: str,
         usdkrw: float, add_to: dict | None = None):
    """신규 매수. add_to가 주어지면 **추매**로 기존 보유에 누적한다.

    [v3.191.0] 종전에는 INSERT OR REPLACE로 수량을 통째로 덮어썼다. 호출부에
    `tk in held` 가드가 있어 실제 버그로 터진 적은 없지만, 추매를 넣으면서 그 가드를
    푸는 순간 **직전 보유가 조용히 사라지는** 형태가 된다. 그래서 가드를 풀기 전에
    이쪽을 먼저 고친다.
    추매 시 buy_price는 평단이 되고, 첫 진입가·회차는 별도 컬럼에 남긴다 —
    사후에 "몇 회차 추매가 유효했나"를 재려면 그 값이 있어야 한다.
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cost = price * qty * (1 + (0.00015 if market == "국내" else 0.0007))
    if market == "미국":
        cost *= usdkrw
    cash = _cash(cur, owner)
    if cash < cost or qty < 1:
        return False
    _set_cash(cur, owner, cash - cost)

    if add_to:
        old_qty = float(add_to.get("quantity") or 0)
        old_avg = float(add_to.get("buy_price") or 0)
        new_qty = old_qty + qty
        new_avg = ((old_avg * old_qty) + (float(price) * qty)) / new_qty if new_qty > 0 else old_avg
        first = add_to.get("first_buy_price") or old_avg
        log = (str(add_to.get("add_log") or "") + " | " if add_to.get("add_log") else "")
        log += f"{now[:10]} @{float(price):,.0f}x{qty}"
        cur.execute(
            """UPDATE portfolio SET quantity=?, buy_price=?, add_count=COALESCE(add_count,0)+1,
                   first_buy_price=?, add_log=? WHERE UPPER(owner)=? AND ticker=?""",
            (new_qty, new_avg, float(first), log[:500], owner.upper(), tk))
        return True

    cur.execute(
        """INSERT OR REPLACE INTO portfolio (owner, ticker, name, quantity, buy_price, rating,
               updated_time, trade_source, trade_type, buy_reason, add_count, first_buy_price, add_log)
           VALUES (?, ?, ?, ?, ?, ?, ?, '섀도우', '가상', ?, 0, ?, NULL)""",
        (owner, tk, name, qty, float(price), f"섀도우 자동 매수 ({owner})", now, note, float(price)))
    try:   # 상황 기록(v3.233.0) — 신규 매수만(추매 제외). 메모리 큐에 넣기만 한다.
        import situation_log as _sl
        _sl.enqueue("shadow", tk, name, "kr" if market == "국내" else "us", ref=owner)
    except Exception:
        pass
    return True


def _thesis_intact(owner: str, ind: dict, tk: str, ctx: dict) -> tuple:
    """추매 시점에 **들어간 근거가 무너졌는가**를 본다 → (담아도 되나, 사유).

    진입 조건(_wants_buy)과 다른 물음이다. 진입은 "지금 새로 들어갈 자리인가",
    추매는 "이미 들어간 이유가 아직 유효한가"를 묻는다. 둘을 같은 식으로 쓰면
    실측상 A가 +2.53p → -2.16p로 뒤집힌다(SHADOW_ADDON 주석 참조).
    그래서 '무너졌다는 증거'만 보고, 증거가 없으면 통과시킨다.

    ⚠️ scratch/shadow_addon_backtest.py의 _thesis_ok와 동일하게 유지할 것 —
       어긋나면 위 주석의 수치를 이 코드의 근거로 인용할 수 없게 된다.
    """
    m5 = ind.get("mom_5"); rsi = ind.get("rsi"); ma20d = ind.get("ma20_dist")
    base = SHADOW_ADDON.get(owner, {}).get("base", owner)

    # 공통 가드 — 추세가 통째로 무너지면 어느 전략이든 금지. 무한 물타기를 막는 선이다.
    if ma20d is not None and float(ma20d) < -10.0:
        return False, f"20일선 {ma20d}% 이탈 — 눌림이 아니라 붕괴"

    if base == "SHADOW_A":
        if rsi is not None and float(rsi) <= 25.0:
            return False, f"RSI {rsi} 투매 국면"
        return True, "눌림 유지"
    if base == "SHADOW_F":
        if m5 is not None and float(m5) <= 0.0:
            return False, f"5일 모멘텀 {m5}% — 근거 소멸"
        return True, f"모멘텀 유지(5일 {m5}%)"
    if base == "SHADOW_D":
        # 수급이 **이탈했다는 증거**가 있을 때만 막는다. 랭킹에 없는 날은
        # 모르는 것이지 이탈한 게 아니다(스냅샷이 매일 있지 않다).
        if ctx.get("supply_loaded") and tk not in ctx.get("supply_set", set()):
            return False, "수급 상위 이탈"
        return True, "수급 유지"
    return True, "근거 유지"


def _sell(cur, owner: str, h: dict, market: str, price: float, reason: str, usdkrw: float):
    qty = float(h["quantity"]); bp = float(h["buy_price"]); sp = float(price)
    buy_fee = 0.00015 if market == "국내" else 0.0007
    sell_fee = 0.00195 if market == "국내" else 0.0008
    invested = bp * qty * (1 + buy_fee)
    returned = sp * qty * (1 - sell_fee)
    profit = returned - invested
    pct = (profit / invested * 100) if invested > 0 else 0.0
    revenue = returned * (usdkrw if market == "미국" else 1.0)
    _set_cash(cur, owner, _cash(cur, owner) + revenue)
    # buy_reason에 진입 시점 컨텍스트(JSON)가 실려 있음 — 전략×상황 합성 분석의 원료.
    cur.execute(
        """INSERT INTO trade_history (owner, sell_date, ticker, name, quantity, buy_price, sell_price,
               profit, profit_pct, result, learning_point, trade_source, trade_type, buy_date, buy_reason,
               add_count, first_buy_price, add_log)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '섀도우', '가상', ?, ?, ?, ?, ?)""",
        (owner, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), h["ticker"], h["name"], qty, bp, sp,
         profit, pct, "수익" if profit >= 0 else "손실", reason, str(h.get("updated_time") or ""),
         str(h.get("buy_reason") or ""),
         int(h.get("add_count") or 0), h.get("first_buy_price"), h.get("add_log")))
    cur.execute("DELETE FROM portfolio WHERE UPPER(owner)=? AND ticker=?", (owner.upper(), h["ticker"]))
    return pct


def _price_of(tk: str, market: str):
    try:
        if market == "국내":
            from data_kr import get_kr_stock_price
            return float((get_kr_stock_price(tk) or {}).get("price", 0))
        from data import get_us_stock_detail
        return float((get_us_stock_detail(tk) or {}).get("price", 0))
    except Exception:
        return 0.0


def _ext_price_of(tk: str) -> float:
    """[v3.205.0] 프리·애프터마켓 가격 — 토스 체결가가 **방금(15분 안) 체결된 값**일 때만.

    국내는 넥스트레이드 미상장 종목, 미국은 장외 거래가 없는 종목이면 토스가 직전
    정규장 종가를 그대로 준다. 그 값으로 손절하면 '움직이지 않은 가격'에 판 셈이 되므로
    0을 돌려 이번 사이클은 건너뛴다(다음 정규장에서 평소대로 판정).
    """
    try:
        from toss_api import get_quotes
        from zoneinfo import ZoneInfo
        q = get_quotes([tk]).get(tk)
        if not q or q[0] <= 0 or not q[1]:
            return 0.0
        ts = datetime.fromisoformat(q[1])
        age = (datetime.now(ZoneInfo("Asia/Seoul")) - ts).total_seconds()
        return float(q[0]) if -60 <= age <= 900 else 0.0   # -60: 시계 오차 허용
    except Exception:
        return 0.0


def _wants_buy(owner: str, ind: dict, tk: str = "", ctx: dict = None,
               blocked_reason: str = None) -> tuple:
    """전략별 매수 판정 → (매수여부, 사이징 배수, 근거 한 줄). ctx: 사이클 공용 컨텍스트.

    blocked_reason: 재진입 차단 종목이면 그때의 매수 근거. G/H만 '새 촉매'일 때 통과시킨다."""
    # 짝(추매) 전략은 진입 판정을 원본에 위임한다 — 진입이 원본과 어긋나면
    # 두 owner의 차이가 '추매 효과'가 아니게 된다.
    if owner in SHADOW_ADDON:
        owner = SHADOW_ADDON[owner]["base"]
    if owner in SHADOW_TRADER:          # T도 매수는 원본(A)과 같아야 차이가 '매도'만 남는다
        owner = SHADOW_TRADER[owner]["base"]

    bb =ind.get("bb_pctb"); m5 = ind.get("mom_5"); vr = ind.get("vol_ratio")
    rsi = ind.get("rsi"); ml7 = ind.get("ml_d7"); ma20d = ind.get("ma20_dist")
    if owner == "SHADOW_A":
        # 순수 눌림목 — 실측 승률 62~71% 구간의 기계적 재현
        ok = (bb is not None and bb < 0.25 and m5 is not None and m5 <= -3
              and (vr is None or vr < 2.0) and (rsi is None or rsi < 55))
        return ok, 1.0, f"눌림목 규칙(bb {bb}·5일 {m5}%·거래량 {vr}배)"
    if owner == "SHADOW_B":
        # ML 순종 — 7일 확률 55%+만, 확률만큼 사이징
        ok = ml7 is not None and ml7 >= 55.0
        mult = 1.0 + min(0.5, max(0.0, ((ml7 or 55) - 55) / 20.0)) if ok else 1.0
        return ok, mult, f"ML d7 {ml7}%"
    # 규칙 짝은 base로 판정한다 — 짝을 추가할 때마다 이 튜플을 손대야 하면 반드시 잊는다
    # (실측: C3를 SHADOW_RULEPAIR에만 넣고 여기 빠뜨려 전부 매수 False가 됐다).
    if owner == "SHADOW_C" or SHADOW_RULEPAIR.get(owner, {}).get("base") == "SHADOW_C":
        # 이슈×구간 — 재료(최근 시나리오 등장)가 있는 종목이 지지 구간에 왔을 때만.
        # C2는 재료 맵만 다르다(직전 3일 내 반복 등장 제외). 나머지 조건은 공유해야
        # 두 owner의 차이가 '그 한 줄' 밖으로 새지 않는다.
        _cfg = SHADOW_RULEPAIR.get(owner, {})
        _gap = int(_cfg.get("min_gap_days") or 0)
        _key = f"scenario_map_gap{_gap}" if _gap > 0 else "scenario_map"
        linked = int((ctx or {}).get(_key, {}).get(tk, 0)) > 0
        if _cfg.get("ignore_linked"):
            linked = True          # C3 — 시나리오 조건을 통째로 면제한다
        zone = ((bb is not None and bb <= 0.35)
                or (ma20d is not None and -3.0 <= ma20d <= 1.0))
        not_hot = m5 is None or m5 < 5.0   # 급등 중 재료주 추격 배제
        ok = linked and zone and not_hot
        _tag = ("(시나리오 면제)" if _cfg.get("ignore_linked")
                else f"(반복제외 {_gap}일)" if _gap else "")
        return ok, 1.0, f"이슈연관×지지구간{_tag}(bb {bb}·MA20 {ma20d}%·5일 {m5}%)"
    if owner == "SHADOW_D":
        # 수급 추종 — 외국인·기관 순매수 상위(KR)면 매수, 과열만 배제
        in_supply = tk in (ctx or {}).get("supply_set", set())
        not_hot = (m5 is None or m5 < 10.0) and (rsi is None or rsi < 70)
        ok = in_supply and not_hot
        return ok, 1.0, f"외인·기관 순매수 상위(5일 {m5}%·RSI {rsi})"
    if owner == "SHADOW_E":
        # 랜덤 베이스라인 — 날짜+티커 시드 결정론 난수 (같은 날 재스캔해도 판정 불변)
        import hashlib
        seed = int(hashlib.md5(f"{datetime.now():%Y-%m-%d}{tk}".encode()).hexdigest()[:8], 16)
        ok = (seed % 100) < 12   # 후보의 약 12% 무작위 매수
        return ok, 1.0, "랜덤 대조군"
    if owner == "SHADOW_F":
        # 모멘텀 추격 — 5일 +10%↑ 강세주만 (다른 전략이 금지하는 구간의 확인사살)
        ok = m5 is not None and m5 >= 10.0
        return ok, 1.0, f"모멘텀 추격(5일 {m5}%)"
    if owner in ("SHADOW_G", "SHADOW_H"):
        # 촉매 모멘텀 — 오르고 있으면서 '강한 촉매'가 검색으로 확인된 종목만.
        # 두 전략의 진입은 완전히 동일하다(청산만 G=3거래일 / H=기존 10일).
        # 순서가 중요하다: 값싼 모멘텀 필터를 먼저 통과시킨 뒤에만 유료 검색을 부른다.
        if m5 is None or not (CATALYST_MOM_LO <= m5 <= CATALYST_MOM_HI):
            return False, 1.0, ""
        cs = (ctx or {}).get("catalyst_cache", {}).get(tk)
        if cs is None:
            budget = (ctx or {}).get("catalyst_budget")
            if budget is not None and budget[0] <= 0:
                return False, 1.0, "촉매 조회 한도 소진"
            try:
                from ai_engine import catalyst_strength
                cs = catalyst_strength(tk, (ctx or {}).get("name_map", {}).get(tk, ""),
                                       "국내" if tk.isdigit() else "미국") or {}
            except Exception as e:
                logger.error(f"[shadow] 촉매 판정 실패 {tk}: {e}")
                cs = {}
            (ctx or {}).setdefault("catalyst_cache", {})[tk] = cs
            if budget is not None:
                budget[0] -= 1
        # [V10 분모 보존 v3.149.0] 판정 결과를 캐시와 별개로 영구 기록한다.
        # ai_cache는 TTL 12시간 + 만료 시 읽는 즉시 삭제라 하루 만에 증발하는데,
        # V10은 "판정했지만 사지 않은 종목"(대조군)과의 비교가 본체라 그 행이 분모다.
        # G와 H가 같은 종목을 볼 때는 (날짜,종목) UNIQUE로 첫 판정만 남는다.
        try:
            from db import log_catalyst_verdict
            # 사이클 커서를 넘겨 같은 커넥션에 쓴다 — 별도 커넥션이면 사이클이 열어둔
            # 쓰기 트랜잭션과 부딪혀 'database is locked'로 유실된다(v3.152.0).
            log_catalyst_verdict(tk, (ctx or {}).get("name_map", {}).get(tk, ""),
                                 "국내" if tk.isdigit() else "미국", m5, cs, "shadow_gh",
                                 cur=(ctx or {}).get("cur"))
            _c = (ctx or {}).get("cur")
            if _c is not None:
                _c.connection.commit()      # 판정 기록도 바로 커밋 (락 보유 최소화)
        except Exception as e:
            logger.error(f"[shadow] 촉매 판정 기록 실패 {tk}: {e}")
        ok = bool(cs.get("found")) and str(cs.get("strength", "")) == "강"
        # 차단 종목이라면 '그때와 다른 새 재료'일 때만 통과시킨다 (v3.160.0)
        if ok and blocked_reason is not None and not _is_new_catalyst(blocked_reason, cs):
            return False, 1.0, "재진입 보류 — 차단 당시와 같은 재료"
        return ok, 1.0, (f"촉매모멘텀(5일 {m5}%·{cs.get('catalyst_type','?')}"
                         f"·{str(cs.get('theme',''))[:20]}) {str(cs.get('catalyst',''))[:60]}")
    return False, 1.0, ""


def run_shadow_cycle(candidates: list, kr_open: bool, us_open: bool, force: bool = False,
                     usdkrw: float = 1450.0, regimes: dict = None,
                     kr_ext: bool = False, us_ext: bool = False) -> dict:
    """1주기 섀도우 운용 — 메인 스캔 직후 호출. candidates: 메인 루프가 수집한
    [{ticker, name, market, price, ind}] (ind = decision._indicators, ml_d7 포함).
    regimes: {'국내': '공격/중립/수비', '미국': ...} — 진입 컨텍스트 기록용.
    kr_ext/us_ext: 프리·애프터마켓 시간대 [v3.205.0] — **청산 판정만** 돈다.
    매수는 정규장(kr_open/us_open)에서만 한다(가격 소스·호가 공백 검증 전)."""
    out = {}
    conn = _conn(); cur = conn.cursor()
    # 사이클 공용 컨텍스트 — C(이슈 연관 맵)·D(수급 상위 집합) 판정용, 사이클당 1회 로드
    ctx = {"scenario_map": {}, "supply_set": set(),
           # G/H 전용 — 촉매 검색은 유료라 사이클 내 캐시 + 하루 예산으로 통제한다.
           # 예산은 모듈 전역(_catalyst_budget_today)이라 사이클을 넘겨 이어진다.
           # (ai_engine.catalyst_strength 자체도 (종목,날짜) 캐시를 갖지만, 그건 DB 왕복이라
           #  같은 사이클에서 G와 H가 같은 종목을 볼 때의 중복까지는 못 막는다.)
           "catalyst_cache": {}, "catalyst_budget": _catalyst_budget_today(),
           "cur": cur,          # 촉매 판정 기록을 같은 커넥션에 쓰기 위함 (락 회피)
           "name_map": {str(c.get("ticker") or ""): (c.get("name") or "") for c in (candidates or [])}}
    try:
        from db import load_scenario_stocks_set
        ctx["scenario_map"] = load_scenario_stocks_set() or {}
        # 규칙 짝(C2)용 — 직전 3일 내 반복 등장을 재료로 세지 않은 맵. 0.03초·과금 0.
        for _p, _cfg in SHADOW_RULEPAIR.items():
            _gap = int(_cfg.get("min_gap_days") or 0)
            if _gap > 0:
                ctx[f"scenario_map_gap{_gap}"] = load_scenario_stocks_set(min_gap_days=_gap) or {}
    except Exception as e:
        logger.error(f"[shadow] 시나리오 맵 로드 실패: {e}")
    # C4용 그날 시장 판단 — {'국내': '관망', ...}. 판단이 없으면 빈 dict라 C와 똑같이 산다.
    try:
        from market_judgment import today_stances
        ctx["stances"] = today_stances()
    except Exception as e:
        ctx["stances"] = {}
        logger.error(f"[shadow] 시장 판단 로드 실패: {e}")
    if kr_open or force:
        try:
            from data_kr import get_kr_frgn_inst_rank
            _sup = (get_kr_frgn_inst_rank("J", 30, "buy") or []) + (get_kr_frgn_inst_rank("Q", 30, "buy") or [])
            ctx["supply_set"] = {str(s.get("종목코드", "")).strip().zfill(6) for s in _sup if s.get("종목코드")}
            # 매수 기록에 '무슨 수급이었나'를 남기려고 수량도 들고 간다 (v3.224.0)
            ctx["supply_info"] = {str(s.get("종목코드", "")).strip().zfill(6):
                                  {"frgn": int(s.get("외국인순매수") or 0), "orgn": int(s.get("기관순매수") or 0)}
                                  for s in _sup if s.get("종목코드")}
            ctx["supply_loaded"] = bool(ctx["supply_set"])   # 비었으면 '모름'이지 '이탈'이 아니다
        except Exception as e:
            logger.error(f"[shadow] 수급 랭킹 로드 실패: {e}")
    # [v3.155.0] 쓰기가 생길 때마다 즉시 커밋한다.
    # 이 루프는 _price_of(네트워크 조회)를 매 보유 종목마다 부르는데, 예전에는 owner 루프가
    # 끝나야 커밋해서 **쓰기 트랜잭션이 네트워크 대기 구간을 통째로 물고 있었다**.
    # SQLite는 WAL이라도 writer가 하나뿐이라 그동안 다른 모든 쓰기가 막힌다 — 실측으로
    # log_ml_sample·agent scan 로깅이 database is locked로 무더기 실패했고, 사용자가
    # 즐겨찾기를 추가하려다 30초를 넘겨 브라우저가 요청을 끊었다(AbortError).
    # 각 매수/매도는 서로 독립적이라 건건이 커밋해도 의미가 달라지지 않는다.
    try:
        today = datetime.now()
        for owner in SHADOWS:
            summary = {"sell": 0, "buy": 0}
            # 1) 보유 청산 판정 (결정론: 손절 -5 / 익절 +8 / 10일 타임스탑)
            for h in _holdings(cur, owner):
                tk = str(h["ticker"])
                market = "국내" if tk.isdigit() else "미국"
                regular = force or (kr_open if market == "국내" else us_open)
                ext = (kr_ext if market == "국내" else us_ext) and not regular
                if not (regular or ext):
                    continue
                # 장외는 방금 체결된 토스 가격만 쓴다 — 아니면 0이라 아래에서 건너뛴다
                px = _price_of(tk, market) if regular else _ext_price_of(tk)
                if px <= 0 or not h.get("buy_price"):
                    continue
                net = (px - float(h["buy_price"])) / float(h["buy_price"]) * 100.0 - _fee(market)
                held_days = 0
                try:
                    held_days = (today - datetime.strptime(str(h["updated_time"])[:10], "%Y-%m-%d")).days
                except Exception:
                    pass
                reason = None
                if owner in SHADOW_TRADER:
                    # 학습형 — 기간은 보지 않는다. 오늘 국면의 학습 규칙 + 산 뒤 최고가로 판단.
                    try:
                        import trader_exits as _tx
                        if "trader_rule" not in ctx:
                            ctx["trader_rule"] = _tx.rule_for_today(cur)
                        _g, _rk, _rule = ctx["trader_rule"]
                        # [v3.237.0] 어느 전략 신호로 샀는지(via)에 맞는 매도 규칙. 기록이 없는
                        # 초기 보유분(12-28~30)은 A 신호로 산 것이다.
                        _via = _trader_via(h.get("buy_reason"))
                        _rk, _rule = _tx.rule_for_strategy(_via, _g, cur)
                        bp = float(h["buy_price"])
                        peak = max(float(h.get("peak_price") or bp), bp)
                        _now = datetime.now()
                        near_close = market == "국내" and (_now.hour, _now.minute) >= (15, 0)
                        _ma = _tx.ma20_of(tk) if (near_close and _rule.get("ma20") is not None) else None
                        reason = _tx.exit_reason(_rk, _rule, _g, bp, px, peak, ma20=_ma,
                                                 near_close=near_close)
                        if not reason and px > peak:
                            cur.execute("UPDATE portfolio SET peak_price=? WHERE UPPER(owner)=? AND ticker=?",
                                        (float(px), owner.upper(), tk))
                            conn.commit()
                        elif reason:
                            reason += f" · {_via.replace('SHADOW_', '')} 신호로 산 것 · {held_days}일 보유"
                    except Exception as e:
                        logger.error(f"[shadow] T 매도 판정 실패 {tk}: {e}")
                        if net <= EXIT_DISASTER:
                            reason = f"재난 손절 {net:+.2f}% (판정 오류 중 안전장치)"
                elif net <= EXIT_DISASTER:
                    reason = f"재난 손절 {net:+.2f}% (상폐급 폭락 차단)"
                elif held_days >= _exit_days(owner):
                    reason = (f"기간만료 청산 {held_days}일/{_exit_days(owner)}일 ({net:+.2f}%) "
                              f"— 근거를 끝까지 지켜본 결과")
                if reason:
                    if ext:
                        reason += " [장외 체결가]"
                    _sell(cur, owner, h, market, px, reason, usdkrw)
                    conn.commit()      # 즉시 커밋 — 위 주석 참조
                    summary["sell"] += 1
            # 2) 신규 매수 판정 — 메인 스캔이 수집한 후보 재사용 (다운로드 0)
            held_rows = {str(h["ticker"]): h for h in _holdings(cur, owner)}
            held = set(held_rows)
            # 짝(추매) 전략만 보유 종목을 후보에 남긴다. 등록 안 된 owner는 종전과
            # 완전히 동일하게 동작한다 — 몇 달 쌓인 기존 표본을 오염시키지 않기 위함이다.
            addon = SHADOW_ADDON.get(owner)
            blocked = _blocked_reentry(cur, owner)   # 손절·당일청산 종목 재진입 차단
            buys_left = SHADOW_DAILY_BUY_CAP - _today_buys(cur, owner)
            for c in candidates:
                if buys_left <= 0:
                    break
                tk = str(c.get("ticker") or "")
                if not tk:
                    continue
                add_to = None
                if tk in held:
                    if not addon:
                        continue                      # 기존 전략 — 종전 그대로 건너뛴다
                    h = held_rows.get(tk) or {}
                    if int(h.get("add_count") or 0) >= addon["max_adds"]:
                        continue                      # 추매 한도 소진
                    _bp = float(h.get("buy_price") or 0)
                    _px = float(c.get("price") or 0)
                    if _bp <= 0 or _px <= 0:
                        continue
                    if (_px - _bp) / _bp * 100.0 > addon["trigger"]:
                        continue                      # 아직 트리거 가격이 아님
                    ok_t, why_t = _thesis_intact(owner, c.get("ind") or {}, tk, ctx)
                    if not ok_t:
                        continue                      # 근거가 무너졌다 — 담지 않는다
                    add_to = h
                # 차단 종목: G/H만 '새 촉매' 판정 기회를 준다(아래 _wants_buy에서 최종 판단).
                if tk in blocked and owner not in ("SHADOW_G", "SHADOW_H"):
                    continue
                _mkt = c.get("market") or ("국내" if tk.isdigit() else "미국")
                # 개장 게이트 — 후보는 메인 루프에서 이미 걸러지지만 방어적으로 재확인
                if not force and ((_mkt == "국내" and not kr_open) or (_mkt == "미국" and not us_open)):
                    continue
                # C4 — 그날 시장 판단이 '관망'인 시장은 신규 매수만 쉰다(추매·청산과 무관)
                if (SHADOW_RULEPAIR.get(owner, {}).get("judgment_brake")
                        and ctx.get("stances", {}).get(_mkt) == "관망"):
                    continue
                ind = c.get("ind") or {}
                # '관망' 브레이크 — 유료 촉매 검색(G/H) 전에 거른다. 추매는 원본 진입의 연장이라 제외.
                _brake_ex = False
                if (owner in JUDGMENT_BRAKE_OWNERS and not add_to
                        and ctx.get("stances", {}).get(_mkt) == "관망"):
                    if not _brake_exception(ind, tk, ctx):
                        continue
                    _brake_ex = True
                _via = None
                if owner in SHADOW_TRADER:
                    # [v3.237.0] 학습형 — '지금 먹히는' 전략들의 매수 신호 중 하나라도 나오면 산다.
                    # 학습 표본이 국내뿐이라 국내만 산다. 먹히는 전략이 없으면 쉰다.
                    if _mkt != "국내":
                        continue
                    ok = False
                    for _st in _trader_strategies(ctx, cur):
                        ok, mult, note = _wants_buy(_st, ind, tk=tk, ctx=ctx)
                        if ok:
                            _via = _st
                            note = f"[{_st.replace('SHADOW_', '')} 신호] {note}"
                            break
                else:
                    ok, mult, note = _wants_buy(owner, ind, tk=tk, ctx=ctx,
                                                blocked_reason=blocked.get(tk))
                if not ok:
                    continue
                if _brake_ex:
                    note = f"{note} · 관망 예외(재료+저점·무릎)"
                price = float(c.get("price") or 0)
                if price <= 0:
                    continue
                market = c.get("market") or ("국내" if tk.isdigit() else "미국")
                cash = _cash(cur, owner)
                budget = min(cash * SHADOW_BUDGET_FRAC * mult, cash * 0.25)
                px_krw = price * (usdkrw if market == "미국" else 1.0)
                qty = int(budget // px_krw) if px_krw > 0 else 0
                if qty < 1 and px_krw <= budget * 1.5 and px_krw <= cash * 0.25:
                    qty = 1
                if qty < 1:
                    continue
                # 진입 컨텍스트 기록 (JSON) — "어떤 상황에서 이 기법이 통했나"를 나중에
                # 전략×상황 매트릭스로 분석해 하나의 통합 패턴으로 합성하기 위한 원료.
                import json as _json
                _ctx_rec = _json.dumps({
                    "note": note, "regime": (regimes or {}).get(market, "?"),
                    **({"via": _via} if _via else {}),
                    "bb": ind.get("bb_pctb"), "m5": ind.get("mom_5"), "rsi": ind.get("rsi"),
                    "vr": ind.get("vol_ratio"), "ml7": ind.get("ml_d7"), "ma20d": ind.get("ma20_dist"),
                    "p52": ind.get("pos_52w"),
                    "issue": 1 if int(ctx.get("scenario_map", {}).get(tk, 0)) > 0 else 0,
                    "supply": 1 if tk in ctx.get("supply_set", set()) else 0,
                    # supply_d는 표시용 — 매트릭스·판정은 위 0/1 플래그만 쓴다
                    **({"supply_d": ctx["supply_info"][tk]} if tk in ctx.get("supply_info", {}) else {}),
                }, ensure_ascii=False)
                if add_to:
                    # 추매 수량은 1회차 대비 size배. 사유에 회차와 판정을 남긴다.
                    qty = max(1, int(qty * addon["size"]))
                    _ctx_rec = (f"추매 {int(add_to.get('add_count') or 0) + 1}회차 "
                                f"({_thesis_intact(owner, ind, tk, ctx)[1]}) | " + _ctx_rec)
                if _buy(cur, owner, tk, c.get("name") or tk, market, price, qty, _ctx_rec,
                        usdkrw, add_to=add_to):
                    conn.commit()      # 즉시 커밋 — 위 주석 참조
                    held.add(tk)
                    if add_to:
                        # 같은 사이클에서 또 담지 않도록 회차를 즉시 반영
                        held_rows[tk] = dict(add_to,
                                             add_count=int(add_to.get("add_count") or 0) + 1)
                    buys_left -= 1
                    summary["buy"] += 1
                    if owner in ("SHADOW_G", "SHADOW_H"):
                        # 판정 이력에 '매수까지 갔음'을 표시 — 표시 안 된 행이 대조군이 된다.
                        try:
                            from db import mark_catalyst_bought
                            # 매수를 실제로 부른 판정을 함께 넘겨 기록을 확정한다 —
                            # 같은 날 재판정으로 첫 판정만 남는 문제 방지(v3.158.0).
                            mark_catalyst_bought(tk, owner, cur=cur,
                                                 verdict=ctx.get("catalyst_cache", {}).get(tk))
                        except Exception as e:
                            logger.error(f"[shadow] 촉매 매수표시 실패 {tk}: {e}")
                    if owner in NOTIFY_OWNERS:
                        _notify_buy(owner, tk, c.get("name") or tk, market, price, note)
            conn.commit()
            out[owner] = summary
    except Exception as e:
        logger.error(f"[shadow] cycle 오류: {e}")
    finally:
        conn.close()
    return out


# ── 리그 큐레이터 (v3.126.0) — 섀도우 총괄 어시스턴트 ────────────────────────
# 매일 장 마감 후: 결정론 분석(랜덤 대조군 대비·매트릭스 주목 셀·최근 추세 변화)
# → Gemini 1콜(무검색·저가)로 애널리스트 코멘트 생성(이전 회차를 이어받아 누적 학습)
# → shadow_insights 테이블에 보관 + /performance·텔레그램 브리핑 노출.

def _insights_table(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS shadow_insights (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, insight_date TEXT UNIQUE,
        facts TEXT, commentary TEXT)""")


def analyze_league(min_n: int = 5) -> dict:
    """결정론 리그 분석 — 큐레이터의 팩트 수집 단계 (Gemini 없이 매일 무료 실행 가능).
    반환: {"findings": [문장...], "trend": [...], "cells": 매트릭스 상위}"""
    status = shadow_league_status()
    players = {p["owner"]: p for p in status.get("players", [])}
    findings, trend = [], []
    # 1) 랜덤 대조군(E) 대비 — '운인지 실력인지' 판정
    base = players.get("SHADOW_E")
    if base and base.get("win_rate") is not None and (base.get("realized_trades") or 0) >= 8:
        for o, p in players.items():
            if o == "SHADOW_E" or (p.get("realized_trades") or 0) < 8 or p.get("win_rate") is None:
                continue
            diff = p["win_rate"] - base["win_rate"]
            if abs(diff) >= 10:
                findings.append(f"{p['label']}: 랜덤 대조군 대비 승률 {diff:+.1f}%p — {'실력 신호' if diff > 0 else '전략 열위 신호'}")
    # 2) 매트릭스 주목 셀 — 리그 전체 평균 승률과의 편차가 큰 상황
    syn = shadow_synthesis(min_n=min_n)
    cells = syn.get("cells") or []
    all_wr = [p.get("win_rate") for p in players.values()
              if str(p.get("owner", "")).startswith("SHADOW") and p.get("win_rate") is not None]
    league_avg = (sum(all_wr) / len(all_wr)) if all_wr else None
    if league_avg is not None:
        for c in cells:
            dev = c["win_rate"] - league_avg
            if abs(dev) >= 15 and c["n"] >= 8:
                findings.append(
                    f"주목 셀: {str(c['strategy']).replace('SHADOW_', '섀도우 ')} × {c['situation']} — "
                    f"승률 {c['win_rate']}% (리그 평균 대비 {dev:+.1f}%p, {c['n']}건)")
    # 3) 최근 7일 vs 이전 추세 — 전략별 승률 변화 감지
    conn = _conn(); cur = conn.cursor()
    try:
        for o in SHADOWS + ("AI_AGENT",):
            cur.execute("""SELECT
                SUM(CASE WHEN sell_date >= date('now','-7 day') THEN 1 ELSE 0 END) rn,
                AVG(CASE WHEN sell_date >= date('now','-7 day') THEN (CASE WHEN profit_pct>0 THEN 100.0 ELSE 0 END) END) rw,
                SUM(CASE WHEN sell_date <  date('now','-7 day') THEN 1 ELSE 0 END) pn,
                AVG(CASE WHEN sell_date <  date('now','-7 day') THEN (CASE WHEN profit_pct>0 THEN 100.0 ELSE 0 END) END) pw
                FROM trade_history WHERE owner=?""", (o,))
            r = cur.fetchone()
            if r and (r["rn"] or 0) >= 5 and (r["pn"] or 0) >= 5 and r["rw"] is not None and r["pw"] is not None:
                delta = r["rw"] - r["pw"]
                if abs(delta) >= 12:
                    lbl = players.get(o, {}).get("label", o)
                    trend.append(f"{lbl}: 최근 7일 승률 {r['rw']:.0f}% (이전 {r['pw']:.0f}%, {delta:+.0f}%p) — 레짐 변화 가능성")
    finally:
        conn.close()
    return {"findings": findings, "trend": trend, "cells": cells[:8],
            "league_avg": round(league_avg, 1) if league_avg is not None else None}


def curator_daily_report(use_gemini: bool = True) -> dict:
    """리그 큐레이터 일일 리포트 — 분석 팩트를 요약하고(무료), Gemini가 이전 회차를
    이어받아 코멘트를 씀(하루 1콜·무검색·저가). shadow_insights에 날짜별 1건 보관."""
    a = analyze_league()
    status = shadow_league_status()
    today = datetime.now().strftime("%Y-%m-%d")
    fact_lines = []
    for p in status.get("players", []):
        fact_lines.append(f"- {p['label']}: 실현 {p.get('realized_trades')}건 승률 {p.get('win_rate')}% 평균 {p.get('avg_pct')}% 보유 {p.get('open_positions')}")
    fact_lines += [f"- {f}" for f in a["findings"]] + [f"- {t}" for t in a["trend"]]
    for c in a["cells"][:6]:
        fact_lines.append(f"- 셀: {c['strategy']}×{c['situation']} 승률 {c['win_rate']}% ({c['n']}건)")
    # 승자 해부 — 시장에서 실제로 오른 종목들의 전일 프로파일 (리그 밖 학습 소스)
    try:
        from winner_autopsy import autopsy_facts_lines
        fact_lines += autopsy_facts_lines()
    except Exception:
        pass
    facts = "\n".join(fact_lines)

    conn = _conn(); cur = conn.cursor()
    _insights_table(cur)
    cur.execute("SELECT insight_date, commentary FROM shadow_insights ORDER BY insight_date DESC LIMIT 1")
    prev = cur.fetchone()
    prev_txt = f"[직전 회차({prev['insight_date']}) 코멘트]\n{prev['commentary']}\n\n" if prev else ""
    conn.close()

    commentary = ""
    if use_gemini:
        try:
            from ai_engine import _call_llm
            prompt = (
                "당신은 'AI 트레이딩 전략 리그'를 총괄하는 수석 애널리스트입니다.\n"
                "반드시 한국어로만 작성하세요. 한자 금지.\n"
                "리그: 7개 전략(메인 Gemini하이브리드 + 섀도우 A눌림목/B ML순종/C이슈×구간/D수급/E랜덤대조군/F모멘텀추격)이 "
                "동일 시장에서 경쟁 중. 목적은 승자 선발이 아니라 '어떤 상황에서 어떤 진입이 통하는가'를 찾아 통합 패턴을 합성하는 것.\n\n"
                + prev_txt +
                f"[오늘({today}) 실측 팩트]\n{facts}\n\n"
                "위 팩트만 근거로(추측 금지, 표본 적으면 적다고 명시) 다음을 작성:\n"
                "1) 오늘의 핵심 관찰 2~3문장 (직전 회차와 달라진 점이 있으면 반드시 비교)\n"
                "2) 승률이 오르는 조건에 대한 가설 1개 (검증에 필요한 표본 수 명시)\n"
                "3) 다음 관찰 포인트 1문장\n"
                "총 6문장 이내, 담백하게."
            )
            # _call_llm 경유: hybrid 모드에선 use_search=False라 OpenAI가 1차, 실패 시 Gemini로 failover.
            resp = _call_llm(prompt, use_search=False, temperature=0.4,
                             timeout_sec=40, max_output_tokens=800, thinking=False)
            commentary = (resp.text if hasattr(resp, "text") else str(resp)).strip()
        except Exception as e:
            commentary = f"(코멘트 생성 실패: {e})"
    conn = _conn(); cur = conn.cursor()
    _insights_table(cur)
    cur.execute("INSERT OR REPLACE INTO shadow_insights (created_at, insight_date, facts, commentary) VALUES (?, ?, ?, ?)",
                (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), today, facts, commentary))
    conn.commit(); conn.close()
    return {"date": today, "facts": facts, "commentary": commentary,
            "findings": a["findings"], "trend": a["trend"]}


def latest_curator_insight() -> dict:
    """가장 최근 큐레이터 인사이트 (성과 탭·브리핑 노출용)."""
    try:
        conn = _conn(); cur = conn.cursor()
        _insights_table(cur)
        cur.execute("SELECT insight_date, commentary FROM shadow_insights ORDER BY insight_date DESC LIMIT 1")
        r = cur.fetchone(); conn.close()
        return {"date": r["insight_date"], "commentary": r["commentary"]} if r else {}
    except Exception:
        return {}


def format_league_briefing() -> str:
    """리그 진행 브리핑 (텔레그램 자동 발송용) — 한눈에 읽히게 핵심만.
    터미널/Claude 세션과 무관하게 백엔드 스케줄러(월·목 16:40)가 발송한다.
    [v3.226.0] 15개 전략 × 2줄 나열 → 상위 3·메인·랜덤 기준선·기준선 아래 전략만.
    전체 순위는 /performance 화면에 있다."""
    import re
    from datetime import datetime as _dt
    from telegram_bot import esc
    s = shadow_league_status()
    players = s.get("players", [])

    def _short(p):   # "섀도우 C (이슈×구간) ⭐검증중" → "C 이슈×구간"
        lab = str(p.get("label") or p.get("owner") or "")
        lab = lab.replace("⭐검증중", "").replace("섀도우 ", "").strip()
        m = re.match(r"^(.*?)\s*\((.*)\)$", lab)
        if m:
            lab = f"{m.group(1)} {m.group(2)}"
        return esc(lab)

    def _stat(p):
        wr, avg, n = p.get("win_rate"), p.get("avg_pct"), p.get("realized_trades") or 0
        wr_s = f"{wr:.1f}%" if wr is not None else "—"
        avg_s = f"{avg:+.2f}%" if avg is not None else "—"
        return f"승률 <b>{wr_s}</b> · 평균 {avg_s} · {n}건"

    ranked = sorted(players, key=lambda p: (p.get("win_rate") if p.get("win_rate") is not None else -1), reverse=True)
    rank_of = {p.get("owner"): i for i, p in enumerate(ranked, 1)}
    rand = next((p for p in players if p.get("owner") == "SHADOW_E"), None)
    main = next((p for p in players if p.get("owner") == "AI_AGENT"), None)
    rand_wr = (rand or {}).get("win_rate")

    wd = "월화수목금토일"[_dt.now().weekday()]
    L = [f"🥊 <b>섀도우 리그</b> · {_dt.now():%m/%d}({wd})", ""]
    L.append("🏆 <b>상위 3</b>")
    for i, p in enumerate(ranked[:3], 1):
        L.append(f"{['🥇','🥈','🥉'][i-1]} {_short(p)}\n     {_stat(p)}")
    if main:
        L += ["", f"🤖 <b>메인 AI</b> {rank_of.get('AI_AGENT')}위/{len(ranked)}\n     {_stat(main)}"]
    if rand_wr is not None:
        below = [p for p in players if p.get("owner") not in ("SHADOW_E",)
                 and p.get("win_rate") is not None and p["win_rate"] < rand_wr]
        L += ["", f"🎲 랜덤 기준선 승률 {rand_wr:.1f}%"]
        if below:
            names = ", ".join(_short(p).split(" ")[0] for p in sorted(below, key=lambda p: p["win_rate"]))
            L.append(f"⚠️ 랜덤보다 못한 전략 {len(below)}개: {names}")
        else:
            L.append("✅ 모든 전략이 랜덤보다 나음")

    cells = (s.get("synthesis") or {}).get("cells") or []
    if cells:
        L += ["", "🧩 <b>잘 먹히는 조합</b> (표본 5건+)"]
        for c in cells[:3]:
            stg = esc(str(c["strategy"]).replace("SHADOW_", ""))
            L.append(f"· {stg} × {esc(c['situation'])} — {c['win_rate']}% ({c['avg_pct']:+.2f}%, {c['n']}건)")

    shadow_done = sum(min(30, p.get("realized_trades") or 0) for p in players
                      if str(p.get("owner", "")).startswith("SHADOW"))
    goal = 30 * sum(1 for p in players if str(p.get("owner", "")).startswith("SHADOW"))
    if shadow_done < goal:
        L += ["", f"📈 1라운드 {shadow_done}/{goal} (전략당 30건)"]

    ins = latest_curator_insight()
    com = str(ins.get("commentary") or "").strip()
    if com and "실패" not in com[:20] and "Error" not in com:
        L += ["", f"🧠 <b>큐레이터</b> ({esc(ins.get('date'))})", esc(com[:500])]

    L += ["", "<i>전체 순위 → 성과 화면 › 섀도우 리그</i>"]
    return "\n".join(L)


def shadow_synthesis(min_n: int = 5) -> dict:
    """전략×상황 매트릭스 — 리그의 최종 목적. '누가 이기냐'가 아니라 각 기법이
    어떤 상황(레짐·이슈·수급·변동 구간)에서 유리한지를 실측해, 상황별 최적 기법을
    합친 '우리만의 통합 패턴'을 도출하기 위한 분석. (진입 컨텍스트 JSON 파싱)"""
    import json as _json
    conn = _conn(); cur = conn.cursor()
    cells = {}   # (owner, 상황키) -> [win수, 전체, 수익률합]
    try:
        cur.execute(
            """SELECT owner, profit_pct, buy_reason FROM trade_history
               WHERE owner LIKE 'SHADOW_%' AND buy_reason LIKE '{%'""")
        for r in cur.fetchall():
            try:
                c = _json.loads(r["buy_reason"])
            except Exception:
                continue
            pct = float(r["profit_pct"] or 0)
            situations = [f"레짐:{c.get('regime', '?')}"]
            if c.get("issue"): situations.append("이슈연관")
            if c.get("supply"): situations.append("수급상위")
            bb = c.get("bb")
            if bb is not None:
                situations.append("볼린저하단" if bb <= 0.35 else ("볼린저상단" if bb >= 0.7 else "볼린저중단"))
            for s in situations:
                k = (r["owner"], s)
                if k not in cells:
                    cells[k] = [0, 0, 0.0]
                cells[k][1] += 1
                cells[k][2] += pct
                if pct > 0:
                    cells[k][0] += 1
    except Exception as e:
        return {"error": str(e), "cells": []}
    finally:
        conn.close()
    out = []
    for (owner, situation), (w, n, s) in sorted(cells.items()):
        if n < min_n:
            continue   # 표본 부족 셀은 노이즈 — 숨김
        out.append({"strategy": owner, "situation": situation, "n": n,
                    "win_rate": round(w / n * 100, 1), "avg_pct": round(s / n, 2)})
    out.sort(key=lambda x: (x["win_rate"], x["n"]), reverse=True)
    return {"cells": out, "min_n": min_n,
            "note": "전략×상황별 실측 승률 — 상황별 최적 기법을 합성해 통합 패턴을 만들기 위한 매트릭스"}


def _attach_entry_evidence(rows: list) -> None:
    """각 행(보유·거래)에 매수 시점의 이슈·수급 내용을 붙인다 — 과거 거래에도 소급된다.

    · issues: 매수 시각 이전에 그 종목이 등장한 시나리오(최근 3개)와 총 개수.
      매수 판단의 `issue` 플래그는 load_scenario_stocks_set()(기간 제한 없는 누적 등장)이라,
      여기서도 같은 범위(매수 이전 전체·뒷북 제외 규칙 동일)로 찾는다. 그래서 오래전
      등장일 수도 있다 — 날짜를 같이 내려 화면이 '얼마나 묵은 재료인지' 보이게 한다.
    · supply(국내만): 매수일(없으면 직전 5일 내 최근일) 장마감 외국인·기관 순매수 수량.
      매수 판단의 `supply`는 장중 KIS 순매수 상위 30 포함 여부라 시점이 조금 다르다.
      매수 때 기록한 supply_d(v3.224.0부터)가 있으면 그것을 우선한다.
    """
    if not rows:
        return
    exclude_chase = os.environ.get("SCENARIO_EXCLUDE_CHASE", "1") != "0"
    chase_cond = " AND (mom5_at_capture IS NULL OR mom5_at_capture < 10)" if exclude_chase else ""
    conn = _conn(); cur = conn.cursor()
    try:
        for row in rows:
            tk = str(row.get("ticker") or "")
            bd = str(row.get("buy_date") or "")[:19]
            if not tk or not bd:
                continue
            ctx = row.get("ctx") or {}
            if ctx.get("issue"):
                cur.execute(
                    f"""SELECT scenario_keyword, MAX(scenario_title) title, MAX(role) role,
                               MAX(captured_at) at
                        FROM scenario_stocks
                        WHERE ticker=? AND captured_at<=?{chase_cond}
                        GROUP BY scenario_keyword ORDER BY at DESC""", (tk, bd))
                found = [dict(r) for r in cur.fetchall()]
                row["issues"] = {
                    "n": len(found),
                    "items": [{"title": (f.get("title") or f.get("scenario_keyword") or "")[:120],
                               "role": f.get("role") or "",
                               "date": str(f.get("at") or "")[:10],
                               "research": str(f.get("scenario_keyword") or "").startswith("[리서치]")}
                              for f in found[:3]],
                }
            if tk.isdigit():
                sd = ctx.get("supply_d")
                if isinstance(sd, dict):
                    row["supply_info"] = {**sd, "basis": "매수 순간(장중 순매수 상위)"}
                else:
                    cur.execute(
                        """SELECT snapshot_date, frgn_ntby, orgn_ntby FROM frgn_inst_snapshots
                           WHERE ticker=? AND snapshot_date<=? AND snapshot_date>=date(?, '-5 day')
                           ORDER BY snapshot_date DESC LIMIT 1""", (tk, bd[:10], bd[:10]))
                    r = cur.fetchone()
                    if r:
                        row["supply_info"] = {"frgn": int(r["frgn_ntby"] or 0), "orgn": int(r["orgn_ntby"] or 0),
                                              "basis": f"{r['snapshot_date']} 장마감 기록"}
    finally:
        conn.close()


def shadow_detail(owner: str, limit: int = 30) -> dict:
    """개별 섀도우 상세 — 보유 종목 + 최근 거래 (/performance 리그 우측 패널용).
    buy_reason의 진입 컨텍스트 JSON은 서버에서 파싱해 ctx로 내려준다."""
    import json as _json
    import re as _re
    _re_alpha = _re.compile(r"[A-Za-z]")
    if owner not in SHADOWS:
        return {"error": "unknown owner", "holdings": [], "trades": []}
    conn = _conn(); cur = conn.cursor()
    try:
        cur.execute(
            """SELECT ticker, name, quantity, buy_price, updated_time AS buy_date, buy_reason
               FROM portfolio WHERE UPPER(owner)=? ORDER BY updated_time DESC""", (owner.upper(),))
        holdings = [dict(r) for r in cur.fetchall()]
        cur.execute(
            """SELECT sell_date, buy_date, ticker, name, quantity, buy_price, sell_price,
                      profit, profit_pct, result, learning_point, buy_reason
               FROM trade_history WHERE owner=? ORDER BY sell_date DESC LIMIT ?""",
            (owner, int(limit)))
        trades = [dict(r) for r in cur.fetchall()]
        # [v3.223.3] 요약 카드는 전체 기준 — 리그 목록(shadow_league_status)과 같은 범위.
        # 예전엔 화면이 위의 최근 limit건만으로 건수·승률을 다시 세서 목록과 숫자가 달랐다.
        cur.execute("SELECT ticker, profit, profit_pct FROM trade_history WHERE owner=?", (owner,))
        all_rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    n_all = len(all_rows)
    wins_all = sum(1 for r in all_rows if float(r.get("profit_pct") or 0) > 0)
    totals = {
        "n": n_all,
        "win_rate": round(wins_all / n_all * 100, 1) if n_all else None,
        # 통화 구분은 화면(ShadowDetail.isUs)과 같은 규칙 — 영문자가 있으면 미국
        "profit_kr": round(sum(float(r.get("profit") or 0) for r in all_rows if not _re_alpha.search(str(r["ticker"] or ""))), 0),
        "profit_us": round(sum(float(r.get("profit") or 0) for r in all_rows if _re_alpha.search(str(r["ticker"] or ""))), 2),
    }
    for row in holdings + trades:
        br = str(row.pop("buy_reason", "") or "")
        # 추매 행은 "추매 n회차 (...) | {json}" 꼴이라 JSON 부분만 떼어 읽는다
        if not br.startswith("{") and " | {" in br:
            br = br.split(" | ", 1)[1]
        if br.startswith("{"):
            try:
                row["ctx"] = _json.loads(br)
            except Exception:
                pass
    # [v3.224.0] 이슈·수급 '내용' — 예전엔 칩(있음/없음)만 보여 무슨 이슈·수급인지 알 수 없었다.
    try:
        _attach_entry_evidence(holdings + trades)
    except Exception as e:
        logger.error(f"[shadow] 진입 근거 상세 첨부 실패: {e}")
    # 보유 종목 현재가·실질 평가손익 — '산 금액 vs 지금 금액'이 한눈에 보이게 (v3.124.0)
    for h in holdings:
        tk = str(h["ticker"])
        market = "국내" if tk.isdigit() else "미국"
        try:
            px = _price_of(tk, market)
            if px > 0 and h.get("buy_price"):
                h["current_price"] = px
                h["eval_pct"] = round((px - float(h["buy_price"])) / float(h["buy_price"]) * 100 - _fee(market), 2)
        except Exception:
            pass
    out = {"owner": owner, "holdings": holdings, "trades": trades, "totals": totals, "trades_limit": int(limit)}
    if owner in SHADOW_TRADER:
        # 학습형 — 지금 어떤 매도 규칙을 쓰는지, 그 규칙이 왜 뽑혔는지(되감기 채점표)
        try:
            import trader_exits as _tx
            out["trader"] = _tx.status()
        except Exception as e:
            logger.error(f"[shadow] T 학습 상태 조회 실패: {e}")
    return out


def shadow_league_status() -> dict:
    """리그 성적표 — 메인(AI_AGENT) vs 섀도우들의 실현 성적 비교 (/performance용)."""
    conn = _conn(); cur = conn.cursor()
    out = {"as_of": datetime.now().strftime("%Y-%m-%d %H:%M"), "players": []}
    label = {"AI_AGENT": "메인 (Gemini 하이브리드)", "SHADOW_A": "섀도우 A (순수 눌림목)",
             "SHADOW_B": "섀도우 B (ML 순종)", "SHADOW_C": "섀도우 C (이슈×구간)",
             "SHADOW_D": "섀도우 D (수급 추종)", "SHADOW_E": "섀도우 E (랜덤 대조군)",
             "SHADOW_F": "섀도우 F (모멘텀 추격)",
             "SHADOW_G": "섀도우 G (촉매 모멘텀 · 3거래일 청산) ⭐검증중",
             "SHADOW_H": "섀도우 H (촉매 모멘텀 · 7거래일 청산) ⭐검증중",
             "SHADOW_A2": "섀도우 A2 (눌림목 + 근거유지 추매) ⭐검증중",
             "SHADOW_F2": "섀도우 F2 (모멘텀 + 근거유지 추매) ⭐검증중",
             "SHADOW_D2": "섀도우 D2 (수급 + 근거유지 추매) ⭐검증중",
             "SHADOW_C2": "섀도우 C2 (이슈×구간 · 반복 등장 제외) ⭐검증중",
             "SHADOW_C3": "섀도우 C3 (구간만 · 시나리오 면제) ⭐검증중",
             "SHADOW_C4": "섀도우 C4 (이슈×구간 · 시장판단 '관망'일 휴식) ⭐검증중",
             "SHADOW_T": "섀도우 T (학습형 트레이더 · 먹히는 전략으로 사고 학습한 규칙으로 판다) ⭐검증중"}
    try:
        for owner in ("AI_AGENT",) + SHADOWS:
            cur.execute(
                """SELECT COUNT(*) n,
                          ROUND(AVG(CASE WHEN profit_pct > 0 THEN 100.0 ELSE 0 END), 1) win,
                          ROUND(AVG(profit_pct), 2) avg_pct, ROUND(SUM(profit), 0) total_profit
                   FROM trade_history WHERE owner=?""", (owner,))
            r = dict(cur.fetchone() or {})
            cur.execute("SELECT COUNT(*) n FROM portfolio WHERE UPPER(owner)=?", (owner.upper(),))
            open_n = int((cur.fetchone() or {"n": 0})["n"])
            cur.execute("SELECT balance FROM virtual_balances WHERE owner=?",
                        ("AI" if owner == "AI_AGENT" else owner,))
            b = cur.fetchone()
            out["players"].append({
                "owner": owner, "label": label.get(owner, owner),
                "realized_trades": int(r.get("n") or 0),
                "win_rate": r.get("win"), "avg_pct": r.get("avg_pct"),
                "total_profit": r.get("total_profit"),
                "open_positions": open_n,
                "cash": round(float(b["balance"]), 0) if b else None,
            })
    except Exception as e:
        out["error"] = str(e)
    finally:
        conn.close()
    try:
        out["synthesis"] = shadow_synthesis()   # 전략×상황 매트릭스 (표본 5건+ 셀만)
    except Exception:
        pass
    try:
        out["curator"] = latest_curator_insight()   # 큐레이터 최신 코멘트
    except Exception:
        pass
    return out
