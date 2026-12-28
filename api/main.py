"""
Stockcy FastAPI 서버 엔트리포인트

실행 방법:
  uvicorn api.main:app --reload --port 8000

⚠️  반드시 프로젝트 루트에서 실행해야 합니다 (data.py, db.py 등을 임포트하기 위해).
"""
import sys
import os

# ── 0. stdout/stderr를 로그 파일로도 복제 (hidden 실행이라 콘솔이 안 보임 → 진단용) ──
class _Tee:
    def __init__(self, *streams):
        self._streams = [s for s in streams if s is not None]
    def write(self, data):
        for s in self._streams:
            try:
                s.write(data); s.flush()
            except Exception:
                pass
    def flush(self):
        for s in self._streams:
            try:
                s.flush()
            except Exception:
                pass

try:
    _log_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend.log")
    _log_fp = open(_log_path, "a", encoding="utf-8", buffering=1)
    sys.stdout = _Tee(sys.stdout, _log_fp)
    sys.stderr = _Tee(sys.stderr, _log_fp)
except Exception:
    pass

# ── 0-b. [V13 진단] 이 모듈을 import한 프로세스의 정체를 남긴다 ──────────────
# 에이전트 루프가 하루 수십 번 다시 뜨는 원인을 쫓는 중이다. multiprocessing spawn
# 자식이 api.main을 재import하면서 스케줄러가 한 벌 더 뜬다는 정황이 있다.
try:
    import multiprocessing as _mp
    _proc = _mp.current_process()
    try:
        _parent = _mp.parent_process()
    except Exception:
        _parent = None
    print(f"[proc] import api.main — pid={os.getpid()} name={_proc.name!r} "
          f"parent={'있음' if _parent else '없음'} argv0={sys.argv[0]!r} "
          f"exe={os.path.basename(sys.executable)}")
except Exception as _e:
    print(f"[proc] 진단 실패: {_e}")

# ── 1. .env 로드 (환경변수를 st.secrets 대신 사용) ──────────────────────────
from dotenv import load_dotenv
load_dotenv()

# ── 2. 네이티브 런타임 호환 모듈 (구 Streamlit 대체) ──────────────────────────
#     data.py / db.py / ai_engine.py 등이 `import st_compat as st` 로 직접 사용한다.
#     (.env 로드 후 import 되어야 secrets 가 환경변수로 채워진다.)
import st_compat  # noqa: F401

# ── 3. FastAPI 및 라우터 임포트 ──────────────────────────────────────────────
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from version import APP_VERSION

from api.routers import (
    market_kr as kr,
    market_us as us,
    ai,
    portfolio,
    admin,
    trading,
    screener,
    auth,
)

# ── 4. FastAPI 앱 생성 ───────────────────────────────────────────────────────
app = FastAPI(
    title="Stockcy Backend API",
    description="국내/미국 주식 데이터 및 AI 분석 API",
    version=APP_VERSION,
)

# ── 5. 미들웨어 설정 ─────────────────────────────────────────────────────────
origins = [
    "http://localhost:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
    "https://drop-down-prankish-breath.ngrok-free.dev",
    "https://stockcy.trade",
]
# 클라우드 배포 시 프론트 도메인 허용: FRONTEND_URL 환경변수가 있으면 추가
_frontend_env = os.environ.get("FRONTEND_URL", "").strip()
if _frontend_env and _frontend_env not in origins:
    origins.append(_frontend_env)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    # ngrok / cloudtype 배포 도메인 동적 허용 (SSE 직접연결 CORS 차단 방지)
    allow_origin_regex=r"https://.*\.(ngrok-free\.dev|cloudtype\.app|stockcy\.trade)",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 6. 라우터 등록 ────────────────────────────────────────────────────────────
app.include_router(trading.router,    prefix="/api",          tags=["Trading"])
app.include_router(us.router,         prefix="/api/us",       tags=["미국 시장"])
app.include_router(kr.router,         prefix="/api/kr",       tags=["국내 시장"])
app.include_router(ai.router,         prefix="/api/ai",       tags=["AI 분석"])
app.include_router(screener.router,   prefix="/api/screener", tags=["스크리너"])
app.include_router(portfolio.router,  prefix="/api",          tags=["포트폴리오·즐겨찾기"])
app.include_router(admin.router,      prefix="/api/admin",    tags=["관리자"])
app.include_router(auth.router,       prefix="/api/auth",     tags=["인증"])

# ── 7. 헬스체크 ───────────────────────────────────────────────────────────────
# async def로 정의 → 동기 스레드풀을 쓰지 않으므로, 외부 시세 소스 장애로 풀이
# 고갈돼도 생존신호/버전은 항상 즉시 응답한다.
@app.get("/api/health", tags=["시스템"])
async def health():
    return {"status": "ok", "app": f"Stockcy API v{APP_VERSION}"}

@app.get("/api/version", tags=["시스템"])
async def get_version():
    return {"version": APP_VERSION}

@app.get("/api/circuit", tags=["시스템"])
async def circuit_status():
    """외부 시세 소스 서킷 브레이커 상태 (open=현재 fail-fast 중)."""
    from api.circuit import yf_breaker
    return yf_breaker.status()

@app.on_event("startup")
async def _boost_threadpool():
    """동기(def) 엔드포인트용 AnyIO 스레드풀 한도 상향 (기본 40 → 200).
    외부 시세 호출이 일부 매달려도 단순 엔드포인트가 막히지 않도록 헤드룸 확보."""
    try:
        import anyio
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 200
        print(f"[startup] 동기 스레드풀 토큰 = {limiter.total_tokens}")
    except Exception as e:
        print(f"[startup] 스레드풀 토큰 상향 실패: {e}")

    # asyncio.to_thread()가 쓰는 기본 executor는 AnyIO 풀과 별개(CPU코어+4, 이 앱에선 18개)이며
    # 위 200개짜리 확장이 적용되지 않는다. 자율매매 스캔(api/agent.py)·가격알림 루프(api/background.py)·
    # ai.py의 다수 to_thread 호출이 전부 이 좁은 풀을 공유해서, LLM 호출 몇 개만 오래 걸려도
    # 풀이 고갈되며 앱 전체의 asyncio.to_thread 기반 작업이 줄줄이 대기(=응답없음처럼 보임)했다.
    try:
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        asyncio.get_event_loop().set_default_executor(ThreadPoolExecutor(max_workers=64))
        print("[startup] asyncio.to_thread 기본 executor 워커 = 64")
    except Exception as e:
        print(f"[startup] asyncio 기본 executor 확장 실패: {e}")


# ── 8. 백그라운드 전종목 가격 캐시 스케줄러 ──────────────────────────────────
import threading as _threading
import time as _time

# 전종목 가격 인메모리 캐시: {"code": {"price": ..., "change_pct": ...}}
KRX_PRICE_CACHE: dict = {}
_KRX_CACHE_UPDATED: float = 0.0
_KRX_REFRESH_SEC = 90   # 90초마다 갱신
_KRX_FAIL_STREAK = 0    # 연속 실패 횟수 (로그 스팸 방지용)


