"""
AI 분석 라우터 — Gemini AI 엔진 연동.

장기 실행 작업(30~120초)은 Server-Sent Events(SSE)로 스트리밍합니다.
프론트엔드는 EventSource API 또는 fetch+ReadableStream으로 수신합니다.

SSE 이벤트 형식:
  data: {"status": "running", "message": "진행 메시지"}\n\n
  data: {"status": "done",    "result":  { ... }}\n\n
  data: {"status": "error",   "message": "오류 메시지"}\n\n
"""
import asyncio
import json
import time
from fastapi import APIRouter, Body, Query, Depends
from api.auth import get_current_user, require_admin, consume_ai_credit, consume_one_credit, log_usage
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Any

router = APIRouter()


# ── Pydantic 요청 모델 ────────────────────────────────────────────────────────

class StockReportRequest(BaseModel):
    ticker: str
    current_price: float
    change_pct: float


class KrStockReportRequest(BaseModel):
    code:            str
    name:            str
    price_data:      dict
    investor_data:   list = []
    pattern_context: str | None = None   # 패턴 스크리너에서 호출 시 매칭 컨텍스트


class SellTimingRequest(BaseModel):
    ticker:        str
    name:          str
    avg_price:     float
    current_price: float
    market:        str = "KR"
    buy_reason:    str = ""   # 최초 매수 선정이유 (있으면 AI가 논리 유효성 코멘트)


class CustomIssueRequest(BaseModel):
    keyword: str


class ScenarioDetailRequest(BaseModel):
    issue_title:       str
    scenario_title:    str
    economic_analysis: str
    rising:            list = []
    falling:           list = []


class MindmapExpandRequest(BaseModel):
    topic:   str
    context: str = ""        # 지금까지 파고든 경로(상위 노드 라벨들을 ' > '로 연결)
    refresh: bool = False     # True면 캐시 무시하고 최신 이슈 반영해 재생성


class HotStockRequest(BaseModel):
    context: str = ""


class RealtimePicksRequest(BaseModel):
    market_data:   dict = {}
    volume_rank:   list = []
    change_rank:   list = []
    hot_sectors:   list = []
    investor_rank: list = []


class BoxPatternRequest(BaseModel):
    ticker:     str
    name:       str
    price_data: dict
    market:     str = "KR"



# ── SSE 유틸 ──────────────────────────────────────────────────────────────────

def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _sse_stream(task_fn, *args, progress_msg: str = "AI 분석 중...", **kwargs):
    """
    blocking 함수를 별도 스레드에서 실행하고 SSE로 결과를 스트리밍합니다.
    """
    yield _sse({"status": "running", "message": progress_msg})
    try:
        result = await asyncio.to_thread(task_fn, *args, **kwargs)
        yield _sse({"status": "done", "result": result})
    except Exception as exc:
        yield _sse({"status": "error", "message": str(exc)})


def _sse_response(generator) -> StreamingResponse:
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control":   "no-cache",
            "X-Accel-Buffering": "no",
            "Connection":      "keep-alive",
        },
    )


# ── AI 캐시 CRUD ─────────────────────────────────────────────────────────────

@router.get("/cache/{cache_key}")
def get_ai_cache(cache_key: str):
    from db import load_ai_cache
    data = load_ai_cache(cache_key)
    if data is None:
        return {"hit": False}
    return {"hit": True, "data": data}


@router.delete("/cache/{cache_key}")
def delete_cache(cache_key: str):
    from db import delete_ai_cache
    ok = delete_ai_cache(cache_key)
    return {"success": ok}


# ── 매크로 분석: 일간 주도 섹터 브리핑 (SSE) ──────────────────────────────────

@router.get("/daily-briefing")
async def daily_briefing(_credit: dict = Depends(consume_ai_credit)):
    """Google Search Grounding 기반 주도 섹터 브리핑 (SSE). 일반 유저는 크레딧 1 차감."""
    from ai_engine import generate_daily_briefing

    async def _gen():
        async for chunk in _sse_stream(
            generate_daily_briefing,
            progress_msg="🔍 Google Search 기반 주도 섹터 분석 중...",
        ):
            yield chunk

    return _sse_response(_gen())


# ── 매크로 분석: 마인드맵 ─────────────────────────────────────────────────────

@router.get("/market-commentary")
async def market_commentary(refresh: bool = False, user: dict = Depends(get_current_user)):
    """리딩방 스타일 '시장 해설' (왜 지금 장이 이렇게 움직이나) — SSE, 3시간 캐시.

    권한: 로그인 필수. 캐시는 누구나 읽기 전용으로 조회.
    새로 생성(refresh=true)은 관리자만 가능 — 일반 유저는 크레딧이 있어도 불가(읽기 전용)."""
    from ai_engine import generate_market_commentary
    from db import load_ai_cache, save_ai_cache, save_daily_market_log
    CACHE_KEY = "market_commentary_latest"
    is_admin = user.get("role") == "admin"

    async def _gen():
        # 일반 유저는 새로고침 불가 → 항상 캐시만. 관리자만 새로 생성.
        if not (refresh and is_admin):
            cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
            if cached:
                yield _sse({"status": "done", "result": cached, "from_cache": True})
                return
            if not is_admin:
                yield _sse({"status": "error", "message": "아직 생성된 시장 해설이 없습니다. 관리자가 생성하면 표시됩니다. (읽기 전용)"})
                return
        yield _sse({"status": "running", "message": "📰 시장 구조·수급·심리 분석 중..."})
        try:
            res = await asyncio.to_thread(generate_market_commentary)
            if res and "error" not in res:
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, res, 3)
                await asyncio.to_thread(save_daily_market_log, "commentary", res)  # 날짜별 역사 보관
            yield _sse({"status": "done", "result": res})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


@router.get("/mindmap")
async def mindmap(_credit: dict = Depends(consume_ai_credit)):
    """급등/급락 인과관계 Mermaid 마인드맵 생성 (SSE). 일반 유저는 크레딧 1 차감."""
    from ai_engine import generate_mindmap_data

    async def _gen():
        yield _sse({"status": "running", "message": "📊 마인드맵 생성 중..."})
        try:
            code = await asyncio.to_thread(generate_mindmap_data)
            yield _sse({"status": "done", "result": {"mermaid": code}})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 시나리오 분석: 오늘의 매크로 시나리오 ────────────────────────────────────

_SCENARIO_GEN_UNTIL = 0.0   # 시나리오 생성 쿨다운 만료시각 — 동시/연타 생성 이중과금 방지


@router.get("/scenarios")
async def market_scenarios(use_cache: bool = Query(True), user: dict = Depends(get_current_user)):
    """6대 매크로 이슈 A/B 시나리오 분석 (SSE). GSheet 캐시 우선 사용.

    권한: 로그인 필수. 캐시 결과는 누구나 읽기 전용으로 무료 조회.
    - 자동 로드(use_cache=true): 캐시 있으면 무료, 없으면 일반 유저는 읽기 전용(과금 없음).
    - 명시적 새로고침(use_cache=false): 일반 유저는 크레딧 1 차감, 관리자는 무제한."""
    from ai_engine import generate_market_scenarios
    from db import load_ai_cache, save_ai_cache, save_scenario_stocks, save_daily_market_log

    CACHE_KEY = "market_scenarios_latest"
    is_admin = user.get("role") == "admin"

    def _capture_main_scenario_stocks(res: dict):
        """메인 시나리오 등장 종목을 이슈별로 적중률 추적 대상에 저장."""
        try:
            for issue in res.get("issues", []) or []:
                title = str(issue.get("title") or "메인시나리오").strip()
                stocks = _extract_scenario_stocks({"issues": [issue]})
                if stocks:
                    save_scenario_stocks(f"[메인] {title}", title, stocks)
        except Exception as _e:
            print(f"[main scenario capture] 실패: {_e}")

    async def _gen():
        from ai_engine import _override_targets
        # 캐시 확인
        if use_cache:
            cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
            if cached and "error" not in cached:
                # 캐시는 생성 시 이미 타점이 계산돼 저장되므로 즉시 반환(조회 지연 제거).
                # 종목 가격 재조회(_override_targets)는 매 조회마다 수십 종목을 부르느라
                # 느렸음 → 생략. 적중률 추적 기록은 응답 후 백그라운드로.
                yield _sse({"status": "done", "result": cached, "from_cache": True})
                try:
                    asyncio.create_task(asyncio.to_thread(_capture_main_scenario_stocks, cached))
                except Exception:
                    pass
                return
            # 자동 로드인데 캐시가 없음 → 일반 유저는 읽기 전용(과금 없이 안내만).
            if not is_admin:
                yield _sse({"status": "error", "message": "아직 생성된 시나리오가 없습니다. 관리자가 생성하면 표시됩니다. (읽기 전용)"})
                return
        else:
            # 명시적 새로고침(생성) → 관리자 전용. 일반 유저는 읽기 전용(생성 불가).
            if not is_admin:
                yield _sse({"status": "error", "message": "시나리오 생성은 관리자만 가능합니다. 관리자가 생성하면 모두에게 표시됩니다. (읽기 전용)"})
                return

        # ── 중복 생성 가드 (v3.110.2) — 아침 보충 루프/다른 탭과 동시 생성 시 이중 과금 방지 ──
        import time as _t
        global _SCENARIO_GEN_UNTIL
        if _t.time() < _SCENARIO_GEN_UNTIL:
            yield _sse({"status": "error", "message": "시나리오 생성이 이미 진행 중이거나 방금 시도됐습니다. 4~5분 후 다시 시도해주세요. (중복 과금 방지)"})
            return
        _SCENARIO_GEN_UNTIL = _t.time() + 300   # 5분 쿨다운 (성공 시 캐시가 흡수, 실패 시 연타 차단)

        yield _sse({"status": "running", "message": "🔍 Google Search로 오늘의 매크로 이슈 분석 중... (최대 4분 소요)"})
        try:
            # 생성을 백그라운드 태스크로 돌리고 15초마다 하트비트 전송.
            # → 게이트웨이의 유휴 연결 끊김 방지 + 사용자에게 진행상황 표시. 한도 240초.
            _task = asyncio.create_task(asyncio.to_thread(generate_market_scenarios))
            _elapsed = 0
            result = None
            while True:
                try:
                    result = await asyncio.wait_for(asyncio.shield(_task), timeout=15)
                    break
                except asyncio.TimeoutError:
                    _elapsed += 15
                    if _elapsed >= 240:
                        _task.cancel()
                        yield _sse({"status": "error", "message": "AI 시나리오 분석 시간이 초과됐습니다 (240초). 잠시 후 다시 시도해주세요."})
                        return
                    yield _sse({"status": "running", "message": f"🔍 매크로 이슈 분석 중... ({_elapsed}초 경과)"})
            if "error" not in result:
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 12)
                await asyncio.to_thread(_capture_main_scenario_stocks, result)
                await asyncio.to_thread(save_daily_market_log, "scenarios", result)  # 날짜별 역사 보관
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 시나리오 분석: 커스텀 이슈 ───────────────────────────────────────────────

