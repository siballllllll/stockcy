"""AI 타점 포착(국내) 매일 자동 실행 (v3.235.0, 12-23 사용자 요청)

예전에는 대시보드에서 버튼을 눌러야만 돌았고, 결과는 그 브라우저 localStorage에만 남았다.
이제 평일 장 시작 직후(09:05) 백엔드가 한 번 돌려서
  ① save_realtime_picks — 픽 이력(교차검증·성과 추적용)
  ② ai_cache 'realtime_picks_kr_latest' — 화면이 바로 띄우는 최신 결과
에 남긴다. 버튼으로 돌린 결과도 ②를 갱신한다(api/routers/ai.py).

왜 09:00 직전이 아니라 09:05인가: 이 엔진의 재료는 거래량·등락률·외국인·기관 순위인데,
장 전(08:50)에는 전날 마감 숫자뿐이다. 개장 5분이면 오늘 숫자가 첫 5분봉과 함께 잡힌다.
잠자기로 놓쳤으면 장중(15:20 전) 깨어난 시점에 한 번 따라잡는다.
"""
from __future__ import annotations

import concurrent.futures as _fut
from datetime import datetime

CACHE_KEY = "realtime_picks_kr_latest"
RUN_AT = (9, 5)
LAST_CALL = (15, 20)


def collect_inputs() -> tuple:
    """대시보드 라우트와 같은 재료를 모은다(각 20~25초 타임아웃, 실패한 건 빈 값)."""
    from data_kr import (get_kr_market_index, get_kr_volume_ranking,
                         get_kr_change_ranking, get_kr_frgn_inst_rank)
    from ai_engine import get_hot_sectors_nowait
    with _fut.ThreadPoolExecutor(max_workers=6) as ex:
        jobs = {
            "mkt": ex.submit(get_kr_market_index),
            "vol": ex.submit(get_kr_volume_ranking),
            "chg_j": ex.submit(get_kr_change_ranking, "J"),
            "chg_q": ex.submit(get_kr_change_ranking, "Q"),
            "inv_j": ex.submit(get_kr_frgn_inst_rank, "J", 30),
            "inv_q": ex.submit(get_kr_frgn_inst_rank, "Q", 30),
        }
        out = {}
        for k, f in jobs.items():
            try:
                out[k] = f.result(timeout=25)
            except Exception as e:
                print(f"[daily picks] {k} 수집 실패: {e}")
                out[k] = None
    lst = lambda v: v if isinstance(v, list) else []
    mkt = out["mkt"] if isinstance(out["mkt"], dict) else {}
    hs = None
    try:
        c = get_hot_sectors_nowait()
        hs = (c or {}).get("sectors") or None
    except Exception:
        pass
    return mkt, lst(out["vol"]), lst(out["chg_j"]) + lst(out["chg_q"]), hs, (lst(out["inv_j"]) + lst(out["inv_q"])) or None


def save_latest(result: dict, source: str) -> None:
    from db import save_ai_cache
    if not isinstance(result, dict) or not result.get("picks"):
        return
    save_ai_cache(CACHE_KEY, {**result, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                              "source": source}, 30)


def run() -> dict:
    from ai_engine import generate_realtime_picks
    from db import save_realtime_picks
    mkt, vol, chg, hs, inv = collect_inputs()
    result = generate_realtime_picks(mkt, vol, chg, hs, inv)
    picks = (result or {}).get("picks") or []
    n = save_realtime_picks(picks, "KR") if picks else 0
    save_latest(result, "auto")
    print(f"[daily picks] 국내 타점 포착 {len(picks)}종목 (이력 적재 {n}건)")
    return result or {}


def is_trading_day(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    try:
        from api.agent import _KR_HOLIDAYS
        return now.strftime("%Y-%m-%d") not in _KR_HOLIDAYS
    except Exception:
        return True


def due(now: datetime) -> bool:
    """오늘 아직 안 돌았고, 장 시작 5분 뒤 ~ 15:20 사이인가."""
    if not is_trading_day(now) or not (RUN_AT <= (now.hour, now.minute) < LAST_CALL):
        return False
    from db import load_ai_cache
    c = load_ai_cache(CACHE_KEY) or {}
    return not str(c.get("generated_at") or "").startswith(now.strftime("%Y-%m-%d"))