def _refresh_krx_prices():
    """FDR StockListing으로 전종목 가격을 갱신해 KRX_PRICE_CACHE에 저장.

    [방어] FDR krx/listing.py는 내부 requests.get가 네트워크로 실패하면 except에서
    할당 전 변수 r을 참조해 UnboundLocalError('r')를 던지는 버그가 있다. 즉 'r' 오류는
    사실상 일시적 네트워크 실패다. 따라서 짧은 백오프로 재시도하고, 끝내 실패하면
    기존 캐시를 그대로 유지(덮어쓰지 않음)한 채 간결한 로그만 남긴다.
    (이 함수는 백그라운드 데몬 스레드에서 돌아 재시도 sleep이 요청 처리를 막지 않는다.)"""
    global _KRX_CACHE_UPDATED, _KRX_FAIL_STREAK
    import FinanceDataReader as fdr

    df = None
    last_err = "알 수 없음"
    for attempt in range(3):
        try:
            df = fdr.StockListing("KRX")
            if df is not None and not df.empty:
                break
            last_err = "빈 응답"
        except Exception as e:
            # FDR의 UnboundLocalError('r')는 내부 네트워크 실패를 의미 — 재시도 가치 있음
            last_err = "네트워크 실패(FDR)" if "'r'" in str(e) else str(e)[:100]
        _time.sleep(1.5 * (attempt + 1))  # 1.5초 → 3초 백오프

    if df is None or df.empty:
        _KRX_FAIL_STREAK += 1
        # 캐시는 덮어쓰지 않고 유지. 로그는 처음과 5회마다만 — 스팸 방지
        if _KRX_FAIL_STREAK == 1 or _KRX_FAIL_STREAK % 5 == 0:
            print(f"[KRX cache] 갱신 실패({_KRX_FAIL_STREAK}회 연속): {last_err} "
                  f"— 기존 캐시 {len(KRX_PRICE_CACHE)}종목 유지")
        return

    tmp = {}
    for _, row in df.iterrows():
        code = str(row.get("Code", "")).strip().zfill(6)
        try:
            price    = int(row.get("Close", 0) or 0)
            chg_pct  = round(float(row.get("ChagesRatio", 0) or 0), 2)
            if price > 0:
                tmp[code] = {"price": price, "change_pct": chg_pct}
        except Exception:
            pass

    # ETF/ETN은 StockListing("KRX")에 없음 → ETF 리스팅으로 가격 보강(ETF가 0원/0%로 뜨던 문제).
    etf_n = 0
    try:
        etf_df = fdr.StockListing("ETF/KR")
        if etf_df is not None and not etf_df.empty:
            for _, row in etf_df.iterrows():
                code = str(row.get("Symbol", "")).strip().zfill(6)
                try:
                    price = int(row.get("Price", 0) or 0)
                    chg = round(float(row.get("ChangeRate", 0) or 0), 2)
                    if price > 0:
                        tmp[code] = {"price": price, "change_pct": chg}
                        etf_n += 1
                except Exception:
                    pass
    except Exception as _e:
        print(f"[KRX cache] ETF 리스팅 보강 실패(주식만 유지): {_e}")

    if not tmp:
        return  # 파싱 결과가 비면 캐시 유지

    KRX_PRICE_CACHE.update(tmp)
    _KRX_CACHE_UPDATED = _time.time()
    if _KRX_FAIL_STREAK > 0:
        print(f"[KRX cache] 갱신 복구 — {len(tmp)}종목(ETF {etf_n}) (직전 {_KRX_FAIL_STREAK}회 실패 후)")
        _KRX_FAIL_STREAK = 0
    else:
        print(f"[KRX cache] {len(tmp)}종목 갱신 완료 (ETF {etf_n} 포함)")


def _price_refresh_loop():
    """서버 시작 후 즉시 1회 갱신, 이후 90초마다 반복."""
    _refresh_krx_prices()
    while True:
        _time.sleep(_KRX_REFRESH_SEC)
        _refresh_krx_prices()


@app.on_event("startup")
def start_price_cache():
    t = _threading.Thread(target=_price_refresh_loop, daemon=True)
    t.start()
    print("[KRX cache] 백그라운드 가격 캐시 스케줄러 시작")


# ── 9. 에이전트 일일 이슈 자동 분석 스케줄러 ─────────────────────────────────
_LAST_ISSUE_DATE = ""

def _daily_issue_loop():
    """매일 07:50 KST에 오늘의 핫이슈/심리 자동 분석 (서버 시작 시 1회 즉시 실행)."""
    global _LAST_ISSUE_DATE
    import datetime as _dt
    # 서버 시작 직후 1회 즉시 분석 — 단, 오늘 이미 분석한 기록이 있으면 스킵 (재시작 중복 방지)
    try:
        from db import has_today_agent_issues
        today_str = _dt.datetime.now().strftime("%Y-%m-%d")
        if has_today_agent_issues():
            _LAST_ISSUE_DATE = today_str   # 오늘 이미 있음 → 오늘 정기분석도 스킵
            print(f"[daily issue] 오늘({today_str}) 이미 분석됨 → 이슈 분석 스킵 (비용 절약)")
            # 단, 메인 시나리오 캐시가 비어있으면 그것만 보강 생성
            try:
                from db import load_ai_cache, save_ai_cache
                existing = load_ai_cache("market_scenarios_latest")
                if not (existing and "error" not in existing):
                    from ai_engine import generate_market_scenarios
                    main_res = generate_market_scenarios()
                    if main_res and "error" not in main_res:
                        save_ai_cache("market_scenarios_latest", main_res, 12)
                        try:
                            from db import save_daily_market_log
                            save_daily_market_log("scenarios", main_res)   # 날짜별 기록(오후 재시작 시 누락 방지)
                        except Exception:
                            pass
                        print("[daily issue] 메인 시나리오 캐시 보강 생성 완료")
            except Exception as me:
                print(f"[daily issue] 메인 시나리오 보강 실패: {me}")
        else:
            from ai_engine import analyze_agent_daily_issues
            r = analyze_agent_daily_issues()
            _LAST_ISSUE_DATE = today_str
            print(f"[daily issue] 서버 시작 시 분석 완료: {r.get('count',0)}개 이슈")
            # [노이즈 절감] 시나리오/일일이슈 텔레그램 알림 비활성 — 앱 내 시나리오 화면으로 충분.
            #   분석(analyze_agent_daily_issues)은 유지 = AI 학습/앱 데이터는 계속 갱신됨.
            #   다시 켜려면 아래 send_scenario_alert 호출 복원.
    except Exception as e:
        print(f"[daily issue] 시작 시 분석 오류: {e}")

    # 하루 2회 자동 분석 — 슬롯별로 마지막 실행일을 따로 추적
    _slot_done = {"us": "", "kr": ""}
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            wd = now.weekday()  # 월=0 ... 일=6

            # 🇺🇸 미국장 마감 직후 (한국 새벽 06:10). 미국 월~금장 = 한국 화~토 → wd 1~5
            us_slot = (1 <= wd <= 5 and now.hour == 6 and now.minute >= 10)
            # 🇰🇷 한국장 마감 직후 (15:40). 한국 월~금 → wd 0~4
            kr_slot = (0 <= wd <= 4 and now.hour == 15 and now.minute >= 40)

            slot = "us" if us_slot else ("kr" if kr_slot else None)
            if slot and _slot_done[slot] != today:
                try:
                    from ai_engine import analyze_agent_daily_issues
                    r = analyze_agent_daily_issues()
                    _slot_done[slot] = today
                    print(f"[daily issue] {slot} 슬롯 분석 완료: {r.get('count',0)}개 이슈 ({today})")
                    # [노이즈 절감] 시나리오/일일이슈 텔레그램 알림 비활성 — 앱 내 시나리오 화면으로 충분.
                    #   분석은 유지 = AI 학습/앱 데이터는 계속 갱신됨.
                except Exception as e:
                    print(f"[daily issue] {slot} 슬롯 오류: {e}")
        except Exception:
            pass
        _time.sleep(300)   # 5분마다 체크


@app.on_event("startup")
def start_daily_issue_scheduler():
    t = _threading.Thread(target=_daily_issue_loop, daemon=True)
    t.start()
    print("[daily issue] 에이전트 일일 이슈 분석 스케줄러 시작 (평일 07:50 + 시작 시 1회)")


# ── 10. 일일 알림 자동 발송 스케줄러 ──────────────────────────────────────────
_LAST_ALERT_DATE = ""

def _daily_alert_loop():
    """매일 08:30 KST에 일일 알림 자동 발송 (하루 1회 보장)."""
    global _LAST_ALERT_DATE
    import datetime as _dt
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            # 평일(월~금)이고 8시 30분~9시 사이이고 오늘 아직 안 보냈으면 발송
            if (now.weekday() < 5
                and now.hour == 8 and now.minute >= 30
                and _LAST_ALERT_DATE != today):
                try:
                    from ai_engine import send_daily_alert
                    result = send_daily_alert()
                    if result.get("sent"):
                        _LAST_ALERT_DATE = today
                        print(f"[daily alert] 발송 완료: {today}")
                    else:
                        print(f"[daily alert] 스킵: {result.get('reason') or result.get('error')}")
                except Exception as e:
                    print(f"[daily alert] 오류: {e}")
        except Exception:
            pass
        _time.sleep(120)   # 2분마다 체크


@app.on_event("startup")
def start_daily_alert_scheduler():
    t = _threading.Thread(target=_daily_alert_loop, daemon=True)
    t.start()
    print("[daily alert] 일일 알림 스케줄러 시작 (평일 08:30)")


# ── 10-a. 섀도우 리그 진행 브리핑 스케줄러 (텔레그램, 월·목 16:40) ─────────────
# 사용자 요청(2026-07-07): 터미널/Claude 세션이 닫혀도 리그 진행상황을 받아보고 싶음
# → 백엔드가 장 마감 후 주 2회 텔레그램으로 직접 발송 (무료, 세션 무관).
_LAST_LEAGUE_BRIEF_DATE = ""