def _extract_scenario_stocks(result: dict) -> list:
    """시나리오 결과 dict에서 등장한 모든 종목 평탄화."""
    stocks = []
    issues = result.get("issues") or [result]
    for issue in issues:
        for sc in issue.get("scenarios", []) or []:
            # [확률 보정 v3.134.0] 시나리오의 확률·분기를 종목에 붙여 내려보낸다.
            # 이래야 나중에 "확률 70%대 시나리오의 수혜주가 실제로 더 올랐는가"를 검증할 수 있다.
            sc_prob = sc.get("probability_pct")
            sc_label = str(sc.get("label") or "").strip()
            sc_dir = str(sc.get("market_direction") or "").strip()
            for group, role in [("rising_stocks", "수혜"), ("falling_stocks", "피해"), ("theme_stocks", "테마")]:
                for s in sc.get(group, []) or []:
                    ticker = str(s.get("ticker") or "").strip()
                    name = str(s.get("name") or ticker).strip()
                    if ticker and name:
                        # theme_stocks만 horizon(단타/중장기) 보유. rising/falling은 미지정.
                        stocks.append({"ticker": ticker, "name": name, "role": role,
                                       "horizon": str(s.get("horizon") or "").strip(),
                                       "probability_pct": sc_prob, "scenario_label": sc_label,
                                       "market_direction": sc_dir})
    # 중복 제거 (티커 단위)
    seen = set()
    deduped = []
    for s in stocks:
        if s["ticker"] not in seen:
            seen.add(s["ticker"])
            deduped.append(s)
    return deduped


@router.post("/scenarios/custom")
async def custom_issue_scenario(req: CustomIssueRequest, _credit: dict = Depends(consume_ai_credit)):
    """사용자 지정 이슈 키워드 A/B 시나리오 (SSE)."""
    from ai_engine import analyze_custom_issue
    from db import load_ai_cache, save_scenario_stocks

    async def _gen():
        # 이전 캐시 확인
        ci_key = f"ci_{req.keyword[:40]}"
        cached = await asyncio.to_thread(load_ai_cache, ci_key)
        if cached:
            res = cached.get("result", cached)
            # 캐시여도 저장은 한 번 더 (첫 등장만 기록되도록 DB에서 dedup)
            stocks = _extract_scenario_stocks(res)
            if stocks:
                await asyncio.to_thread(save_scenario_stocks, req.keyword, res.get("title", req.keyword), stocks)
            yield _sse({"status": "done", "result": res, "from_cache": True})
            return

        yield _sse({"status": "running", "message": f"🔍 [{req.keyword}] 이슈 분석 중..."})
        try:
            result = await asyncio.to_thread(analyze_custom_issue, req.keyword)
            stocks = _extract_scenario_stocks(result)
            if stocks:
                await asyncio.to_thread(save_scenario_stocks, req.keyword, result.get("title", req.keyword), stocks)
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 마인드맵 탐색: 노드 펼치기 (가벼움·무크레딧·캐시) ──────────────────────────

@router.post("/scenarios/mindmap/expand")
async def mindmap_expand(req: MindmapExpandRequest, user: dict = Depends(get_current_user)):
    """[마인드맵 탐색] 주제 → 연관 세부 키워드. 검색X·thinking0이라 거의 무과금이고,
    크레딧을 차감하지 않는다(펼치기는 '탐색', 과금은 시나리오 본생성에서만).
    캐시(기본 72h)로 같은 주제 재클릭은 호출 없이 즉시 응답 → 비용 0."""
    from ai_engine import expand_mindmap_keywords
    from db import load_ai_cache, save_ai_cache

    key = f"mm_{(req.context + '>' + req.topic)[:80]}"
    if not req.refresh:
        cached = await asyncio.to_thread(load_ai_cache, key)
        if cached:
            res = dict(cached.get("result", cached))
            res["from_cache"] = True
            return res

    res = await asyncio.to_thread(expand_mindmap_keywords, req.topic, req.context)
    if res.get("keywords"):
        await asyncio.to_thread(save_ai_cache, key, {"result": res}, 72)
    return res


# ── 시나리오 심층 분석 ────────────────────────────────────────────────────────

@router.post("/scenarios/detail")
async def scenario_detail(req: ScenarioDetailRequest, _credit: dict = Depends(consume_ai_credit)):
    """특정 시나리오 심층 분석 (SSE)."""
    from ai_engine import generate_scenario_detail

    async def _gen():
        yield _sse({"status": "running", "message": "🔎 심층 분석 중... (최대 2분 소요)"})
        try:
            result = await asyncio.to_thread(
                generate_scenario_detail,
                req.issue_title,
                req.scenario_title,
                req.economic_analysis,
                req.rising,
                req.falling,
            )
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 미국 종목 AI 분석 리포트 ─────────────────────────────────────────────────

@router.post("/stock-report")
async def us_stock_report(req: StockReportRequest, _credit: dict = Depends(consume_ai_credit)):
    """미국 종목 AI 수급·단타·중장기 분석 (SSE). 캐시 12시간 적용."""
    from ai_engine import generate_stock_report
    from db import load_ai_cache, save_ai_cache

    CACHE_KEY = f"sr_us_v2_{req.ticker.upper()}"   # v2: 근거 팩·변동폭 앵커 도입(v3.138.0)

    async def _gen():
        # 1차 캐시 로드
        cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
        if cached:
            yield _sse({"status": "done", "result": cached, "from_cache": True})
            return

        yield _sse({"status": "running", "message": f"🔍 {req.ticker} 분석 중..."})
        try:
            result = await asyncio.to_thread(
                generate_stock_report,
                req.ticker,
                req.current_price,
                req.change_pct,
            )
            # 2차 캐시 저장 (파싱 실패/분석 오류 결과는 캐시하지 않아 일시적 오류가 12시간 고착되는 것 방지)
            if isinstance(result, dict) and "error" not in result and result.get("rating") != "분석 오류":
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 12)
                
            # AI 가격 알림 자동 등록
            try:
                await asyncio.to_thread(
                    auto_register_ai_alerts,
                    "미국",
                    req.ticker,
                    result.get("name_kr", result.get("name", req.ticker)),
                    result.get("buy_target"),
                    result.get("sell_target"),
                    result.get("stop_loss")
                )
            except Exception:
                pass

            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 국내 종목 AI 분석 리포트 ─────────────────────────────────────────────────

@router.post("/kr-stock-report")
async def kr_stock_report(req: KrStockReportRequest, _credit: dict = Depends(consume_ai_credit)):
    """국내 종목 AI 수급 분석 및 단타 타점 리포트 (SSE). 캐시 12시간 적용."""
    from ai_engine import generate_kr_stock_report
    from db import load_ai_cache, save_ai_cache

    CACHE_KEY = f"sr_kr_v2_{req.code}"   # v2: 근거 팩·변동폭 앵커 도입(v3.138.0)

    async def _gen():
        # 1차 캐시 로드
        cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
        if cached:
            yield _sse({"status": "done", "result": cached, "from_cache": True})
            return

        yield _sse({"status": "running", "message": f"🔍 {req.name}({req.code}) 분석 중..."})
        try:
            result = await asyncio.to_thread(
                generate_kr_stock_report,
                req.code,
                req.name,
                req.price_data,
                req.investor_data,
                req.pattern_context,
            )
            # 2차 캐시 저장 (파싱 실패/분석 오류 결과는 캐시하지 않아 일시적 오류가 12시간 고착되는 것 방지)
            if isinstance(result, dict) and "error" not in result and result.get("rating") != "분석 오류":
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 12)
                
            # AI 가격 알림 자동 등록
            try:
                await asyncio.to_thread(
                    auto_register_ai_alerts,
                    "국내",
                    req.code,
                    req.name,
                    result.get("buy_target"),
                    result.get("sell_target"),
                    result.get("stop_loss")
                )
            except Exception:
                pass

            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 매도 타이밍 분석 ─────────────────────────────────────────────────────────

@router.post("/sell-timing")
async def sell_timing(req: SellTimingRequest, user: dict = Depends(get_current_user),
                      _credit: dict = Depends(consume_ai_credit)):
    """보유 종목 AI 매도 타이밍 분석 (SSE)."""
    from ai_engine import analyze_sell_timing
    owner = user["username"]   # '내 과거 성과 참고'는 본인 거래만

    async def _gen():
        yield _sse({"status": "running", "message": f"📈 {req.name} 매도 타이밍 분석 중..."})
        try:
            result = await asyncio.to_thread(
                analyze_sell_timing,
                req.ticker,
                req.name,
                req.avg_price,
                req.current_price,
                req.market,
                req.buy_reason,
                owner,
            )
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 미국 단타 핫 종목 발굴 ────────────────────────────────────────────────────

@router.post("/hot-stock-us")
async def hot_stock_us(req: HotStockRequest, _credit: dict = Depends(consume_ai_credit)):
    """Google Search 기반 오늘의 미국 단타 유망 종목 발굴 (SSE)."""
    from ai_engine import discover_hot_day_trading_stock

    async def _gen():
        yield _sse({"status": "running", "message": "🚀 오늘의 미국 단타 유망주 발굴 중..."})
        try:
            result = await asyncio.to_thread(
                discover_hot_day_trading_stock, req.context
            )
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 국내 실시간 픽 (거래량+등락률+테마 종합) ─────────────────────────────────

@router.get("/realtime-picks-kr/latest")
async def realtime_picks_kr_latest(_user: dict = Depends(get_current_user)):
    """가장 최근 국내 타점 포착 결과(평일 09:05 자동 또는 버튼) — 과금 없음."""
    from db import load_ai_cache
    import daily_picks as _dp
    return await asyncio.to_thread(load_ai_cache, _dp.CACHE_KEY) or {}