def _league_brief_loop():
    global _LAST_LEAGUE_BRIEF_DATE
    import datetime as _dt
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (now.weekday() in (0, 3)          # 월·목
                and now.hour == 16 and now.minute >= 40
                and _LAST_LEAGUE_BRIEF_DATE != today):
                from shadow_league import format_league_briefing
                from telegram_bot import send_message
                if send_message(format_league_briefing()):
                    _LAST_LEAGUE_BRIEF_DATE = today
                    print(f"[league brief] 발송 완료: {today}")
        except Exception as e:
            print(f"[league brief] 오류: {e}")
        _time.sleep(120)


@app.on_event("startup")
def start_league_brief_scheduler():
    t = _threading.Thread(target=_league_brief_loop, daemon=True)
    t.start()
    print("[league brief] 섀도우 리그 브리핑 스케줄러 시작 (월·목 16:40)")


# ── 10-b2. 리그 큐레이터 스케줄러 (평일 16:20, 브리핑 20분 전) ─────────────────
# 섀도우 총괄 어시스턴트: 매일 장 마감 후 결정론 분석 + Gemini 코멘트(1콜·무검색·~2원).
# 이전 회차 코멘트를 이어받아 누적 학습 — '어떤 때에 승률이 오르는가'를 계속 추적.
_LAST_CURATOR_DATE = ""

def _curator_loop():
    global _LAST_CURATOR_DATE
    import datetime as _dt
    retry_at = None   # AI 코멘트만 실패했을 때 30분 뒤 한 번 더 (v3.235.1)
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            from shadow_league import curator_daily_report
            if (now.weekday() < 5
                and now.hour == 16 and now.minute >= 20
                and _LAST_CURATOR_DATE != today):
                r = curator_daily_report()
                _LAST_CURATOR_DATE = today
                print(f"[curator] 일일 리포트 저장: {today} ({len(r.get('commentary',''))}자)")
                # 12-22 실측: 잠자기 직전 연결 끊김으로 코멘트만 "(코멘트 생성 실패: Connection error.)"
                if str(r.get("commentary", "")).startswith("(코멘트 생성 실패"):
                    retry_at = (today, now + _dt.timedelta(minutes=30))
                    print("[curator] 코멘트 실패 → 30분 뒤 한 번 재시도")
            elif retry_at and retry_at[0] == today and now >= retry_at[1]:
                retry_at = None   # 재시도는 한 번만 — 그래도 실패하면 그대로 둔다
                r = curator_daily_report()   # 같은 날짜 행을 덮어쓴다(INSERT OR REPLACE)
                ok = not str(r.get("commentary", "")).startswith("(코멘트 생성 실패")
                print(f"[curator] 재시도 {'성공' if ok else '또 실패'}: {today} ({len(r.get('commentary',''))}자)")
            elif retry_at and retry_at[0] != today:
                retry_at = None   # 날을 넘겼으면 버린다(다른 날 팩트로 덮어쓰지 않게)
        except Exception as e:
            print(f"[curator] 오류: {e}")
        _time.sleep(120)


@app.on_event("startup")
def start_curator_scheduler():
    t = _threading.Thread(target=_curator_loop, daemon=True)
    t.start()
    print("[curator] 리그 큐레이터 스케줄러 시작 (평일 16:20)")


# ── 10-b3. 일일 승자 해부 스케줄러 (평일 15:50, 큐레이터 30분 전) ─────────────
# '오늘 실제로 오른 종목은 전날 어떤 모습이었나' — 차트·수급·이슈·심리 전조 수집.
# 하락장에도 매일 배우는 리그 밖 학습 소스 (사용자 방침 2026-07-07).
_LAST_AUTOPSY_DATE = ""

def _autopsy_loop():
    global _LAST_AUTOPSY_DATE
    import datetime as _dt
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (now.weekday() < 5
                and (now.hour > 15 or (now.hour == 15 and now.minute >= 50))
                and now.hour < 22
                and _LAST_AUTOPSY_DATE != today):
                from winner_autopsy import run_daily_autopsy
                r = run_daily_autopsy()
                # 오류로 0건이면 완료 처리하지 않고 다음 틱(3분)에 재시도 — 순단 방어
                if r.get("saved", 0) > 0 or r.get("note"):
                    _LAST_AUTOPSY_DATE = today
                    print(f"[autopsy] 승자 해부 완료: {today} ({r.get('saved')}건)")
                else:
                    print(f"[autopsy] 실패, 재시도 예정: {r.get('error')}")
        except Exception as e:
            print(f"[autopsy] 오류: {e}")
        _time.sleep(180)


def _pullback_universe_loop():
    """시장 전체 눌림목 후보 [v3.219.0] — 평일 15:40 이후 하루 1회(+시작 시 오늘 것 없으면).
    1,300종목 일봉 수집이 2분가량이라 스크리너 실행마다 하지 않고 파일로 남긴다."""
    import pullback_universe as _pu
    from datetime import datetime
    last = None
    while True:
        try:
            now = datetime.now()
            built = None
            try:
                import json as _json
                with open(_pu.PATH, encoding="utf-8") as _f:
                    built = _json.load(_f).get("built_at", "")[:10]
            except Exception:
                pass
            today = now.strftime("%Y-%m-%d")
            after_close = now.weekday() < 5 and (now.hour, now.minute) >= (15, 40)
            # 파일이 없거나 4일 넘게 묵었으면 장중이라도 한 번 만든다(스크리너가 빈 목록을 쓰지 않게)
            stale = (not built) or (now - datetime.strptime(built, "%Y-%m-%d")).days >= 4
            if last != today and ((after_close and built != today) or stale):
                last = today
                _pu.build()
        except Exception as e:
            print(f"[pullback universe] 생성 실패: {e}")
        _time.sleep(600)


@app.on_event("startup")
def start_pullback_universe_scheduler():
    _threading.Thread(target=_pullback_universe_loop, daemon=True, name="pullback-universe").start()
    print("[pullback universe] 시장 전체 눌림목 후보 스케줄러 시작 (평일 15:40 이후 1회)")


# ── 섀도우 실측 패턴표 주간 재계산 (v3.225.0) ─────────────────────────────────
# 패턴 스크리너의 근거를 '6월에 굳은 개인 매매'에서 '섀도우가 매일 쌓는 실측'으로 옮겼다.
# 토요일(장 없음)에 한 번, 파일이 8일 넘게 묵었으면 아무 날이나 한 번. DB+지수 2개만 받아 과금 0.
def _shadow_pattern_loop():
    import shadow_pattern_stats as _sps
    from datetime import datetime
    last = ""
    _time.sleep(180)   # 기동 직후 다른 시작 작업과 겹치지 않게
    while True:
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            built = str(_sps.load().get("built_at", ""))[:10]
            stale = (not built) or (now - datetime.strptime(built, "%Y-%m-%d")).days >= 8
            if last != today and ((now.weekday() == 5 and now.hour >= 9 and built != today) or stale):
                last = today
                r = _sps.build()
                print(f"[shadow pattern] 패턴표 재계산 {r.get('n_trades')}건 · {len(r.get('table', []))}개 조건")
        except Exception as e:
            print(f"[shadow pattern] 재계산 실패: {e}")
        _time.sleep(1800)


@app.on_event("startup")
def start_shadow_pattern_scheduler():
    _threading.Thread(target=_shadow_pattern_loop, daemon=True, name="shadow-pattern").start()
    print("[shadow pattern] 섀도우 실측 패턴표 스케줄러 시작 (토 09시 이후 1회)")


# ── 이긴 쪽 공통점 주간 리포트 (v3.232.0, VERIFY.md V35) ─────────────────────
# 실패 회피가 아니라 '이기는 쪽의 공통점'을 매주 다시 잰다(시나리오 종목 + 섀도우 확정 거래).
# 토 09:40(섀도우 패턴표 뒤) 한 번 — 놓쳤으면(잠자기) 깨어난 뒤 바로. DB+지수만 써 과금 0.
# 보기·제안용 — 시나리오·에이전트에 자동 반영하지 않는다.
def _winner_patterns_loop():
    import winner_patterns as _wp
    from datetime import datetime, timedelta
    last = ""
    _time.sleep(300)
    while True:
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            built_at = str(_wp.load().get("built_at", ""))[:16]
            # 가장 최근 '토 09:40' — 노트북이 잠들어 그 시각을 놓쳤으면 깨어난 뒤 바로 따라잡는다
            # (12-19 토는 금 18:50~월 08:29 잠자기라 통째로 건너뛰었다).
            _sat = (now - timedelta(days=(now.weekday() - 5) % 7)).replace(hour=9, minute=40, second=0, microsecond=0)
            if _sat > now:
                _sat -= timedelta(days=7)
            due = (not built_at) or built_at < _sat.strftime("%Y-%m-%d %H:%M")
            if last != today and due:
                last = today
                r = _wp.build()
                print(f"[winner patterns] 이긴 쪽 {len(r['winners'])} · 진 쪽 {len(r['losers'])}")
                try:
                    from telegram_bot import send_message
                    send_message(_wp.format_telegram(r))
                    import actor_chains as _ac   # 행위자 연쇄 예측 성적도 같은 주간 묶음으로 [v3.234.0]
                    _msg = _ac.format_telegram()
                    if _msg:
                        send_message(_msg)
                except Exception as e:
                    print(f"[winner patterns] 텔레그램 실패: {e}")
        except Exception as e:
            print(f"[winner patterns] 계산 실패: {e}")
        _time.sleep(1800)


@app.on_event("startup")
def start_winner_patterns_scheduler():
    _threading.Thread(target=_winner_patterns_loop, daemon=True, name="winner-patterns").start()
    print("[winner patterns] 이긴 쪽 공통점 주간 리포트 스케줄러 시작 (토 09:40)")


def _actor_chain_loop():
    """행위자 연쇄 — 평일 15:40~23:59 사이 30분마다 시장 수급(당일 값만 받을 수 있다)을 덮어쓰고,
    18시 이후 한 번 채점한다. 잠자기로 놓친 날의 시장 수급은 되살릴 수 없다."""
    import actor_chains as _ac
    from datetime import datetime
    graded = ""
    _time.sleep(240)
    while True:
        try:
            now = datetime.now(); today = now.strftime("%Y-%m-%d")
            # 장중(평일 09:00~15:40)만 피한다 — 장 전 새벽에도 네이버는 전날 확정값을 준다.
            # 12-22처럼 마감 직후 잠들어도 다음 날 아침에 따라잡는다(v3.234.1).
            in_session = now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (15, 40)
            if not in_session:
                _ac.collect_market_daily()
                if (now.hour >= 18 or now.hour < 9) and graded != today:   # 저녁에 못 했으면 아침에
                    graded = today
                    print(f"[actor chain] 채점 {_ac.grade()}")
        except Exception as e:
            print(f"[actor chain] 실패: {e}")
        _time.sleep(1800)


@app.on_event("startup")
def start_actor_chain_scheduler():
    _threading.Thread(target=_actor_chain_loop, daemon=True, name="actor-chains").start()
    print("[actor chain] 행위자 연쇄 수급 수집·채점 스케줄러 시작 (장중 외 30분마다, 채점 18시~ 또는 다음 날 아침)")


def _trader_exits_loop():
    """섀도우 T 매도 규칙 학습 — 장 마감 뒤(15:45~) 하루 한 번 되감아 국면별 규칙을 다시 고른다.
    오늘 학습이 없으면(잠자기·재시작) 장중이 아닐 때 언제든 따라잡는다. 과금 0, 2~3분."""
    import trader_exits as _tx
    from datetime import datetime, timedelta
    _time.sleep(300)
    while True:
        try:
            now = datetime.now()
            in_session = now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (15, 45)
            if not in_session:
                # 가장 최근 '장 마감 뒤' 시각보다 학습이 오래됐으면 다시 한다.
                close = now.replace(hour=15, minute=45, second=0, microsecond=0)
                if now < close:
                    close -= timedelta(days=1)
                last = (_tx.current_policy().get("전체") or {}).get("learned_at", "")
                if last < close.strftime("%Y-%m-%d %H:%M:%S"):
                    print(f"[trader exits] 학습 {_tx.learn()}")
        except Exception as e:
            print(f"[trader exits] 실패: {e}")
        _time.sleep(1800)


@app.on_event("startup")
def start_trader_exits_scheduler():
    _threading.Thread(target=_trader_exits_loop, daemon=True, name="trader-exits").start()
    print("[trader exits] 섀도우 T 매도 규칙 학습 스케줄러 시작 (장 마감 뒤 하루 1회)")


def _daily_picks_loop():
    """AI 타점 포착(국내) 평일 09:05 자동 1회 — 버튼으로 이미 돌렸으면 건너뛴다(이중 과금 방지)."""
    import daily_picks as _dp
    from datetime import datetime
    tried = ""
    _time.sleep(90)
    while True:
        try:
            now = datetime.now(); today = now.strftime("%Y-%m-%d")
            if tried != today and _dp.due(now):
                tried = today   # 실패해도 하루 한 번만 — 실패 연타로 과금이 새지 않게
                _dp.run()
        except Exception as e:
            print(f"[daily picks] 실패: {e}")
        _time.sleep(60)


@app.on_event("startup")
def start_daily_picks_scheduler():
    _threading.Thread(target=_daily_picks_loop, daemon=True, name="daily-picks").start()
    print("[daily picks] AI 타점 포착 자동 실행 스케줄러 시작 (평일 09:05, 놓치면 15:20 전 따라잡기)")


@app.on_event("startup")
def start_autopsy_scheduler():
    t = _threading.Thread(target=_autopsy_loop, daemon=True)
    t.start()
    print("[autopsy] 일일 승자 해부 스케줄러 시작 (평일 15:50)")


# ── 10-b. 시나리오 적중률 자동 추적 스케줄러 ──────────────────────────────────
_LAST_SCENARIO_TRACK_DATE = ""