@router.post("/realtime-picks-kr")
async def realtime_picks_kr(req: RealtimePicksRequest, _credit: dict = Depends(consume_ai_credit)):
    """테마·수급·기술 시그널 종합 AI 국내 픽 3종목 (SSE)."""
    from ai_engine import generate_realtime_picks

    async def _gen():
        yield _sse({"status": "running", "message": "🔥 국내 실시간 AI 픽 분석 중..."})
        try:
            mkt_data = req.market_data
            vol_rank = req.volume_rank
            chg_rank = req.change_rank
            hot_secs = req.hot_sectors
            inv_rank = req.investor_rank

            # 클라이언트가 빈 데이터만 보낸 경우 백엔드에서 직접 수집
            if not mkt_data or not vol_rank:
                yield _sse({"status": "running", "message": "📊 실시간 시장 데이터 병렬 수집 중..."})
                try:
                    from data_kr import (
                        get_kr_market_index, get_kr_volume_ranking,
                        get_kr_change_ranking, get_kr_frgn_inst_rank
                    )
                    from ai_engine import analyze_kr_hot_sectors  # 백그라운드 갱신용

                    # 시장 데이터 병렬 수집 (각 태스크에 개별 타임아웃 → KIS API 무응답 시 영구 대기 방지)
                    mkt_task   = asyncio.wait_for(asyncio.to_thread(get_kr_market_index),          timeout=20)
                    vol_task   = asyncio.wait_for(asyncio.to_thread(get_kr_volume_ranking),        timeout=20)
                    chg_j_task = asyncio.wait_for(asyncio.to_thread(get_kr_change_ranking, "J"),   timeout=20)
                    chg_q_task = asyncio.wait_for(asyncio.to_thread(get_kr_change_ranking, "Q"),   timeout=20)
                    mkt_res, vol_res, chg_j, chg_q = await asyncio.gather(
                        mkt_task, vol_task, chg_j_task, chg_q_task,
                        return_exceptions=True
                    )
                    mkt_data = mkt_res if isinstance(mkt_res, dict) else {}
                    vol_rank = vol_res if isinstance(vol_res, list) else []
                    chg_rank = (chg_j if isinstance(chg_j, list) else []) + (chg_q if isinstance(chg_q, list) else [])

                    # 핫 섹터: 캐시 즉시 확인 (블로킹 없음)
                    # 캐시 미스면 AI가 직접 구글 검색으로 핫 섹터를 파악하므로 생략해도 무방
                    from ai_engine import get_hot_sectors_nowait
                    hs_cached = await asyncio.to_thread(get_hot_sectors_nowait)
                    if hs_cached:
                        hot_secs = hs_cached.get("sectors", [])
                        yield _sse({"status": "running", "message": "✅ 핫 섹터 캐시 적중 — 수급 데이터 수집 중..."})
                    else:
                        # 캐시 없음 → 백그라운드에서 갱신 (다음 요청 때 활용)
                        asyncio.create_task(asyncio.to_thread(analyze_kr_hot_sectors))
                        yield _sse({"status": "running", "message": "⚡ 수급 데이터 수집 중 (핫 섹터는 AI가 직접 검색)..."})

                    # 수급 데이터 수집
                    inv_j_task = asyncio.wait_for(asyncio.to_thread(get_kr_frgn_inst_rank, "J", 30), timeout=25)
                    inv_q_task = asyncio.wait_for(asyncio.to_thread(get_kr_frgn_inst_rank, "Q", 30), timeout=25)
                    inv_j, inv_q = await asyncio.gather(inv_j_task, inv_q_task, return_exceptions=True)
                    inv_rank = (inv_j if isinstance(inv_j, list) else []) + (inv_q if isinstance(inv_q, list) else [])
                except Exception as e:
                    yield _sse({"status": "running", "message": f"⚠️ 데이터 수집 지연: {str(e)[:60]}"})

            t0_picks = time.monotonic()
            yield _sse({"status": "running", "message": "🤖 AI 타점 및 매매 전략 생성 중 (최대 3분)..."})
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        generate_realtime_picks,
                        mkt_data,
                        vol_rank,
                        chg_rank,
                        hot_secs or None,
                        inv_rank or None,
                    ),
                    timeout=240,
                )
            except asyncio.TimeoutError:
                yield _sse({"status": "error", "message": "AI 분석 시간이 초과됐습니다 (3분). 잠시 후 다시 시도해주세요."})
                return
            elapsed = time.monotonic() - t0_picks
            print(f"[KR-picks] generate_realtime_picks: {elapsed:.1f}s")
            # [v3.174.0] 픽을 남긴다 — 예전에는 화면으로 흘려보내기만 해서 새로고침 한 번에
            # 사라졌고 교차검증 엔진으로도 못 썼다. 적재 실패가 응답을 막지는 않게 감싼다.
            try:
                from db import save_realtime_picks
                _n = await asyncio.to_thread(save_realtime_picks, result.get("picks") or [], "KR")
                print(f"[KR-picks] 적재 {_n}건")
                import daily_picks as _dp   # 최신 결과 캐시 — 다른 기기·새로고침에서도 보이게 [v3.235.0]
                await asyncio.to_thread(_dp.save_latest, result, "manual")
            except Exception as _e:
                print(f"[KR-picks] 적재 실패: {_e}")
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 미국 실시간 픽 (거래량+등락률 종합) ──────────────────────────────────────

@router.post("/realtime-picks-us")
async def realtime_picks_us(req: RealtimePicksRequest, _credit: dict = Depends(consume_ai_credit)):
    """테마·수급 기반 미국 실시간 픽 3종목 (SSE)."""
    from ai_engine import generate_us_realtime_picks

    async def _gen():
        yield _sse({"status": "running", "message": "🇺🇸 US 실시간 시장 데이터 수집 중..."})
        try:
            mkt_data = req.market_data
            vol_rank = req.volume_rank
            chg_rank = req.change_rank

            if not mkt_data or not vol_rank:
                yield _sse({"status": "running", "message": "📊 미국 지수 데이터 수집 중..."})
                try:
                    from data import get_us_market_indices
                    indices = await asyncio.to_thread(get_us_market_indices)
                    mkt_data = {
                        "S&P500": indices.get("S&P 500", {}),
                        "NASDAQ": indices.get("NASDAQ",  {}),
                        "DOW":    indices.get("DOW",     {}),
                    }
                except Exception:
                    mkt_data = {}

                yield _sse({"status": "running", "message": "📈 US 종목 실시간 데이터 수집 중 (약 20초)..."})
                try:
                    import yfinance as yf
                    from sectors_us import US_SECTOR_MAP

                    # 섹터당 상위 2종목씩 수집 (~50개)
                    tickers: list[str] = []
                    for sector_stocks in US_SECTOR_MAP.values():
                        for sub_stocks in sector_stocks.values():
                            for s in sub_stocks[:2]:
                                if s["ticker"] not in tickers:
                                    tickers.append(s["ticker"])
                    tickers = tickers[:50]

                    # yfinance 배치 다운로드 (2일치로 등락률 계산)
                    def _batch_fetch():
                        return yf.download(
                            tickers, period="2d", interval="1d",
                            progress=False, auto_adjust=True
                        )

                    raw = await asyncio.to_thread(_batch_fetch)
                    stock_list: list[dict] = []

                    if not raw.empty:
                        close_df  = raw["Close"]
                        volume_df = raw["Volume"]
                        # 단일 티커면 Series → DataFrame 변환
                        if hasattr(close_df, "values") and close_df.ndim == 1:
                            close_df  = close_df.to_frame(name=tickers[0])
                            volume_df = volume_df.to_frame(name=tickers[0])

                        for t in tickers:
                            try:
                                closes = close_df[t].dropna()
                                vols   = volume_df[t].dropna()
                                if len(closes) < 2:
                                    continue
                                curr = float(closes.iloc[-1])
                                prev = float(closes.iloc[-2])
                                vol  = int(vols.iloc[-1]) if not vols.empty else 0
                                chg  = round((curr - prev) / prev * 100, 2) if prev > 0 else 0
                                stock_list.append({
                                    "티커":      t,
                                    "현재가($)": round(curr, 2),
                                    "등락률(%)": chg,
                                    "거래량":    vol,
                                })
                            except Exception:
                                continue

                    chg_rank = sorted(stock_list, key=lambda x: x["등락률(%)"], reverse=True)
                    vol_rank = sorted(stock_list, key=lambda x: x["거래량"],    reverse=True)
                except Exception as e:
                    yield _sse({"status": "running", "message": f"⚠️ 종목 데이터 수집 지연: {e}"})
                    vol_rank, chg_rank = [], []

            yield _sse({"status": "running", "message": "🤖 AI 미국 타점 분석 중 (약 30~50초)..."})
            result = await asyncio.to_thread(
                generate_us_realtime_picks,
                mkt_data,
                vol_rank,
                chg_rank,
            )
            try:
                from db import save_realtime_picks
                _n = await asyncio.to_thread(save_realtime_picks, result.get("picks") or [], "US")
                print(f"[US-picks] 적재 {_n}건")
            except Exception as _e:
                print(f"[US-picks] 적재 실패: {_e}")
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 섹터 로테이션 분석 ────────────────────────────────────────────────────────

@router.get("/sector-rotation")
async def sector_rotation(_credit: dict = Depends(consume_ai_credit)):
    """국내 핫 섹터 탐지 및 대장주 분석 (SSE). 일반 유저는 크레딧 1 차감."""
    from ai_engine import analyze_sector_rotation

    async def _gen():
        yield _sse({"status": "running", "message": "📊 시장 데이터 수집 중..."})
        try:
            try:
                from data_kr import (
                    get_kr_market_index, get_kr_volume_ranking,
                    get_kr_change_ranking, get_kr_frgn_inst_rank,
                )
                indices = await asyncio.to_thread(get_kr_market_index)
                kospi  = indices.get("KOSPI", {})
                kosdaq = indices.get("KOSDAQ", {})
                vol_r  = await asyncio.to_thread(get_kr_volume_ranking)          # 인자 없음
                chg_r  = await asyncio.to_thread(get_kr_change_ranking, "J")     # J=KOSPI
                inv_r  = await asyncio.to_thread(get_kr_frgn_inst_rank, "J")
                raw = (
                    f"KOSPI: {kospi}\nKOSDAQ: {kosdaq}\n"
                    f"거래량 상위: {(vol_r or [])[:10]}\n"
                    f"등락률 상위: {(chg_r or [])[:10]}\n"
                    f"외국인·기관 수급: {(inv_r or [])[:10]}"
                )
            except Exception:
                raw = "실시간 데이터 조회 실패 — 구글 검색으로 보완하여 분석"
            yield _sse({"status": "running", "message": "📊 섹터 로테이션 분석 중... (1~2분 소요)"})
            result = await asyncio.to_thread(analyze_sector_rotation, "국내 주식", raw)
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── 종목 분석 이력 저장 ───────────────────────────────────────────────────────