def _scenario_tracking_loop():
    """매일 오전 07:00 KST에 시나리오 등장 종목의 가격 추적을 자동 실행.
    미국장 마감(~05:00 KST) 이후라 직전 미국·한국 세션을 모두 반영하며,
    수동 '추적 실행' 없이도 매일 적중률이 갱신된다. (주말 포함 — 금요일 미국장
    데이터가 토요일 새벽에 들어오므로 매일 점검)
    track_scenario_stocks_performance는 블로킹(~20초)이지만 이 데몬 스레드에서만
    돌아 요청 처리/이벤트 루프를 막지 않는다."""
    global _LAST_SCENARIO_TRACK_DATE
    import datetime as _dt
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            # catch-up: 07시 정각이 아니라 '07시 이후 처음 살아있는 시점'에 그날 1회 실행.
            #   (노트북이 07:00~07:59에 안 켜져 있으면 통째로 스킵되던 버그 — 대부분의 아침 누락 원인)
            if now.hour >= 7 and _LAST_SCENARIO_TRACK_DATE != today:
                try:
                    from ai_engine import track_scenario_stocks_performance
                    r = track_scenario_stocks_performance()
                    _LAST_SCENARIO_TRACK_DATE = today
                    print(f"[scenario track] 자동 추적 완료: {r.get('updated_now', 0)}건 갱신 ({today})")
                    # [노이즈 절감] 시나리오 적중률 텔레그램 발송 비활성 — 앱 내 시나리오 화면에서 확인.
                    #   추적 계산(track_scenario_stocks_performance)은 유지 = 적중률 데이터는 계속 갱신됨.
                except Exception as e:
                    print(f"[scenario track] 자동 추적 오류: {e}")
                # 테마 이름표 채우기 (v3.194.0) — 규칙 기반이라 과금 0원.
                #   신규 행은 저장 시점에 이미 붙지만, 저장 경로가 여러 갈래라(리서치 워처·
                #   시나리오 딥다이브·커스텀 이슈) 빈 행이 생길 수 있다. 빈 것만 훑는 싼 경로.
                try:
                    from db import backfill_scenario_themes
                    tb = backfill_scenario_themes()
                    if tb.get("scanned"):
                        print(f"[theme label] 이름표 보강 {tb.get('scanned')}행 "
                              f"(테마 커버리지 {tb.get('theme_coverage_pct')}%)")
                except Exception as e:
                    print(f"[theme label] 오류: {e}")
                # 시나리오 방향 채우기 (v3.212.0) — 실측 적중률 배지의 축. 로그로 되짚어 과금 0원.
                try:
                    from db import backfill_scenario_directions
                    bd = backfill_scenario_directions()
                    if bd.get("filled"):
                        print(f"[scenario direction] 방향 보강 {bd.get('filled')}행")
                except Exception as e:
                    print(f"[scenario direction] 오류: {e}")
                # 스크리너·에이전트 지수 수익률 채우기 (v3.214.0) — 'AI 기능별 실적'을 시장 대비로 맞춘다.
                try:
                    from ai_engine import backfill_perf_benchmarks
                    pb = backfill_perf_benchmarks()
                    if pb.get("screener") or pb.get("agent"):
                        print(f"[perf bench] 스크리너 {pb.get('screener')}행 · 에이전트 {pb.get('agent')}행")
                except Exception as e:
                    print(f"[perf bench] 오류: {e}")
                # 포착 시점 5일 모멘텀 소급 적재 (v3.195.0) — 뒷북 여부 판정의 재료.
                #   일일 추적은 '아직 안 끝난 행'만 보므로 이미 끝난 과거 행은 여기서 채운다.
                #   회당 티커 120개로 제한 — 며칠에 걸쳐 채워지고 그동안 다른 작업을 막지 않는다.
                try:
                    from ai_engine import backfill_scenario_mom5
                    mb = backfill_scenario_mom5(max_tickers=120)
                    if mb.get("filled"):
                        print(f"[mom5] 소급 적재 {mb.get('filled')}행 "
                              f"(커버리지 {mb.get('coverage_pct')}% · 남은 티커 {mb.get('tickers_left')})")
                except Exception as e:
                    print(f"[mom5] 오류: {e}")
                # 과거 행 진입가 재계산 (v3.203.0) — '등장일 종가'→'등장 순간 진입가'.
                #   일일 추적은 끝난 행을 다시 보지 않으므로 여기서 회당 티커 150개씩 고친다.
                try:
                    from ai_engine import rebase_scenario_entries
                    rb = rebase_scenario_entries(max_tickers=150)
                    if rb.get("rebased"):
                        print(f"[entry rebase] {rb.get('rebased')}행 재계산 "
                              f"(남은 티커 {rb.get('tickers_left')})")
                except Exception as e:
                    print(f"[entry rebase] 오류: {e}")
                # 그날 시장 판단 채점 (v3.208.0) — 판단일 지수 시가→종가(d1)·5거래일(d5). 과금 0.
                try:
                    from market_judgment import track_judgment_outcomes
                    jo = track_judgment_outcomes()
                    if jo.get("updated"):
                        print(f"[market judgment] 결과 채점 {jo['updated']}건 ({today})")
                except Exception as e:
                    print(f"[market judgment] 채점 오류: {e}")
                # AI추천 사후 성과(d1/d3/d7) 측정 — AI 호출 없이 가격만 사용
                try:
                    from ai_engine import track_ai_recommendation_outcomes
                    ar = track_ai_recommendation_outcomes()
                    print(f"[ai-rec track] AI추천 성과 측정: {ar.get('updated_now', 0)}건 갱신 ({today})")
                except Exception as e:
                    print(f"[ai-rec track] 오류: {e}")
                # 모델 그림자 비교 결과 채점 (v3.210.0) — 현행 vs 신형 매매 판단에 d1/d3/d7 수익률. 과금 0.
                try:
                    from model_shadow import grade_pending
                    ms = grade_pending()
                    print(f"[model shadow] 결과 채점 {ms.get('updated', 0)}건 (대기 {ms.get('pending', 0)}) ({today})")
                except Exception as e:
                    print(f"[model shadow] 채점 오류: {e}")
                # 종목분석 이력 사후 성과 측정 (v3.140.0) — 적중률 검증의 실제 데이터원.
                # 위 ai-rec 추적은 ai_recommendations에 데이터가 들어오는 경로가 없어 계속
                # 빈 테이블을 돌고 있었다. 실제로 쌓이는 쪽은 analysis_history이므로 이쪽을 추적한다.
                try:
                    from ai_engine import track_analysis_history_outcomes
                    an = track_analysis_history_outcomes()
                    print(f"[analysis track] 종목분석 성과 측정: {an.get('updated_now', 0)}건 갱신 ({today})")
                except Exception as e:
                    print(f"[analysis track] 오류: {e}")
                # ── 교차검증 성과 원장 (v3.173.0) ─────────────────────────
                # 화면은 "겹칠수록 승률이 높다"고 단언해 왔지만 한 번도 측정된 적이 없었다.
                # 픽과 대조군(패턴스크리너 단독)을 같이 쌓고 사후 수익률을 채운다. 과금 0.
                # 순서 주의: 적재가 먼저다 — 오늘 성립한 픽을 넣고 나서 채워야 한 주기를 안 버린다.
                try:
                    from db import snapshot_confluence_picks
                    cf = snapshot_confluence_picks()
                    from ai_engine import track_confluence_outcomes
                    cft = track_confluence_outcomes()
                    print(f"[confluence] 픽 적재 {cf.get('inserted', 0)}건 / "
                          f"성과 갱신 {cft.get('updated_now', 0)}건 ({today})")
                except Exception as e:
                    print(f"[confluence] 오류: {e}")
                # 자체 ML 통합 학습샘플 보강 — 추천 종목의 판단시점 지표+결과를 과거 데이터로 채움
                try:
                    from ml_model import track_ml_sample_outcomes
                    ms = track_ml_sample_outcomes()
                    print(f"[ml sample] 학습샘플 보강: {ms.get('updated_now', 0)}건 ({today})")
                except Exception as e:
                    print(f"[ml sample] 오류: {e}")
                # ── 검증 원장 알림 (v3.148.0) ──────────────────────────────
                # verify_check.py는 사람이 터미널에서 돌려야만 보인다. 터미널을 닫아두면
                # 판정 시점이 와도 아무도 모른다 — 그래서 24시간 떠 있는 백엔드가 매일 확인해
                # **새로 [DUE]가 된 항목만** 텔레그램으로 알린다.
                # 이미 알린 항목은 다시 안 보낸다(ai_cache에 마지막 통지 집합 보관) — 안 그러면
                # 항목이 DUE로 남아 있는 동안 매일 같은 알림이 온다.
                try:
                    import sys as _sys
                    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                    if _root not in _sys.path:
                        _sys.path.insert(0, _root)
                    from verify_check import due_summary
                    from db import load_ai_cache, save_ai_cache
                    _due_ids, _due_txt = due_summary()
                    _prev = set(load_ai_cache("verify_due_notified") or [])
                    _new = _due_ids - _prev
                    if _new and _due_txt:
                        from telegram_bot import send_message
                        send_message(_due_txt)
                        print(f"[verify] 신규 DUE 알림 발송: {sorted(_new)} ({today})")
                    # DUE에서 벗어난 항목은 집합에서 빠져 다음에 다시 DUE가 되면 재알림된다.
                    save_ai_cache("verify_due_notified", sorted(_due_ids), 24 * 30)
                except Exception as e:
                    print(f"[verify] 원장 확인 오류: {e}")
                # v4.0 승격 게이트 감시 (v3.206.1) — 통과한 첫날 텔레그램 1회.
                #   통과 지평 집합을 ai_cache에 두어, 새 지평이 통과할 때만 다시 알린다.
                #   게이트에서 떨어지면 집합에서 빠지므로 다시 통과하면 재알림된다.
                # 자동 승격 (v3.207.0) — STREAK_DAYS일 연속 통과하면 4.0.0으로 올리고 커밋·푸시.
                #   하루라도 미통과면 연속 일수는 0으로 돌아간다. 이미 4 이상이면 감시만 멈춘다.
                try:
                    from db import check_v4_gate, format_v4_gate_message, load_ai_cache, save_ai_cache
                    from version_promote import current_version, promote_to_v4, STREAK_DAYS
                    if int(current_version().split(".")[0]) < 4:
                        from telegram_bot import send_message
                        _gate = check_v4_gate()
                        _prev_g = set(load_ai_cache("v4_gate_notified") or [])
                        _now_g = set(_gate["passed_horizons"])
                        _st = load_ai_cache("v4_gate_streak") or {}
                        if _gate["passed"]:
                            _n = _st.get("n", 0) + (0 if _st.get("last") == today else 1)
                        else:
                            _n = 0
                        save_ai_cache("v4_gate_streak", {"last": today, "n": _n}, 24 * 30)
                        if _now_g - _prev_g:
                            send_message(format_v4_gate_message(_gate)
                                         + f"\n\n{STREAK_DAYS}일 연속 통과하면 4.0.0으로 자동 승격합니다. (현재 {_n}일째)")
                            print(f"[v4 gate] 통과 알림 발송: {sorted(_now_g)} ({today})")
                        save_ai_cache("v4_gate_notified", sorted(_now_g), 24 * 30)
                        if _n >= STREAK_DAYS:
                            _pr = promote_to_v4(_gate)
                            print(f"[v4 gate] 자동 승격: {_pr}")
                            if _pr.get("promoted"):
                                _tail = ("커밋·푸시 완료" if _pr.get("pushed")
                                         else f"⚠️ {_pr.get('error', '푸시 안 됨')}")
                                send_message(f"🎉 <b>스톡시 v4.0.0 승격</b>\nML 게이트 {_n}일 연속 통과 "
                                             f"(이전 v{_pr['from']}) — {_tail}")
                            elif _pr.get("error"):
                                # 커밋 실패 시 파일은 되돌려져 있고 내일 다시 시도한다.
                                send_message(f"⚠️ v4.0.0 자동 승격 실패 — 내일 재시도\n{_pr['error'][:300]}")
                except Exception as e:
                    print(f"[v4 gate] 확인 오류: {e}")
                # 자체 ML 자동 재학습 — 샘플 보강 직후 1회 (scikit-learn 로컬·무과금).
                #   MIN_SAMPLES 미만 horizon은 train_model이 알아서 보류(trained=False).
                try:
                    import os as _os
                    from ml_model import train_all, _model_path, HORIZONS
                    # 학습 전, 어떤 horizon이 아직 '모델 없음'이었는지 기록(첫 학습 감지용)
                    _was_missing = {h for h in HORIZONS if not _os.path.exists(_model_path(h))}
                    _tr = train_all()
                    _done = {h: r.get("samples") for h, r in _tr.items() if r.get("trained")}
                    print(f"[ml train] 자동 재학습: {_done or '학습된 모델 없음(데이터 부족)'} ({today})")
                    # 직전엔 모델이 없었는데 이번에 처음 학습된 horizon → 텔레그램 1회 알림
                    _newly = [h for h in _was_missing if _tr.get(h, {}).get("trained")]
                    if _newly:
                        _label = {"d3": "단타(d3)", "d7": "스윙(d7)", "d20": "중장기(d20)"}
                        _lines = [f"• {_label.get(h, h)}: 표본 {_tr[h].get('samples')}건, AUC {_tr[h].get('cv_auc')}" for h in _newly]
                        try:
                            from telegram_bot import send_message
                            send_message("🤖 <b>자체 ML 모델 신규 학습 완료</b>\n" + "\n".join(_lines) +
                                         "\n\n성과 탭의 'ML 모델 현황'에서 확인하세요.")
                        except Exception as _te:
                            print(f"[ml train] 텔레그램 알림 실패: {_te}")
                except Exception as e:
                    print(f"[ml train] 오류: {e}")
                # 패턴 스크리너 백테스트(+1/+3/+7일) — 그동안 수동 실행만 가능했던 것을 자동화
                try:
                    from ai_engine import backtest_screener_picks
                    bt = backtest_screener_picks()
                    print(f"[screener bt] 스크리너 백테스트 갱신: {(bt or {}).get('backtested', 0)}건 ({today})")
                except Exception as e:
                    print(f"[screener bt] 오류: {e}")
                # 보유 종목 일별 스냅샷 (특정일 보유 복원용) — KR 현재가로 평가손익 기록
                try:
                    from db import save_portfolio_snapshot
                    def _kr_price(tk):
                        if str(tk).strip().isdigit():
                            from data_kr import get_kr_stock_price
                            d = get_kr_stock_price(str(tk).strip())
                            return float((d or {}).get("price") or 0) or None
                        return None
                    sr = save_portfolio_snapshot(price_lookup=_kr_price)
                    print(f"[pf snapshot] 보유 스냅샷 저장: {sr.get('saved', 0)}건 ({today})")
                except Exception as e:
                    print(f"[pf snapshot] 오류: {e}")
                # EV/EBITDA 일별 스냅 — 보유+즐겨찾기 US 종목 (자체 밴드 누적, 종목당 딜레이로 yfinance 보호)
                try:
                    from db import get_db_conn
                    from valuation_score import snapshot_ev_ebitda_for
                    _conn = get_db_conn(); _cur = _conn.cursor()
                    _us = set()
                    for _tbl in ("portfolio", "favorites"):
                        try:
                            for _row in _cur.execute(f"SELECT ticker FROM {_tbl}").fetchall():
                                _t = str(_row["ticker"]).strip().upper()
                                if _t and not _t.isdigit():   # US만 (EV/EBITDA는 US만 존재)
                                    _us.add(_t)
                        except Exception:
                            pass
                    _conn.close()
                    if _us:
                        _es = snapshot_ev_ebitda_for(list(_us))
                        print(f"[ev snap] EV/EBITDA 일별 스냅: {_es.get('saved', 0)}/{_es.get('requested', 0)}건 ({today})")
                except Exception as e:
                    print(f"[ev snap] 오류: {e}")
                # 내 패턴 스크리너 — 매일 자동 실행(교차검증에 '패턴스크리너' 엔진이 매일 기여, 회당 ~5원)
                try:
                    from ai_engine import screen_by_my_pattern
                    from db import save_screener_picks
                    _pr = screen_by_my_pattern()
                    if _pr.get("top_picks"):
                        save_screener_picks(_pr["top_picks"])
                        print(f"[pattern screen] 자동 스크리닝 저장: {len(_pr['top_picks'])}건 ({today})")
                    elif _pr.get("error"):
                        print(f"[pattern screen] 스킵: {_pr['error']}")
                except Exception as e:
                    print(f"[pattern screen] 오류: {e}")
                # [v3.220.0] 미국 패턴 스크리너 — 미국장 마감 뒤(07시)라 전날 미국 세션이 반영된다.
                # 후보 목록(S&P500 눌림목)을 먼저 새로 만들고, 실패(속도 제한 등)하면 4일 이내 목록을 쓴다.
                try:
                    import pullback_universe as _pu
                    try:
                        _pu.build_us()
                    except Exception as _be:
                        print(f"[pattern screen US] 후보 생성 실패(기존 목록 사용): {_be}")
                    from ai_engine import screen_by_my_pattern
                    from db import save_screener_picks
                    _pu_r = screen_by_my_pattern("us")
                    if _pu_r.get("top_picks"):
                        save_screener_picks(_pu_r["top_picks"], "us")
                        print(f"[pattern screen US] 자동 스크리닝 저장: {len(_pu_r['top_picks'])}건 ({today})")
                    elif _pu_r.get("error"):
                        print(f"[pattern screen US] 스킵: {_pu_r['error']}")
                except Exception as e:
                    print(f"[pattern screen US] 오류: {e}")
        except Exception:
            pass
        _time.sleep(300)   # 5분마다 체크