class AnalysisHistoryRequest(BaseModel):
    market:        str
    ticker:        str
    name:          str
    current_price: Any = None
    analysis:      dict


@router.post("/analysis-history")
async def save_analysis_history(req: AnalysisHistoryRequest, _user: dict = Depends(get_current_user)):
    """종목 AI 분석 결과를 이력(analysis_history)에 저장 — 사후 적중률 검증용.

    [v3.137.0] 인증 추가. 지금까지 호출부가 없어 드러나지 않았지만, 공개 도메인에 열린
    무인증 DB 쓰기 경로였다. 프론트를 연결하면서 로그인 사용자로 제한한다."""
    from db import save_stock_analysis_history
    ok = await asyncio.to_thread(
        save_stock_analysis_history,
        req.market, req.ticker, req.name, req.current_price, req.analysis,
    )
    return {"success": ok}


@router.get("/analysis-history")
async def list_analysis_history(days: int = 120, limit: int = 300):
    """내가 분석했던 종목 목록 (최신순). 종목별 조회와 달리 전체를 훑는다.

    ⚠️ 경로 순서 주의 — 이 라우트가 /analysis-history/{ticker}보다 **위에** 있어야 한다.
       아래에 두면 FastAPI가 빈 경로를 ticker로 잡지 않아 404가 난다.
    """
    from db import load_recent_analyses, count_analyses
    days = max(1, min(int(days), 36500))          # '전체'는 100년으로 들어온다
    limit = max(1, min(int(limit), 1000))
    items = await asyncio.to_thread(load_recent_analyses, days, limit)
    total = await asyncio.to_thread(count_analyses, days)
    # total > len(items)면 목록이 limit에 잘린 것 — 화면이 그 사실을 알려야 한다.
    return {"items": items, "days": days, "limit": limit, "total": total}


@router.get("/analysis-history/{ticker}")
async def load_analysis_history(ticker: str, limit: int = Query(10)):
    """종목 분석 이력 조회."""
    from db import load_stock_analysis_history
    records = await asyncio.to_thread(load_stock_analysis_history, ticker, limit)
    return records or []


# ── AI 매수가 추천 ─────────────────────────────────────────────────────────────

class RecommendEntryRequest(BaseModel):
    ticker: str
    name: str
    market: str
    current_price: float
    w52_high: float = None
    w52_low: float = None

@router.post("/recommend-entry")
async def recommend_entry(req: RecommendEntryRequest, _credit: dict = Depends(consume_ai_credit)):
    """미매수 관심종목 매수가 추천 (SSE)"""
    from ai_engine import recommend_entry_price

    async def _gen():
        yield _sse({"status": "running", "message": f"🤖 {req.name} 최적 매수 타점 분석 중..."})
        try:
            result = await asyncio.to_thread(
                recommend_entry_price,
                req.ticker,
                req.name,
                req.market,
                req.current_price,
                req.w52_high,
                req.w52_low
            )
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


# ── AI 거래 사후 분석 (Postmortem) ──────────────────────────────────────────────

class PostmortemRequest(BaseModel):
    ticker: str
    name: str
    market: str
    buy_price: float
    sell_price: float
    buy_date: str
    sell_date: str
    profit_pct: float
    owner: str = "USER"
    buy_reason: str = ""   # 최초 매수 선정이유 (있으면 복기 AI가 사유 적중 여부 평가)

@router.post("/postmortem")
async def postmortem_analysis(req: PostmortemRequest, user: dict = Depends(consume_ai_credit)):
    """특정 거래에 대한 AI 사후 분석 (SSE). owner 는 세션에서 강제."""
    from ai_engine import analyze_trade_postmortem
    owner = user["username"]

    async def _gen():
        yield _sse({"status": "running", "message": f"🤖 {req.name} 거래 복기(Postmortem) 분석 중..."})
        try:
            result = await asyncio.to_thread(
                analyze_trade_postmortem,
                req.ticker,
                req.name,
                req.market,
                req.buy_price,
                req.sell_price,
                req.buy_date,
                req.sell_date,
                req.profit_pct,
                owner,
                req.buy_reason,
            )
            # 성공적으로 분석이 완료되면 DB의 학습포인트도 업데이트 (본인 거래만)
            if result and result.get("learning_point") and result.get("learning_point") != "-":
                from db import update_trade_learning_point
                # 백그라운드 스레드에서 DB 업데이트
                await asyncio.to_thread(
                    update_trade_learning_point,
                    req.ticker,
                    req.sell_date,
                    result["learning_point"],
                    owner
                )

            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


import re

def parse_price_value(text: str) -> float | None:
    """텍스트 형태의 AI 추천 타점 정보에서 실수를 안전하게 추출하는 정교한 파서."""
    if not text or text == "-" or "실패" in text or "불가" in text or "관망" in text:
        return None
    # 숫자 패턴 추출 (쉼표 제거 후 점이 있는 소수도 처리)
    matches = re.findall(r'[0-9]+(?:,[0-9]+)*(?:\.[0-9]+)?', text)
    if not matches:
        return None
    
    raw_num = matches[0].replace(",", "")
    try:
        return float(raw_num)
    except ValueError:
        return None


def auto_register_ai_alerts(market: str, ticker: str, name: str, buy_target: str, sell_target: str, stop_loss: str):
    """AI가 도출한 매수/목표/손절 가격 타점을 '알림설정' 탭에 자동으로 영속 등록합니다."""
    from db import save_price_alert
    
    buy_p = parse_price_value(buy_target)
    sell_p = parse_price_value(sell_target)
    stop_p = parse_price_value(stop_loss)
    
    # 각 유효 타점별 가격 저장
    if buy_p:
        save_price_alert(market, ticker, name, "AI매수가 도달", buy_p)
    if sell_p:
        save_price_alert(market, ticker, name, "AI목표가 도달", sell_p)
    if stop_p:
        save_price_alert(market, ticker, name, "AI손절가 도달", stop_p)


@router.post("/box-pattern")
async def box_pattern_analysis(req: BoxPatternRequest, _credit: dict = Depends(consume_ai_credit)):
    """지지선/저항선 및 AI 박스권·수급 심층 분석 (SSE). 캐시 12시간 적용."""
    from ai_engine import analyze_box_pattern
    from db import load_ai_cache, save_ai_cache

    CACHE_KEY = f"box_{req.ticker.upper()}"

    async def _gen():
        # 1차 캐시 로드
        cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
        if cached:
            yield _sse({"status": "done", "result": cached, "from_cache": True})
            return

        yield _sse({"status": "running", "message": "📦 차트 데이터 분석 및 세력 수급 추적 중..."})
        try:
            result = await asyncio.to_thread(
                analyze_box_pattern,
                req.ticker,
                req.name,
                req.price_data,
                req.market
            )
            # 2차 캐시 저장 (파싱 실패/분석 오류 결과는 캐시하지 않아 일시적 오류가 12시간 고착되는 것 방지)
            if isinstance(result, dict) and "error" not in result and result.get("rating") != "분석 오류":
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 12)
                
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


class ShadowSectorRequest(BaseModel):
    ticker: str
    name: str
    market: str = "KR"
    force_update: bool = False


@router.post("/shadow-sector")
async def shadow_sector_analysis(req: ShadowSectorRequest, _credit: dict = Depends(consume_ai_credit)):
    """실시간 AI 쉐도우 섹터 & 찌라시 팩트 체커 분석 (SSE). 캐시 12시간 적용."""
    from ai_engine import analyze_shadow_sector_catalyst
    from db import load_ai_cache, save_ai_cache

    CACHE_KEY = f"ss_{req.ticker.upper()}"

    async def _gen():
        # 1차: 캐시 로드 (force_update가 아닐 때만 적용)
        if not req.force_update:
            cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
            if cached:
                yield _sse({"status": "done", "result": cached, "from_cache": True})
                return

        yield _sse({"status": "running", "message": "🔍 실시간 공시 및 밸류체인 추적 중..."})
        await asyncio.sleep(0.5)
        yield _sse({"status": "running", "message": "🤖 AI 팩트 교차 검증 및 신뢰 등급 분석 중..."})
        
        try:
            result = await asyncio.to_thread(
                analyze_shadow_sector_catalyst,
                req.ticker,
                req.name,
                req.market
            )
            # 2차: 캐시 저장
            if result and "error" not in result and result.get("shadow_sector") != "데이터 로드 실패":
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 12)
                
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


class ShadowDiscoverRequest(BaseModel):
    keyword: str


@router.post("/shadow-discover")
async def shadow_discover_analysis(req: ShadowDiscoverRequest, _credit: dict = Depends(consume_ai_credit)):
    """실시간 AI 쉐도우 종목 발굴 즉석 탐색기 (SSE). 캐시 12시간 적용."""
    from ai_engine import discover_shadow_stocks
    from db import load_ai_cache, save_ai_cache
    import hashlib

    # 검색 키워드 해시 처리하여 캐시 키 생성
    keyword_hash = hashlib.md5(req.keyword.strip().lower().encode("utf-8")).hexdigest()
    CACHE_KEY = f"sd_{keyword_hash}"

    async def _gen():
        # 1차: 캐시 로드
        cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
        if cached:
            yield _sse({"status": "done", "result": cached, "from_cache": True})
            return

        yield _sse({"status": "running", "message": "📡 실시간 구글 RAG 정보망 수집 중..."})
        await asyncio.sleep(0.5)
        yield _sse({"status": "running", "message": "🔍 숨겨진 지분 관계 및 자회사 얽힘 판독 중..."})
        await asyncio.sleep(0.5)
        yield _sse({"status": "running", "message": "🤖 AI 교차 검증 및 지분 족보 조립 중..."})

        try:
            result = await asyncio.to_thread(
                discover_shadow_stocks,
                req.keyword
            )
            # 2차: 캐시 저장
            if result and "error" not in result and len(result.get("stocks", [])) > 0:
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 12)

            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


class OvernightGapRequest(BaseModel):
    ticker: str
    name: str
    market: str = "KR"
    force_update: bool = False


@router.post("/overnight-gap")
async def overnight_gap_analysis(req: OvernightGapRequest, _credit: dict = Depends(consume_ai_credit)):
    """실시간 AI 시간외 긴급 진단 & 익일 갭 예측 (SSE). 캐시 2시간 적용."""
    from ai_engine import analyze_overnight_gap_risk
    from db import load_ai_cache, save_ai_cache

    CACHE_KEY = f"gap_{req.ticker.upper()}"

    async def _gen():
        # 1차: 캐시 로드 (force_update가 아닐 때만 적용)
        if not req.force_update:
            cached = await asyncio.to_thread(load_ai_cache, CACHE_KEY)
            if cached:
                yield _sse({"status": "done", "result": cached, "from_cache": True})
                return

        yield _sse({"status": "running", "message": "🌙 시간외 돌발 공시 및 최신 뉴스망 탐색 중..."})
        await asyncio.sleep(0.5)
        yield _sse({"status": "running", "message": "📊 익일 시초가 갭상/갭하 영향력 연산 중..."})
        await asyncio.sleep(0.5)
        yield _sse({"status": "running", "message": "🤖 시간외 단일가 대응 행동 지침 수립 중..."})

        try:
            result = await asyncio.to_thread(
                analyze_overnight_gap_risk,
                req.ticker,
                req.name,
                req.market
            )
            # 2차: 캐시 저장
            if result and "error" not in result:
                await asyncio.to_thread(save_ai_cache, CACHE_KEY, result, 2) # 2시간 신선 캐시

            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


class OvernightGapBulkRequest(BaseModel):
    tickers: list[str]


@router.post("/overnight-gap-bulk")
async def overnight_gap_bulk_analysis(req: OvernightGapBulkRequest, _credit: dict = Depends(consume_ai_credit)):
    """관심/보유 종목 일괄 갭 분석용 API. 캐시된 갭 정보가 있는 것들만 고속 반환합니다.
    사용자의 수동 '일괄 분석기 작동' 트리거 발생 시 캐시되지 않은 항목들도 큐에 태울 수 있습니다.
    """
    from db import load_ai_cache
    results = {}

    # 1. 캐시된 갭 정보 일괄 로드
    for t in req.tickers:
        t_upper = str(t).upper().strip()
        if not t_upper:
            continue
        cached = load_ai_cache(f"gap_{t_upper}")
        if cached:
            results[t_upper] = cached

    return {"status": "success", "results": results}


# ── 일괄 갭 분석 서버 백그라운드 작업 (화면을 나가도 계속 진행) ─────────────────
import threading as _threading_gap
from datetime import datetime as _dt_gap

_GAP_BULK_JOB = {"running": False, "total": 0, "done": 0, "current": "", "errors": 0, "started_at": None}
_GAP_BULK_JOB_LOCK = _threading_gap.Lock()
_GAP_JOB_DB_KEY = "gap_bulk_job"   # 서버 재시작 후 이어하기용 영속 작업 명세 (ai_cache 저장)


class GapBulkStartRequest(BaseModel):
    tickers: list[str]
    names: dict[str, str] | None = None


def _run_gap_bulk_job(tickers: list, names: dict):
    """티커들을 순차로 갭 분석해 캐시에 저장하는 백그라운드 작업.
    블로킹(종목당 ~60초)이라 데몬 스레드에서 실행 — 프론트가 떠나도 계속 진행된다."""
    from ai_engine import analyze_overnight_gap_risk
    from db import load_ai_cache, save_ai_cache
    global _GAP_BULK_JOB
    try:
        for t in tickers:
            tu = str(t).upper().strip()
            if not tu:
                continue
            _GAP_BULK_JOB["current"] = tu
            try:
                if not load_ai_cache(f"gap_{tu}"):  # 이미 분석된 건 스킵
                    market = "국내" if tu.isdigit() else "미국"
                    nm = (names or {}).get(tu) or (names or {}).get(t) or tu
                    res = analyze_overnight_gap_risk(tu, nm, market)
                    if res and "error" not in res:
                        save_ai_cache(f"gap_{tu}", res, 2)
            except Exception:
                _GAP_BULK_JOB["errors"] += 1
            _GAP_BULK_JOB["done"] += 1
    finally:
        _GAP_BULK_JOB["running"] = False
        _GAP_BULK_JOB["current"] = ""
        # 작업 완료 → 재시작 이어하기용 영속 명세 정리
        try:
            from db import delete_ai_cache
            delete_ai_cache(_GAP_JOB_DB_KEY)
        except Exception:
            pass


@router.post("/overnight-gap-bulk/start")
async def start_gap_bulk(req: GapBulkStartRequest, _credit: dict = Depends(consume_ai_credit)):
    """일괄 갭 분석을 서버 백그라운드에서 시작 (즉시 반환, 화면 이탈해도 계속 진행).
    진행 상황은 GET /overnight-gap-bulk/status, 결과는 POST /overnight-gap-bulk(캐시)로 확인."""
    global _GAP_BULK_JOB
    tickers = [str(t).upper().strip() for t in (req.tickers or []) if str(t).strip()]
    with _GAP_BULK_JOB_LOCK:
        if _GAP_BULK_JOB["running"]:
            return {"status": "already_running", "job": dict(_GAP_BULK_JOB)}
        if not tickers:
            return {"status": "empty", "job": dict(_GAP_BULK_JOB)}
        started_at = _dt_gap.now().strftime("%Y-%m-%d %H:%M:%S")
        _GAP_BULK_JOB.update({
            "running": True, "total": len(tickers), "done": 0,
            "current": "", "errors": 0, "started_at": started_at,
        })
        # 서버 재시작 후 이어하기용 작업 명세 영속화 (6시간 보존)
        try:
            from db import save_ai_cache
            save_ai_cache(_GAP_JOB_DB_KEY,
                          {"tickers": tickers, "names": req.names or {}, "started_at": started_at}, 6)
        except Exception:
            pass
        _threading_gap.Thread(
            target=_run_gap_bulk_job, args=(tickers, req.names or {}), daemon=True
        ).start()
    return {"status": "started", "job": dict(_GAP_BULK_JOB)}


@router.get("/overnight-gap-bulk/status")
async def gap_bulk_status():
    """일괄 갭 분석 백그라운드 작업 진행 상황."""
    return dict(_GAP_BULK_JOB)


def resume_gap_bulk_job_if_any():
    """서버 시작 시 호출 — 재시작으로 중단된 일괄 갭 작업이 있으면(미캐시 종목 잔존) 재개한다.
    완료된 종목은 캐시에 남아있으므로 작업 루프가 자동으로 스킵한다."""
    global _GAP_BULK_JOB
    try:
        from db import load_ai_cache, delete_ai_cache
        rec = load_ai_cache(_GAP_JOB_DB_KEY)
    except Exception:
        return
    if not rec:
        return
    tickers = [str(t).upper().strip() for t in (rec.get("tickers") or []) if str(t).strip()]
    names = rec.get("names") or {}
    if not tickers:
        try:
            delete_ai_cache(_GAP_JOB_DB_KEY)
        except Exception:
            pass
        return
    # 미캐시(미완료) 종목이 없으면 재개 불필요 → 기록 정리
    try:
        remaining = [t for t in tickers if not load_ai_cache(f"gap_{t}")]
    except Exception:
        remaining = tickers
    if not remaining:
        try:
            delete_ai_cache(_GAP_JOB_DB_KEY)
        except Exception:
            pass
        return
    with _GAP_BULK_JOB_LOCK:
        if _GAP_BULK_JOB["running"]:
            return
        _GAP_BULK_JOB.update({
            "running": True, "total": len(tickers), "done": 0,
            "current": "", "errors": 0,
            "started_at": rec.get("started_at"),
        })
        _threading_gap.Thread(
            target=_run_gap_bulk_job, args=(tickers, names), daemon=True
        ).start()
    print(f"[gap bulk] 서버 재시작 후 일괄 갭 작업 재개: 총 {len(tickers)}종목 중 {len(remaining)}종목 남음")


# ── 리딩방 패턴 AI 분석 ────────────────────────────────────────────────────────

@router.get("/winner-patterns")
async def winner_patterns(rebuild: bool = False, _user: dict = Depends(get_current_user)):
    """이긴 쪽 공통점 주간 리포트(V35) — 저장본, rebuild=true면 다시 계산(과금 0)."""
    import winner_patterns as _wp
    if rebuild:
        return await asyncio.to_thread(_wp.build)
    return _wp.load()


@router.get("/actor-chains")
async def actor_chains_list(limit: int = 60, _user: dict = Depends(get_current_user)):
    """행위자 연쇄 예측(V36) — 시나리오가 쓴 '누가 묶여서 누가 움직인다' 예측과 수급 채점 결과."""
    import actor_chains as _ac
    return await asyncio.to_thread(_ac.load, max(1, min(limit, 300)))


@router.get("/shadow-pattern-stats")
async def shadow_pattern_stats(_user: dict = Depends(get_current_user)):
    """[v3.225.0] 섀도우 실측 패턴표(매주 토 재계산) — 매수 순간 차트 상태별 시장 대비 승률. DB 조회 0·과금 0."""
    import shadow_pattern_stats as _sps
    return _sps.load()


@router.get("/pattern-screener/latest")
async def pattern_screener_latest(days: int = 7, market: str = "kr", _user: dict = Depends(get_current_user)):
    """[v3.136.2] 스케줄러가 매일 저장해둔 패턴 스크리너 픽 조회 (AI 호출 없음, 무과금).

    POST /pattern-screener는 그 자리에서 새로 돌리는 경로(1~2분·과금)라, 매일 자동 저장된
    픽을 볼 수단이 없었다. 화면 진입 시 이 엔드포인트로 저장분을 즉시 띄우고, 새로 돌리고
    싶을 때만 기존 POST를 쓰면 된다. 실측 성적(track_record)도 함께 반환한다."""
    from db import load_latest_screener_picks
    return await asyncio.to_thread(load_latest_screener_picks, days, market)


@router.post("/pattern-screener")
async def pattern_screener(market: str = "kr", _credit: dict = Depends(consume_ai_credit)):
    """내 거래 패턴 기반 오늘의 단기 추천 종목 (SSE). market=us면 S&P500 눌림목(v3.220.0)."""
    from ai_engine import screen_by_my_pattern

    async def _gen():
        yield _sse({"status": "running", "message": "📊 패턴 프로파일 로드 중..."})
        try:
            result = await asyncio.to_thread(screen_by_my_pattern, market)
            if "error" in result:
                yield _sse({"status": "error", "message": result["error"]})
            else:
                # 추천 결과 DB 저장 (피드백 루프용)
                if result.get("top_picks"):
                    from db import save_screener_picks
                    await asyncio.to_thread(save_screener_picks, result["top_picks"], market)
                yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