@app.on_event("startup")
def start_scenario_tracking_scheduler():
    t = _threading.Thread(target=_scenario_tracking_loop, daemon=True)
    t.start()
    print("[scenario track] 시나리오 적중률 추적 스케줄러 시작 (매일 07:00)")


# ── 10-b1b. 메인 시나리오 아침 보충 (평일 08~11시 그날 1회 — 부팅·상시가동 무관) ──
_LAST_MAIN_SCENARIO_DATE = ""
_MAIN_SCENARIO_ATTEMPTS: dict = {}   # {date: 시도횟수} — 실패 무한 재시도(과금 폭주) 방지
_LAST_JUDGE_DATE = ""
_JUDGE_ATTEMPTS: dict = {}           # 시장 판단 실패 재시도 상한 (v3.208.0)

def _notify_scenario_failure(today: str, error) -> None:
    """[v3.226.0] 그날 시나리오 3회 시도가 모두 실패하면 텔레그램 1회(무과금).
    11-25~12-03 크레딧 소진으로 7거래일이 빈 걸 아무도 몰랐다 — 로그에만 남았기 때문.
    연속 결측 거래일 수를 같이 보여 줘 '며칠째 비었는지'가 한눈에 보이게 한다."""
    try:
        from db import load_ai_cache, save_ai_cache, load_daily_market_log
        if load_ai_cache(f"scenario_fail_notified_{today}"):
            return   # 재시작해도 같은 날 두 번 안 보낸다
        import datetime as _dt
        from telegram_bot import send_message, short_error, esc
        miss, d = 0, _dt.date.fromisoformat(today)
        for _ in range(30):   # 오늘 포함, 거꾸로 세며 평일 중 기록 없는 날
            if d.weekday() < 5:
                if load_daily_market_log(str(d), "scenarios"):
                    break
                miss += 1
            d -= _dt.timedelta(days=1)
        reason = short_error(error)
        tip = ("충전 후 오전 11시 전이면 그날 바로 다시 만듭니다. 그 뒤면 다음 날 06:10부터."
               if "크레딧" in reason else "백엔드 로그(backend.log)의 [main scenario] 줄을 확인하세요.")
        msg = (f"🚨 <b>오늘 시나리오 생성 실패</b> · {today[5:].replace('-', '/')}\n\n"
               f"원인: <b>{esc(reason)}</b>\n"
               f"연속 결측: <b>{miss}거래일째</b> (빠진 날은 소급 불가)\n\n"
               f"{esc(tip)}")
        if send_message(msg):
            save_ai_cache(f"scenario_fail_notified_{today}", {"sent": True}, 24)
            print(f"[main scenario] 실패 알림 발송 ({today}, 연속 {miss}일)")
    except Exception as e:
        print(f"[main scenario] 실패 알림 오류: {e}")