@router.get("/screener-feedback-stats")
async def get_screener_feedback_stats(_admin: dict = Depends(require_admin)):
    """[관리자] 스크리너 피드백 통계 조회 — 추천 이력 + 리딩방 매칭/비매칭 성과."""
    from db import load_screener_feedback_stats
    stats = await asyncio.to_thread(load_screener_feedback_stats)
    return {"stats": stats}


@router.post("/screener-backtest/run")
async def run_screener_backtest(_user: dict = Depends(get_current_user)):
    """패턴 스크리너 추천 종목의 +1/+3/+7일 사후 성과 백테스트 실행."""
    from ai_engine import backtest_screener_picks
    result = await asyncio.to_thread(backtest_screener_picks)
    return result


@router.get("/screener-backtest/stats")
async def get_screener_backtest_stats():
    """저장된 백테스트 통계 조회."""
    from db import load_backtest_stats
    stats = await asyncio.to_thread(load_backtest_stats)
    return stats


class StockIssuesReq(BaseModel):
    tickers: list = []


@router.post("/stock-issues")
async def stock_issues(req: StockIssuesReq, _user: dict = Depends(get_current_user)):
    """종목 → 최근(21일) 등장 이슈(시나리오) 맵. 즐겨찾기 '왜 오르는지' 배지용."""
    from db import get_stock_issues
    return await asyncio.to_thread(get_stock_issues, req.tickers, 21)


@router.get("/issue-stocks")
async def issue_stocks(keyword: str = Query(...), exclude: str = Query(None)):
    """같은 이슈(시나리오 키워드)에 등장한 다른 종목들 — 무료·즉시(과금 없음)."""
    from db import get_issue_stocks
    rows = await asyncio.to_thread(get_issue_stocks, keyword, exclude, 12, 21)
    return {"keyword": keyword, "stocks": rows}


@router.get("/valuation-score")
async def get_valuation_score(ticker: str = Query(...), market: str = Query(None)):
    """[결정론·비AI] 월街 밸류에이션 점수(30점) — 실데이터로만 산출, 추정 없음.
    PEG·FCF Yield·EV/EBITDA 원시값 + 서브점수 + 신뢰도(coverage)를 그대로 반환."""
    from valuation_score import compute_valuation_score
    return await asyncio.to_thread(compute_valuation_score, ticker, market)


@router.get("/recommendation-stats")
async def get_recommendation_stats(user: dict = Depends(get_current_user)):
    """AI추천(ai_recommendations) 사후 적중률·평균수익률(d1/d3/d7) 조회."""
    from db import load_ai_recommendation_stats
    return await asyncio.to_thread(load_ai_recommendation_stats)


@router.get("/buy-reason-stats")
async def get_buy_reason_stats(user: dict = Depends(get_current_user)):
    """매수 선정이유별 거래 성과 — 본인 거래만(개인 성과). 사유 유무·키워드·출처별 승률/평균수익률."""
    from db import load_buy_reason_performance
    return await asyncio.to_thread(load_buy_reason_performance, user["username"])


def _agent_performance() -> dict:
    """AI 에이전트의 '확정 거래'(trade_history, owner=AI_AGENT) 실현 성과 — 시장 대비·비용 차감 (v3.214.0)."""
    from db import load_agent_trade_performance
    return load_agent_trade_performance()


@router.get("/agent-performance")
async def get_agent_performance(user: dict = Depends(get_current_user)):
    """AI 에이전트 실현 매매 성과(스코어보드용)."""
    return await asyncio.to_thread(_agent_performance)


@router.get("/benchmark-returns")
async def get_benchmark_returns(days: str = "7,30,90"):
    """벤치마크(KOSPI·S&P500) 추세 수익률 — 엔진 성과를 '시장 대비'로 가늠하는 기준선."""
    windows = sorted({int(d) for d in days.split(",") if d.strip().isdigit()}) or [7, 30, 90]

    def _trailing(series, win: int):
        # series: list[(date, close)] 오름차순. win일 전 대비 최신 종가 수익률(%).
        if not series or len(series) < 2:
            return None
        import datetime as _dt
        last_d, last_c = series[-1]
        target = last_d - _dt.timedelta(days=win)
        base = None
        for d, c in series:               # target 이하 중 가장 가까운(가장 큰) 날짜
            if d <= target:
                base = c
        if base is None:
            base = series[0][1]
        return round((last_c - base) / base * 100, 2) if base else None

    def _kospi():
        try:
            import FinanceDataReader as fdr
            import datetime as _dt
            df = fdr.DataReader("KS11", (_dt.date.today() - _dt.timedelta(days=140)).strftime("%Y-%m-%d"))
            return [(d.date() if hasattr(d, "date") else d, float(c)) for d, c in df["Close"].dropna().items()]
        except Exception:
            return []

    def _spx():
        try:
            import yfinance as yf
            import datetime as _dt
            df = yf.download("^GSPC", period="6mo", progress=False, timeout=10)
            if df is None or df.empty:
                return []
            close = df["Close"]
            import pandas as pd
            if isinstance(close, pd.DataFrame):
                close = close.iloc[:, 0]
            return [(idx.date() if hasattr(idx, "date") else idx, float(v)) for idx, v in close.dropna().items()]
        except Exception:
            return []

    kospi = await asyncio.to_thread(_kospi)
    spx = await asyncio.to_thread(_spx)
    return {
        "windows": windows,
        "KOSPI": {str(w): _trailing(kospi, w) for w in windows},
        "S&P500": {str(w): _trailing(spx, w) for w in windows},
    }


@router.get("/holdings-risk")
async def get_holdings_risk(user: dict = Depends(get_current_user)):
    """보유 종목 자동 위험 점검(결정론, AI 없음) — 손절 근접·추세 약화·과열 감지."""
    from ai_engine import scan_holdings_risk
    return await asyncio.to_thread(scan_holdings_risk, user["username"])


@router.get("/ml-status")
async def get_ml_status(user: dict = Depends(get_current_user)):
    """자체 ML 모델 현황 — 기간별(단타 d3·스윙 d7·중장기 d20) 학습 표본 수·준비 여부.
    + 예측 사후검증(추천 시점 예측확률 vs 실제 결과 — 라이브 성적표)."""
    try:
        from ml_model import ml_status
        res = await asyncio.to_thread(ml_status)
        try:
            from db import load_ml_prediction_verification
            res["verification"] = await asyncio.to_thread(load_ml_prediction_verification)
        except Exception as _ve:
            res["verification"] = {"available": False, "error": str(_ve)}
        return res
    except Exception as e:
        return {"error": str(e), "horizons": {}}


@router.get("/shadow-league")
async def get_shadow_league(_admin: dict = Depends(require_admin)):
    """섀도우 리그 성적표(관리자 전용) — 메인 에이전트 vs 대조군 전략(순수 눌림목·ML 순종)
    실현 성적 비교. 어떤 매매 형태의 승률이 높은지 실측하는 A/B 리그."""
    try:
        from shadow_league import shadow_league_status
        return await asyncio.to_thread(shadow_league_status)
    except Exception as e:
        return {"error": str(e), "players": []}


@router.get("/shadow-league/detail")
async def get_shadow_detail(owner: str, _admin: dict = Depends(require_admin)):
    """섀도우 개별 상세(보유+최근 거래) — 리그 성적표 우측 패널용."""
    try:
        from shadow_league import shadow_detail
        return await asyncio.to_thread(shadow_detail, owner)
    except Exception as e:
        return {"error": str(e), "holdings": [], "trades": []}


@router.post("/ml-train")
async def post_ml_train(_admin: dict = Depends(require_admin)):
    """자체 ML 모델 즉시 학습(관리자 전용, scikit-learn 로컬·무과금).
    horizon별 표본이 MIN_SAMPLES 미만이면 자동 보류된다."""
    try:
        from ml_model import train_all
        return {"success": True, "result": await asyncio.to_thread(train_all)}
    except Exception as e:
        return {"success": False, "message": str(e)}


@router.get("/market-log/dates")
async def get_market_log_dates(kind: str = "", limit: int = 90, user: dict = Depends(get_current_user)):
    """보관된 시장 인사이트/시나리오 로그 날짜 목록(최신순)."""
    from db import list_daily_market_log_dates
    return {"items": await asyncio.to_thread(list_daily_market_log_dates, kind or None, limit)}


@router.get("/market-log")
async def get_market_log(date: str, kind: str, user: dict = Depends(get_current_user)):
    """특정 날짜·종류('commentary'|'scenarios')의 시장 로그 1건 조회."""
    from db import load_daily_market_log
    data = await asyncio.to_thread(load_daily_market_log, date, kind)
    return {"date": date, "kind": kind, "data": data}


@router.get("/portfolio-snapshot")
async def get_portfolio_snapshot(date: str, user: dict = Depends(get_current_user)):
    """특정일 내 보유 종목 스냅샷 조회 (owner=로그인 세션)."""
    from db import load_portfolio_snapshot
    rows = await asyncio.to_thread(load_portfolio_snapshot, date, user["username"])
    return {"date": date, "owner": user["username"], "holdings": rows}


@router.get("/portfolio-series")
async def get_portfolio_series(days: int = 90, user: dict = Depends(get_current_user)):
    """일별 보유 평가액·평가손익률 추이 (에쿼티 커브)."""
    from db import load_portfolio_snapshot_series
    return {"series": await asyncio.to_thread(load_portfolio_snapshot_series, user["username"], days)}


@router.get("/performance-summary")
async def get_ai_performance_summary():
    """AI 기능별(시나리오/패턴스크리너/에이전트) 사후 실적 통합 리포트."""
    from db import load_ai_performance_summary
    return await asyncio.to_thread(load_ai_performance_summary)


@router.post("/catalyst-scan/run")
async def run_catalyst_scan_ep(_admin: dict = Depends(require_admin)):
    """[관리자] 관심종목 급변동(촉매) 스캔 → 텔레그램 알림 (수동 실행)."""
    from watchlist_alerts import run_catalyst_scan
    return await asyncio.to_thread(run_catalyst_scan, True)


@router.get("/earnings-calendar")
async def get_earnings_calendar_ep(days: int = 10):
    """US 관심종목 다가오는 실적일."""
    from watchlist_alerts import load_earnings_calendar
    return await asyncio.to_thread(load_earnings_calendar, days)


@router.post("/research-watch/run")
async def run_research_watch_ep(_admin: dict = Depends(require_admin)):
    """[관리자] 리서치 텔레그램 채널 수집 → AI 요약 → 텔레그램 브리핑 푸시 (수동 실행)."""
    from research_watcher import run_research_watch
    return await asyncio.to_thread(run_research_watch, True)


@router.get("/research-watch/preview")
async def preview_research_watch_ep():
    """리서치 채널에서 수집되는 원문 미리보기(요약·푸시 없음)."""
    from research_watcher import fetch_research_posts, _channels
    posts = await asyncio.to_thread(fetch_research_posts)
    return {"channels": _channels(), "posts": posts}


@router.get("/exit-guidance")
async def get_exit_guidance_ep():
    """청산 가이드 — 백테스트 분포 기반 최적 보유기간·목표가·손절."""
    from db import load_exit_guidance
    return await asyncio.to_thread(load_exit_guidance)


@router.get("/market-regime")
async def get_market_regime_ep():
    """현재 시장 레짐(추세/변동성/리스크 자세) — KOSPI·S&P500 기반."""
    from db import get_market_regime
    return await asyncio.to_thread(get_market_regime)


@router.get("/confluence")
async def get_confluence_picks(days: int = 5, min_engines: int = 2):
    """교차검증 픽 — 여러 AI 엔진이 최근 동시에 잡은 종목."""
    from db import load_confluence_picks
    days = max(1, min(int(days), 30))
    min_engines = max(1, min(int(min_engines), 4))
    picks = await asyncio.to_thread(load_confluence_picks, days, min_engines)
    return {"picks": picks, "days": days, "min_engines": min_engines}


@router.get("/confluence/performance")
async def get_confluence_performance():
    """교차검증 픽의 사후 성과 — 대조군(패턴스크리너 단독)과 비교.

    화면의 '겹칠수록 승률이 높다'가 실제로 맞는지 확인하는 용도다. 표본이 적으면
    프런트가 '근거 부족'으로 표시한다.
    """
    from db import confluence_hit_rate
    return await asyncio.to_thread(confluence_hit_rate)


@router.get("/notifications/feed")
async def get_notification_feed():
    """프론트 벨 알림이 폴링하는 서버측 완료 이벤트(자동 시나리오·트리거된 가격알림 등)."""
    from db import load_notification_feed
    events = await asyncio.to_thread(load_notification_feed)
    return {"events": events}


@router.get("/agent-daily-issues")
async def get_agent_daily_issues(days: int = 2):
    """에이전트가 자동 분석한 오늘의 핫이슈/심리 조회."""
    from db import load_agent_daily_issues
    issues = await asyncio.to_thread(load_agent_daily_issues, days)
    return {"issues": issues}


@router.get("/agent-scenarios")
async def get_agent_scenarios(days: int = 1):
    """에이전트가 자동 생성한 시나리오 조회 (시나리오 탭 표시용)."""
    from db import load_agent_scenarios
    scenarios = await asyncio.to_thread(load_agent_scenarios, days)
    return {"scenarios": scenarios}


@router.post("/agent-daily-issues/refresh")
async def refresh_agent_daily_issues(_credit: dict = Depends(consume_ai_credit)):
    """오늘의 이슈 즉시 재분석 (수동 트리거). 일반 유저는 크레딧 1 차감."""
    from ai_engine import analyze_agent_daily_issues
    return await asyncio.to_thread(analyze_agent_daily_issues)


@router.get("/peer-compare")
async def get_peer_compare(ticker: str, market: str = "국내"):
    """[동종 비교 v3.151.0] 같은 섹터 동종 + 교차 시장 카운터파트를 지표와 함께 반환.

    LLM 호출 0 — 가격·지표는 기존 함수를 재사용하고, 각 종목에 섀도우 리그에서
    실측된 구간 라벨(이슈×지지 61% / 눌림목 52.5% / 모멘텀추격 33.3%)을 붙인다.
    """
    from peer_compare import compare_peers
    return await asyncio.to_thread(compare_peers, ticker, market)


@router.get("/compare")
async def get_compare(tickers: str, valuation: bool = False):
    """[임의 종목 비교 v3.164.0] 지정한 종목들을 나란히 비교 (최대 5개).

    tickers: 콤마 구분 (예: 005930,NVDA,000660). 국내·미국 혼합 가능.
    valuation=true면 PER/PBR/시총도 붙인다(네이버 스크래핑이라 느림 — 필요할 때만).
    LLM 호출 0.
    """
    from peer_compare import compare_tickers
    lst = [t.strip() for t in str(tickers or "").split(",") if t.strip()]
    return await asyncio.to_thread(compare_tickers, lst, valuation)


@router.post("/compare-verdict")
async def post_compare_verdict(payload: dict = Body(...), _credit: dict = Depends(consume_ai_credit)):
    """[종목 비교 추천 v3.165.0] 담아둔 종목 중 이슈를 타는 것·매수 관점에서 나은 것을 고른다.

    body: {"tickers": ["005930","NVDA"]}
    지표·수급·이슈·실측구간·저장된 AI 분석을 근거로 LLM 1회 호출(검색 없음).
    """
    from peer_compare import compare_tickers
    from ai_engine import compare_verdict
    lst = [str(t).strip() for t in (payload.get("tickers") or []) if str(t).strip()]
    if len(lst) < 2:
        return {"error": "비교하려면 종목이 2개 이상 필요합니다."}
    data = await asyncio.to_thread(compare_tickers, lst, False)
    return await asyncio.to_thread(compare_verdict, data.get("rows") or [])


@router.get("/agent-learning")
async def get_agent_learning():
    """AI 에이전트 자기학습 요약 — 조건별 승률 규칙 (다른 AI 기능 공용)."""
    from db import load_agent_learning_summary
    return await asyncio.to_thread(load_agent_learning_summary)


@router.post("/capital-rotation")
async def capital_rotation(ticker: str = "", user: dict = Depends(get_current_user),
                           _credit: dict = Depends(consume_ai_credit)):
    """보유 종목 자금 회전 분석 — 홀딩/차익실현/로테이션 판단 (SSE). ticker 지정 시 단일 종목."""
    from ai_engine import analyze_capital_rotation
    owner = user["username"]   # 세션에서 강제 — 포트폴리오 소유자는 로그인 유저 (USER 하드코딩 버그 수정)

    async def _gen():
        msg = f"💼 {ticker} 진단 중..." if ticker else "💼 보유 종목 지표 + 수급 데이터 분석 중..."
        yield _sse({"status": "running", "message": msg})
        try:
            result = await asyncio.to_thread(analyze_capital_rotation, owner, ticker)
            if "error" in result:
                yield _sse({"status": "error", "message": result["error"]})
            else:
                yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


@router.post("/alert/send-daily")
async def send_daily_alert_now(_user: dict = Depends(get_current_user)):
    """텔레그램 일일 알림 즉시 발송 (수동 트리거)."""
    from ai_engine import send_daily_alert
    return await asyncio.to_thread(send_daily_alert)


@router.get("/alert/preview-daily")
async def preview_daily_alert():
    """일일 알림 메시지 미리보기 (발송 안 함)."""
    from ai_engine import compose_daily_alert_message
    text, meta = await asyncio.to_thread(compose_daily_alert_message)
    return {"preview": text, "meta": meta}


@router.post("/alert/send-scenario")
async def send_scenario_alert_now(_user: dict = Depends(get_current_user)):
    """오늘의 시나리오 텔레그램 알림 즉시 발송 (수동 트리거)."""
    from ai_engine import send_scenario_alert
    return await asyncio.to_thread(send_scenario_alert)


@router.get("/alert/preview-scenario")
async def preview_scenario_alert():
    """시나리오 알림 메시지 미리보기 (발송 안 함)."""
    from ai_engine import compose_scenario_alert_message
    text, meta = await asyncio.to_thread(compose_scenario_alert_message)
    return {"preview": text, "meta": meta}


@router.post("/alert/send-scenario-tracking")
async def send_scenario_tracking_alert_now(_user: dict = Depends(get_current_user)):
    """시나리오 추적 결과(등장가 대비 수익률) 텔레그램 즉시 발송 (수동 트리거)."""
    from ai_engine import send_scenario_tracking_alert
    return await asyncio.to_thread(send_scenario_tracking_alert)


@router.get("/alert/preview-scenario-tracking")
async def preview_scenario_tracking_alert():
    """시나리오 추적 결과 알림 메시지 미리보기 (발송 안 함)."""
    from ai_engine import compose_scenario_tracking_alert_message
    text, meta = await asyncio.to_thread(compose_scenario_tracking_alert_message)
    return {"preview": text, "meta": meta}


@router.post("/scenario-tracking/run")
async def run_scenario_tracking(_user: dict = Depends(get_current_user)):
    """시나리오 등장 종목의 사후 가격 추적 실행."""
    from ai_engine import track_scenario_stocks_performance
    return await asyncio.to_thread(track_scenario_stocks_performance)


@router.post("/scenario-tracking/backfill-themes")
async def backfill_scenario_themes_now(force: bool = False, _user: dict = Depends(get_current_user)):
    """[v3.194.0] 테마 이름표를 과거 행에 소급 적용한다 (규칙 기반·과금 0원).

    `theme_taxonomy.py`의 사전을 손친 직후에는 force=true로 전량 재분류할 것.
    평소에는 일일 작업이 빈 행만 훑으므로 수동 호출이 필요 없다.
    """
    from db import backfill_scenario_themes
    return await asyncio.to_thread(backfill_scenario_themes, force)


@router.post("/scenario-tracking/repair-tickers")
async def repair_scenario_tickers_now(apply: bool = False, _user: dict = Depends(get_current_user)):
    """[v3.196.0] AI가 틀리게 적은 종목코드를 이름 기준으로 교정한다.

    apply=false(기본)면 무엇을 바꿀지만 돌려준다. apply=true면 실제로 고치고, 그 행의
    측정값(가격·수익률·벤치마크·mom5)을 NULL로 되돌려 추적 job이 올바른 종목으로 다시 재게 한다.
    상시 감시는 현황판 V20이 한다.
    """
    from db import repair_scenario_tickers
    return await asyncio.to_thread(repair_scenario_tickers, not apply)