def _main_scenario_morning_loop():
    """평일 아침(08~11시) 오늘 메인 시나리오 캐시가 없으면 1회 생성.
    06:10 미국장 슬롯을 PC가 꺼져 놓치거나 월요일(06:10 슬롯 없음)인 빈틈을 메운다.

    [비용 가드 v3.110.2] 07-06 폭주 사후분석: 캐시 만료 + 생성 실패(파싱)가 겹치자
    5분마다 무한 재시도 + 대시보드 자동생성과 중복 → 15분에 9회(422원) 과금.
    → ①시간창 08~11시 제한(기존 hour>=8은 사실상 종일 조건이었음)
      ②하루 최대 3회 시도 후 그날 중단  ③TTL 12→16h(저녁까지 커버, 밤 재생성 차단)."""
    global _LAST_MAIN_SCENARIO_DATE, _LAST_JUDGE_DATE
    import datetime as _dt
    _time.sleep(20)   # 서버 안정화 후 시작
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (now.weekday() < 5 and 8 <= now.hour < 11
                    and _LAST_MAIN_SCENARIO_DATE != today
                    and _MAIN_SCENARIO_ATTEMPTS.get(today, 0) < 3):
                from db import load_ai_cache, save_ai_cache, save_daily_market_log
                existing = load_ai_cache("market_scenarios_latest")
                if existing and "error" not in existing:
                    _LAST_MAIN_SCENARIO_DATE = today   # 이미 있음 → 생성 스킵(비용 0)
                    from db import ensure_today_scenario_log
                    ensure_today_scenario_log()   # 다른 경로가 만든 캐시면 날짜별 로그가 빠져 있다(v3.208.1)
                    print(f"[main scenario] 오늘 메인 시나리오 이미 존재 → 보충 스킵 ({today})")
                else:
                    _MAIN_SCENARIO_ATTEMPTS[today] = _MAIN_SCENARIO_ATTEMPTS.get(today, 0) + 1
                    from ai_engine import generate_market_scenarios
                    try:
                        res = generate_market_scenarios()
                    except Exception as _ge:   # 예외도 실패로 세야 3회째에 알림이 나간다
                        res = {"error": str(_ge)}
                    if res and "error" not in res:
                        save_ai_cache("market_scenarios_latest", res, 16)   # 16h — 아침 생성이 밤까지 커버
                        try:
                            save_daily_market_log("scenarios", res)   # 역사 누적도 함께
                        except Exception:
                            pass
                        _LAST_MAIN_SCENARIO_DATE = today
                        print(f"[main scenario] 아침 보충 생성 완료 ({today})")
                    else:
                        print(f"[main scenario] 아침 보충 실패 ({_MAIN_SCENARIO_ATTEMPTS[today]}/3회) — "
                              f"{'오늘 중단' if _MAIN_SCENARIO_ATTEMPTS[today] >= 3 else '다음 틱 재시도'} ({today})")
                        if _MAIN_SCENARIO_ATTEMPTS[today] >= 3:
                            _notify_scenario_failure(today, (res or {}).get("error", "결과 없음"))
            # 오늘 시나리오 텔레그램 1통 (v3.227.0) — 어느 경로로 만들어졌든 날짜별 기록이 생기면 1회.
            #   보낸 표시는 ai_cache에 둬서 재시작해도 같은 날 두 번 안 간다. 주말·11시 이후 생성분은 안 보냄.
            if now.weekday() < 5 and 6 <= now.hour < 11:
                try:
                    from db import load_ai_cache, save_ai_cache, load_daily_market_log
                    _sk = f"scenario_alert_sent_{today}"
                    if not load_ai_cache(_sk):
                        _log = load_daily_market_log(today, "scenarios")
                        if _log and _log.get("issues"):
                            from ai_engine import compose_main_scenario_alert
                            from telegram_bot import send_message
                            _txt = compose_main_scenario_alert(_log)
                            if _txt and send_message(_txt):
                                save_ai_cache(_sk, {"sent": True}, 24)
                                print(f"[main scenario] 텔레그램 발송 ({today}, 이슈 {len(_log['issues'])}개)")
                except Exception as _ae:
                    print(f"[main scenario] 텔레그램 발송 오류: {_ae}")
            # 그날 시장 판단 (v3.208.0) — 오늘 시나리오가 생긴 뒤 1회. 시나리오가 어느 경로로
            #   만들어졌든(시작 시·아침 보충·화면 요청) 오늘 날짜 로그만 읽으므로 여기 한 곳이면 된다.
            #   국내 판단은 09:00 전에 만든 것만 채점된다(pre_open) — 5분 틱이라 08:3x 생성분은 제때 잡힌다.
            if (now.weekday() < 5 and 8 <= now.hour < 11 and _LAST_JUDGE_DATE != today
                    and _JUDGE_ATTEMPTS.get(today, 0) < 3):
                from market_judgment import judge_market_today
                try:
                    _jr = judge_market_today()
                except Exception as _je:   # 예외도 시도로 센다 — 안 세면 5분마다 유료 호출이 반복된다
                    _jr = {"error": str(_je)}
                if _jr.get("saved") or _jr.get("skipped") == "exists":
                    _LAST_JUDGE_DATE = today
                elif _jr.get("skipped") != "no_scenarios":   # 시나리오 대기는 시도 횟수로 안 센다
                    _JUDGE_ATTEMPTS[today] = _JUDGE_ATTEMPTS.get(today, 0) + 1
                    print(f"[market judgment] 실패 {_JUDGE_ATTEMPTS[today]}/3: {_jr}")
        except Exception as e:
            print(f"[main scenario] 보충 루프 오류: {e}")
        _time.sleep(300)   # 5분마다 체크


@app.on_event("startup")
def start_main_scenario_morning_scheduler():
    t = _threading.Thread(target=_main_scenario_morning_loop, daemon=True)
    t.start()
    print("[main scenario] 메인 시나리오 아침 보충 스케줄러 시작 (평일 08:00 이후 1회)")


# ── 10-b2. 복합 스크리너 OHLC 캐시 워밍 (첫 '전체' 호출 120초 타임아웃 방지) ────────
def _screener_warm_loop():
    """복합 스크리너의 무거운 '전체' 섹터 OHLC를 캐시 TTL(2h) 만료 전에 미리 채운다.
    서버 시작 직후 1회 + 이후 110분마다. 사용자의 첫 스크리닝이 즉시 응답하게 한다."""
    while True:
        try:
            from api.routers.screener import warm_screener_cache
            # US '전체'는 종목군이 방대하고 상폐/정크 티커가 많아 yfinance가 장시간 매달림 → KR만 워밍.
            # (US는 사용자가 특정 섹터 선택 시 on-demand로 캐싱; timeout+서킷으로 보호)
            r = warm_screener_cache(sectors=("전체",), markets=("KR",))
            print(f"[screener warm] 캐시 워밍 완료: {r}")
        except Exception as e:
            print(f"[screener warm] 워밍 오류: {e}")
        _time.sleep(6600)   # 110분 (TTL 7200초보다 짧게 → 만료 전 재충전)


@app.on_event("startup")
def start_screener_warm_scheduler():
    t = _threading.Thread(target=_screener_warm_loop, daemon=True)
    t.start()
    print("[screener warm] 복합 스크리너 캐시 워밍 스케줄러 시작 (시작 시 + 110분마다)")


# ── 10-b3. 리서치 텔레그램 채널 워처 (이슈 자동 수집·요약·푸시) ────────────────────
def _research_watch_loop():
    """RESEARCH_TG_CHANNELS 설정 시, 25분마다 리서치 채널의 신규 글을 요약해 텔레그램 푸시."""
    import os
    if not os.environ.get("RESEARCH_TG_CHANNELS", "").strip():
        print("[research watch] RESEARCH_TG_CHANNELS 미설정 — 워처 비활성")
        return
    _time.sleep(30)   # 서버 안정화 후 시작
    while True:
        try:
            from research_watcher import run_research_watch
            # [노이즈 절감] 수집·AI 요약(학습/시나리오 자동등록)은 유지하되 텔레그램 푸시는 OFF.
            r = run_research_watch(push=False)
            print(f"[research watch] {r}")
        except Exception as e:
            print(f"[research watch] 오류: {e}")
        _time.sleep(1500)   # 25분


@app.on_event("startup")
def start_research_watch_scheduler():
    t = _threading.Thread(target=_research_watch_loop, daemon=True)
    t.start()
    print("[research watch] 리서치 채널 워처 스케줄러 시작 (설정 시 25분마다)")