@router.get("/scenario-tracking/stats")
async def get_scenario_tracking_stats():
    """시나리오 적중률 통계 조회 — 가격 재추적 없이 DB 집계만 빠르게 반환.
    (가격 추적은 POST /scenario-tracking/run에서만 수행)"""
    from ai_engine import load_scenario_tracking_stats
    stats = await asyncio.to_thread(load_scenario_tracking_stats)
    # [v3.202.1] by_scenario는 키워드가 1회성이라 7,740행(2.6MB)까지 불었다. 화면은 상위 5개만
    # 쓰는데 통째로 보내서 Next 프록시·터널을 거치면 30~60초 → 성과 페이지 승률 칸이 빈칸이었다.
    # 전체 건수는 by_scenario_total로 남긴다.
    bs = stats.get("by_scenario") or []
    stats["by_scenario_total"] = len(bs)
    stats["by_scenario"] = bs[:30]
    return stats


@router.get("/scenario-hit-rates")
async def get_scenario_hit_rates():
    """시장 방향 × 역할별 최근 8주 실측 적중률 — 시나리오 카드의 AI 확률 옆 배지 (v3.212.0). 과금 0."""
    from ai_engine import load_scenario_hit_rates
    return await asyncio.to_thread(load_scenario_hit_rates)


@router.get("/scenario-mom5")
async def get_scenario_mom5(tickers: str = Query("")):
    """시나리오 종목의 최근 5거래일 수익률 — '추격주의' 배지 (v3.212.0). 최대 40종목, 30분 캐시."""
    from ai_engine import scenario_live_mom5
    tks = [t for t in tickers.split(",") if t.strip()][:40]
    return await asyncio.to_thread(scenario_live_mom5, tks)


@router.get("/scenario-inst-flow")
async def get_scenario_inst_flow(tickers: str = Query("")):
    """시나리오 국내 종목의 최근 5개 수급 스냅샷일 중 기관 순매수/순매도 일수 — '기관 꾸준히 매수' 배지 (v3.213.0)."""
    from db import load_inst_streak
    tks = [t for t in tickers.split(",") if t.strip()][:40]
    return await asyncio.to_thread(load_inst_streak, tks)


@router.get("/market-judgment/stats")
async def get_market_judgment_stats():
    """그날 시장 판단(매수 기회/중립/관망) 채점 — v3.208.0. DB 집계만, 과금 0."""
    from market_judgment import load_judgment_stats
    return await asyncio.to_thread(load_judgment_stats)


def _enrich_scenario_list_current(rows: list) -> list:
    """추적 목록에 현재가/현재수익률 보강.
    KR=KRX_PRICE_CACHE(인메모리, 즉시), US=1회 배치 yfinance(서킷 브레이커 가드).
    소스 장애 시 현재가는 None으로 두고 등장가/d수익률만 그대로 반환한다."""
    def _is_us(tk) -> bool:
        return any(ch.isalpha() for ch in str(tk))

    # KR 현재가: 백그라운드로 갱신되는 인메모리 캐시 재사용
    kr_cache = {}
    try:
        from api.main import KRX_PRICE_CACHE
        kr_cache = KRX_PRICE_CACHE
    except Exception:
        pass

    # [v3.163.0] 캐시가 비었으면 토스 벌크 시세로 직접 채운다.
    # KRX_PRICE_CACHE는 fdr.StockListing("KRX")로 전종목을 받아오는데, data.krx.co.kr
    # 경로가 막히면서 404가 지속돼 캐시가 0종목이 됐다(pykrx도 같은 벽에 막힌다).
    # 그 결과 이 목록의 국내 219건이 전부 현재가 공백으로 내려갔다.
    # 토스는 심볼 목록을 한 번에 받으므로(실측 100종목 0.46초) 필요한 종목만 조회하면 된다.
    # 캐시가 살아 있으면 그대로 쓰고, 비었을 때만 부른다 — 정상 복구 시 부하가 늘지 않는다.
    kr_need = sorted({str(r["ticker"]).strip().zfill(6) for r in rows
                      if not _is_us(r["ticker"]) and str(r.get("ticker") or "").strip()})
    kr_need = [t for t in kr_need if t not in kr_cache and t.lstrip("0") not in kr_cache]
    if kr_need:
        try:
            from toss_api import get_prices as _toss_prices
            _fetched = {}
            for i in range(0, len(kr_need), 100):      # 100개씩 나눠 호출
                _fetched.update(_toss_prices(kr_need[i:i + 100]) or {})
            if _fetched:
                kr_cache = dict(kr_cache)              # 원본 캐시를 오염시키지 않는다
                for _t, _p in _fetched.items():
                    if _p and float(_p) > 0:
                        kr_cache[str(_t).zfill(6)] = {"price": float(_p)}
        except Exception as e:
            print(f"[scenario tracking] 토스 벌크 시세 실패(무시): {e}")

    # US 현재가: 1회 배치 다운로드 (서킷 열려있으면 건너뜀)
    us_tickers = sorted({str(r["ticker"]).strip().upper() for r in rows if _is_us(r["ticker"])})
    us_prices: dict = {}
    if us_tickers:
        from api.circuit import yf_breaker
        if not yf_breaker.is_open():
            try:
                import yfinance as yf
                import pandas as pd
                data = yf.download(us_tickers, period="1d", progress=False, timeout=8, threads=True)
                try:
                    close = data["Close"]
                except Exception:
                    close = data
                if isinstance(close, pd.DataFrame):
                    last = close.dropna(how="all")
                    if not last.empty:
                        last = last.iloc[-1]
                        for t in us_tickers:
                            v = last.get(t)
                            if v is not None and pd.notna(v):
                                us_prices[t] = float(v)
                else:  # 단일 티커 → Series
                    s = close.dropna()
                    if len(s):
                        us_prices[us_tickers[0]] = float(s.iloc[-1])
                yf_breaker.record_success()
            except Exception:
                yf_breaker.record_failure()

    for r in rows:
        tk = str(r["ticker"]).strip()
        cur_price = None
        if _is_us(tk):
            cur_price = us_prices.get(tk.upper())
        else:
            c = kr_cache.get(tk.zfill(6)) or kr_cache.get(tk)
            if c:
                cur_price = c.get("price")
        # 진입가(captured_price)는 다음 날 아침 추적이 채운다. 그 전에는 등장 순간 시세로 잰다.
        cap = r.get("captured_price") or r.get("quote_price")
        r["current_price"] = round(cur_price, 2) if cur_price else None
        r["current_return"] = (
            round((cur_price - cap) / cap * 100, 2)
            if (cur_price and cap and cap > 0) else None
        )
    return rows


@router.get("/scenario-tracking/list")
async def get_scenario_tracking_list():
    """추적 중인 시나리오 종목 목록 + 현재가/현재수익률 (가격 추적 재실행 없음)."""
    from ai_engine import load_scenario_tracking_list
    rows = await asyncio.to_thread(load_scenario_tracking_list)
    rows = await asyncio.to_thread(_enrich_scenario_list_current, rows)
    from ai_engine import add_scenario_list_verdicts
    rows = await asyncio.to_thread(add_scenario_list_verdicts, rows)
    return rows


@router.get("/entry-timing")
async def get_entry_timing(source: str = "leading", market: str = "kr", _admin: dict = Depends(require_admin)):
    """[관리자] 시간대별 진입 타이밍 통계 (source: leading/personal/all, market: kr/us)."""
    from ai_engine import analyze_entry_timing
    result = await asyncio.to_thread(analyze_entry_timing, source, market)
    return result


@router.post("/pattern-profile/build")
async def build_pattern_profile_endpoint(_admin: dict = Depends(require_admin)):
    """[관리자] 패턴 프로파일(전체/개인/리딩방)을 즉시 재빌드합니다."""
    from ai_engine import build_pattern_profile
    try:
        profile_all      = await asyncio.to_thread(build_pattern_profile, 'all')
        profile_personal = await asyncio.to_thread(build_pattern_profile, 'personal')
        profile_leading  = await asyncio.to_thread(build_pattern_profile, 'leading')
        if "error" in profile_all:
            return {"success": False, "message": profile_all["error"]}
        return {"success": True, "profile": profile_all,
                "personal_trades": profile_personal.get("total_trades"),
                "leading_trades":  profile_leading.get("total_trades")}
    except Exception as e:
        return {"success": False, "message": str(e)}


@router.post("/supply-rotation-detect")
async def supply_rotation_detect(_credit: dict = Depends(consume_ai_credit)):
    """실시간 수급 이동 감지 — 오늘 거래량·등락률·뉴스 종합 분석 (SSE)."""
    from ai_engine import detect_realtime_supply_rotation

    async def _gen():
        yield _sse({"status": "running", "message": "📡 실시간 시장 데이터 수집 중..."})
        try:
            result = await asyncio.to_thread(detect_realtime_supply_rotation)
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


@router.post("/supply-rotation-detect/us")
async def supply_rotation_detect_us(_credit: dict = Depends(consume_ai_credit)):
    """미국 주식 수급 이동 감지 — yfinance institutional/insider/volume 기반 (SSE)."""
    from ai_engine import detect_us_supply_rotation

    async def _gen():
        yield _sse({"status": "running", "message": "📡 미국 종목 yfinance 데이터 수집 중..."})
        try:
            result = await asyncio.to_thread(detect_us_supply_rotation)
            yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())


@router.get("/pattern-profile")
async def get_pattern_profile():
    """저장된 패턴 프로파일 조회."""
    from db import load_pattern_profile
    profile = await asyncio.to_thread(load_pattern_profile)
    return {"profile": profile}


@router.post("/leading-room-patterns")
async def leading_room_patterns(_admin: dict = Depends(require_admin)):
    """[관리자] 리딩방 거래 내역 기술적 패턴 AI 분석 (SSE)."""
    from ai_engine import analyze_leading_room_patterns

    async def _gen():
        yield _sse({"status": "running", "message": "📊 리딩방 거래 기록 및 지표 수집 중... (종목 수에 따라 30초~1분 소요)"})
        try:
            result = await asyncio.to_thread(analyze_leading_room_patterns)
            if "error" in result:
                yield _sse({"status": "error", "message": result["error"]})
            else:
                yield _sse({"status": "done", "result": result})
        except Exception as e:
            yield _sse({"status": "error", "message": str(e)})

    return _sse_response(_gen())