# ── 10-b4. 관심종목 촉매 알림(B) + 실적 임박 경고(C) ──────────────────────────────
def _watchlist_alert_loop():
    """평일 장중 15분마다 관심종목 급변동 스캔, 1일 1회 실적 임박 경고."""
    import datetime as _dt
    _time.sleep(45)
    _last_earnings_date = ""
    while True:
        try:
            now = _dt.datetime.now()
            wd = now.weekday()
            # 촉매 스캔: 평일 09~익일 06시(KR장+US장 커버) 15분마다
            if wd <= 4 and (now.hour >= 9 or now.hour <= 6):
                try:
                    from watchlist_alerts import run_catalyst_scan
                    run_catalyst_scan(push=True)
                except Exception as e:
                    print(f"[catalyst] 오류: {e}")
            # 실적 경고: 매일 08시대 1회
            today = now.strftime("%Y-%m-%d")
            if now.hour == 8 and _last_earnings_date != today:
                try:
                    from watchlist_alerts import run_earnings_alert
                    r = run_earnings_alert(push=True, within=2)
                    _last_earnings_date = today
                    print(f"[earnings] {r}")
                except Exception as e:
                    print(f"[earnings] 오류: {e}")
        except Exception:
            pass
        _time.sleep(900)   # 15분


@app.on_event("startup")
def start_watchlist_alert_scheduler():
    t = _threading.Thread(target=_watchlist_alert_loop, daemon=True)
    t.start()
    print("[watchlist] 촉매/실적 알림 스케줄러 시작 (장중 15분 / 실적 08시)")


# ── 10-c. 외국인·기관 수급 일일 스냅샷 스케줄러 (세력 자금 이동 추적용) ──────────
_LAST_SUPPLY_SNAPSHOT_DATE = ""
_SUPPLY_SNAPSHOT_ATTEMPTS: dict = {}   # {date: 시도횟수} — 휴장일 무한 재시도 방지
_SUPPLY_SNAPSHOT_NEXT_TS = 0.0         # 실패 후 다음 시도 허용 시각 — 재시도 10분 간격

def _supply_snapshot_loop():
    """평일 장 마감(15:45 KST) 이후 '아무 때나' 외국인·기관 수급 스냅샷을 DB에 적재.
    매일 쌓여야 day-over-day 세력 자금 이동/이상급증(detect_supply_rotation·detect_abnormal_supply)이 동작한다.

    [강건화] 과거엔 15:45~15:59 15분 창에만 트리거돼, 노트북 배포 특성상 그 순간 백엔드가
    안 떠 있으면 그날치를 영영 놓쳤다(6/23 이후 전면 중단의 원인). 이제:
      ① 창 확대: 15:45 이후면 저녁·밤 아무 때나 오늘치 미적재 시 즉시 적재.
      ② 시작 시 캐치업: 루프 첫 iteration에서 바로 조건 평가 → 뒤늦게 켜도 그날치 확보.
    DB에 오늘치가 이미 있으면(재시작 후에도) 건너뛴다.
    [v3.110.3] 07-06 실측: KIS 가집계가 15:55경에야 발행돼 기존 2분×5회(15:46~54) 창이
    전부 헛스윙 → 실패 시 재시도를 10분 간격·최대 8회로 변경(15:45~17시대 커버)."""
    global _LAST_SUPPLY_SNAPSHOT_DATE, _SUPPLY_SNAPSHOT_NEXT_TS
    import datetime as _dt
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            after_close = now.hour > 15 or (now.hour == 15 and now.minute >= 45)
            if (now.weekday() < 5 and after_close and _LAST_SUPPLY_SNAPSHOT_DATE != today
                    and _time.time() >= _SUPPLY_SNAPSHOT_NEXT_TS):
                # 재시작 대비: DB에 오늘치가 이미 있으면 재적재하지 않고 완료 처리
                already = False
                try:
                    from db import load_frgn_inst_snapshot_dates
                    already = today in (load_frgn_inst_snapshot_dates(1) or [])
                except Exception:
                    pass
                if already:
                    _LAST_SUPPLY_SNAPSHOT_DATE = today
                elif _SUPPLY_SNAPSHOT_ATTEMPTS.get(today, 0) < 8:
                    _SUPPLY_SNAPSHOT_ATTEMPTS[today] = _SUPPLY_SNAPSHOT_ATTEMPTS.get(today, 0) + 1
                    try:
                        from data_kr import snapshot_frgn_inst_today, snapshot_sector_flow_today
                        r = snapshot_frgn_inst_today()
                        sr = snapshot_sector_flow_today()
                        saved = int(r.get("saved", 0) or 0)
                        if saved > 0:
                            _LAST_SUPPLY_SNAPSHOT_DATE = today   # 성공 시에만 완료 처리
                            print(f"[supply snapshot] 종목 {saved}건 / 섹터 {sr.get('sectors', 0)}개 ({today})")
                        else:
                            _SUPPLY_SNAPSHOT_NEXT_TS = _time.time() + 600   # 발행 지연 대비 10분 뒤 재시도
                            print(f"[supply snapshot] 데이터 없음(발행 지연/휴장) — 10분 후 재시도 {_SUPPLY_SNAPSHOT_ATTEMPTS[today]}/8 ({today})")
                    except Exception as e:
                        _SUPPLY_SNAPSHOT_NEXT_TS = _time.time() + 600   # 오류도 10분 간격으로만 재시도
                        print(f"[supply snapshot] 오류(10분 후 재시도): {e}")
        except Exception:
            pass
        _time.sleep(120)


@app.on_event("startup")
def start_supply_snapshot_scheduler():
    t = _threading.Thread(target=_supply_snapshot_loop, daemon=True)
    t.start()
    print("[supply snapshot] 수급 스냅샷 스케줄러 시작 (평일 15:45 이후 캐치업)")


# ── 10-d. 전 유저 패턴 학습 정기 재빌드 (Phase 6) ──────────────────────────────
def _pattern_rebuild_loop():
    """서버 시작 60초 후 1회 + 매일 04:00 KST에 전 유저 거래 통합 패턴 프로파일 재빌드.
    거래 변경 시에도 즉시 재빌드되지만, 신규 유저 데이터·서버 재시작 누락 방지용 안전망.
    build_pattern_profile는 순수 DB 집계라 Gemini 비용이 들지 않는다."""
    import datetime as _dt
    _time.sleep(60)
    try:
        from db import _rebuild_pattern_profile_bg
        _rebuild_pattern_profile_bg()
        print("[pattern] 시작 시 전 유저 패턴 학습 재빌드 완료")
    except Exception as e:
        print(f"[pattern] 시작 시 재빌드 오류: {e}")
    _last = ""
    while True:
        try:
            now = _dt.datetime.now()
            today = now.strftime("%Y-%m-%d")
            if now.hour == 4 and _last != today:
                from db import _rebuild_pattern_profile_bg
                _rebuild_pattern_profile_bg()
                _last = today
                print(f"[pattern] 일일 전 유저 패턴 학습 재빌드 완료 ({today})")
        except Exception as e:
            print(f"[pattern] 일일 재빌드 오류: {e}")
        _time.sleep(600)


@app.on_event("startup")
def start_pattern_rebuild_scheduler():
    t = _threading.Thread(target=_pattern_rebuild_loop, daemon=True)
    t.start()
    print("[pattern] 전 유저 패턴 학습 스케줄러 시작 (시작 시 + 매일 04:00)")


@app.on_event("startup")
def resume_gap_bulk_job():
    """서버 재시작으로 중단된 시간외 갭 일괄 분석 작업이 있으면 이어서 진행."""
    try:
        from api.routers.ai import resume_gap_bulk_job_if_any
        resume_gap_bulk_job_if_any()
    except Exception as e:
        print(f"[gap bulk] 재개 시도 오류: {e}")


@app.on_event("startup")
def resume_sector_backfill():
    """서버 재시작으로 중단된 섹터 흐름 백필이 있으면 자동 이어하기."""
    try:
        from data_kr import resume_sector_backfill_if_any
        resume_sector_backfill_if_any()
    except Exception as e:
        print(f"[sector backfill] 재개 시도 오류: {e}")

# ── 8. 백그라운드 태스크 ───────────────────────────────────────────────────────
import asyncio
from api.background import price_alert_loop

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(price_alert_loop())
    from api.agent import ai_trading_loop
    asyncio.create_task(ai_trading_loop())
    # FDR 미국 섹터 캐시 갱신 (백그라운드 스레드 — 완료까지 수분 소요)
    import threading
    def _refresh_fdr():
        try:
            from db import refresh_us_fdr_sector_cache
            refresh_us_fdr_sector_cache()
        except Exception:
            pass
    threading.Thread(target=_refresh_fdr, daemon=True).start()


@app.get("/api/config-status", tags=["시스템"])
def config_status():
    """각 외부 서비스 설정 여부를 확인합니다."""
    return {
        "gemini":   bool(os.environ.get("GEMINI_API_KEY")),
        "kis":      bool(os.environ.get("KIS_APP_KEY")),
        "gspread":  bool(os.environ.get("GSPREAD_CREDENTIALS")),
        "telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
    }
