from google import genai
from google.genai import types
import st_compat as st
import requests
import os
import urllib3
import json
import re
import time
import threading

# SSL 경고 무시 (방화벽 우회)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ── 핫 섹터 모듈 레벨 캐시 (Streamlit 락 우회용) ─────────────────────────────
# asyncio.wait_for로 @st.cache_data 함수를 캔슬했을 때 락이 남아
# 다음 요청 스레드가 무기한 대기하는 문제를 방지한다.
_HS_CACHE_LOCK = threading.Lock()
_HS_CACHE_DATA: dict | None = None
_HS_CACHE_TS: float = 0.0
_HS_CACHE_TTL = 3600  # 1시간


def get_hot_sectors_nowait() -> dict | None:
    """캐시된 핫 섹터를 즉시(락 없이) 반환. 캐시 미스·만료 시 None."""
    if _HS_CACHE_DATA and (time.time() - _HS_CACHE_TS) < _HS_CACHE_TTL:
        return _HS_CACHE_DATA
    # 모듈(메모리) 캐시 미스 → DB 캐시 폴백.
    # analyze_kr_hot_sectors가 DB 캐시 적중 시 Gemini 호출 없이 조기 반환하면
    # 모듈 캐시가 비어, 서버 재시작 직후 스크리너의 핫섹터 보너스가 통째로
    # 무력화되던 문제를 보정한다. load_ai_cache는 로컬 SQLite라 블로킹 없음.
    try:
        from db import load_ai_cache
        _cached = load_ai_cache("kr_hot_sectors_latest")
        if isinstance(_cached, dict) and "error" not in _cached and "sectors" in _cached:
            _update_hs_cache(_cached)
            return _cached
    except Exception:
        pass
    return None


def _update_hs_cache(result: dict):
    global _HS_CACHE_DATA, _HS_CACHE_TS
    if isinstance(result, dict) and "sectors" in result:
        with _HS_CACHE_LOCK:
            _HS_CACHE_DATA = result
            _HS_CACHE_TS = time.time()


def _fix_kr_stock_names(stocks: list) -> list:
    """AI가 생성한 한국 종목 name을 실제 KRX 코드→이름 맵으로 교정.
    KRX에 없는 코드(AI 허구)는 목록에서 제거."""
    try:
        from data_kr import get_kr_code_to_name_map
        code_map = get_kr_code_to_name_map()
    except Exception:
        return stocks
    remove_idx = []
    for i, s in enumerate(stocks):
        tk = str(s.get("ticker", "")).strip()
        if tk.isdigit() and len(tk) == 6:
            if tk in code_map:
                s["name"] = code_map[tk]   # 이름 교정
            else:
                remove_idx.append(i)        # 실재하지 않는 코드 → 제거
    for i in reversed(remove_idx):
        stocks.pop(i)
    return stocks


def _fix_scenario_names(res: dict) -> dict:
    """시나리오 결과 전체의 한국 종목명 교정."""
    for issue in res.get("issues", [res]):  # issues 리스트 OR 단일 dict
        for sc in issue.get("scenarios", []):
            _fix_kr_stock_names(sc.get("rising_stocks", []))
            _fix_kr_stock_names(sc.get("falling_stocks", []))
            _fix_kr_stock_names(sc.get("theme_stocks", []))
    return res


def _diversify_probabilities(res: dict) -> dict:
    """확률(probability_pct) 정규화 — A+B=100 보정과 라벨 일치만 수행한다.

    [v3.134.0] 원래 이 함수는 5의 배수(60·65·70…)가 들어오면 제목 해시로 ±1~3 흔들어
    62·73처럼 '정밀해 보이게' 만들었다. 그러나 그 흔들기는 정보량이 0이면서 정밀도만
    가장하는 것이라, 60%를 62%로 바꿔도 더 정확해지지 않고 오히려 근거 있는 수치처럼
    읽히게 만든다. 확률 보정(calibration) 측정을 시작하는 마당에 관측값을 인위적으로
    훼손할 이유가 없어 제거했다. 둥근 값이 나오면 둥근 값 그대로 기록한다.
    """
    def _to_int(v):
        try:
            return int(round(float(v)))
        except (TypeError, ValueError):
            return None

    def _prob_label(pct: int) -> str:
        return "높음" if pct >= 70 else ("보통" if pct >= 40 else "낮음")

    for issue in res.get("issues", [res]):
        scenarios = issue.get("scenarios", [])
        if not scenarios:
            continue
        anchor = scenarios[0]
        a = _to_int(anchor.get("probability_pct"))
        if a is None:
            continue
        a = max(5, min(95, a))             # 범위만 클램프 (값 자체는 모델이 낸 그대로 보존)
        anchor["probability_pct"] = a
        if "probability" in anchor:
            anchor["probability"] = _prob_label(a)
        # 상호배타 B 시나리오는 100-A로 보정
        if len(scenarios) >= 2:
            other = scenarios[1]
            b = 100 - a
            other["probability_pct"] = b
            if "probability" in other:
                other["probability"] = _prob_label(b)
    return res


def _override_targets(res: dict) -> dict:
    """시나리오 종목에 현재가 기반 매수타점/목표가/손절선 덮어쓰기."""
    def _is_kr(tk):
        return str(tk).strip().isdigit() and len(str(tk).strip()) == 6

    # 1. 시나리오 내부의 모든 티커 수집
    tickers = set()
    for issue in res.get("issues", [res]):
        for sc in issue.get("scenarios", []):
            for group in ["rising_stocks", "falling_stocks", "theme_stocks"]:
                for s in sc.get(group, []):
                    tk = str(s.get("ticker", "")).strip()
                    if tk:
                        tickers.add(tk)

    # 2. 티커 분류 및 가격 일괄 조회
    price_map = {}
    if tickers:
        kr_tickers = [tk for tk in tickers if _is_kr(tk)]
        us_tickers = [tk for tk in tickers if not _is_kr(tk)]
        
        # 2.1 미국 주식 배치 조회 (yfinance + KIS API 하이브리드)
        if us_tickers:
            try:
                import yfinance as yf
                data = yf.download(us_tickers, period="2d", interval="1d", progress=False, auto_adjust=True, timeout=1.5)
                if not data.empty:
                    close_df = data["Close"]
                    for tk in us_tickers:
                        try:
                            if len(us_tickers) == 1:
                                closes = close_df.dropna()
                            else:
                                closes = close_df[tk].dropna()
                            if not closes.empty:
                                price_map[tk] = round(float(closes.iloc[-1]), 2)
                        except Exception:
                            pass
            except Exception as e:
                print(f"[Override Targets] US yfinance batch failed: {e}")

            # yfinance 실패했거나 누락된 미국 티커에 대한 KIS API 고속 폴백
            from data_kr import get_us_stock_price_kis
            for tk in us_tickers:
                if tk not in price_map or price_map[tk] <= 0:
                    for exch in ["NASDAQ", "NYSE", "AMEX"]:
                        try:
                            kis_res = get_us_stock_price_kis(tk, exch)
                            if kis_res and kis_res.get("price", 0) > 0:
                                price_map[tk] = float(kis_res["price"])
                                break
                        except Exception:
                            pass

        # 2.2 국내 주식 배치 조회 (KIS API 우선 후 yfinance 폴백)
        if kr_tickers:
            from data_kr import get_kr_stock_price
            missing_kr = []
            for tk in kr_tickers:
                try:
                    d = get_kr_stock_price(tk)
                    price = float((d or {}).get("price", 0) or 0)
                    if price > 0:
                        price_map[tk] = price
                    else:
                        missing_kr.append(tk)
                except Exception:
                    missing_kr.append(tk)
            
            # KIS 조회에 실패한 한국 티커들은 yfinance 배치로 일괄 회수
            if missing_kr:
                try:
                    import yfinance as yf
                    yf_kr_tickers = []
                    for tk in missing_kr:
                        yf_kr_tickers.append(tk + ".KS")
                        yf_kr_tickers.append(tk + ".KQ")
                    
                    data = yf.download(yf_kr_tickers, period="2d", interval="1d", progress=False, auto_adjust=True, timeout=1.5)
                    if not data.empty:
                        close_df = data["Close"]
                        for tk in missing_kr:
                            price = 0.0
                            for suffix in [".KS", ".KQ"]:
                                try:
                                    full_tk = tk + suffix
                                    if len(yf_kr_tickers) == 1:
                                        closes = close_df.dropna()
                                    else:
                                        closes = close_df[full_tk].dropna()
                                    if not closes.empty:
                                        price = float(closes.iloc[-1])
                                        break
                                except Exception:
                                    pass
                            if price > 0:
                                price_map[tk] = price
                except Exception as e:
                    print(f"[Override Targets] KR yfinance batch failed: {e}")

    # 3. O(1) 매핑을 통한 가격 덮어쓰기 및 타점 산정
    def _process_group(stocks: list):
        for s in stocks:
            tk = str(s.get("ticker", "")).strip()
            if not tk:
                continue
            is_kr = _is_kr(tk)
            cp = price_map.get(tk, 0.0)
            rating = str(s.get("signal", ""))
            
            if cp > 0:
                if rating in ("추천", "매우 강력 추천"):
                    try:
                        gain = float(str(s.get("expected_gain_pct", "6.0")).strip().replace("%", "").replace("+", ""))
                    except Exception:
                        gain = 6.0
                    try:
                        loss = float(str(s.get("expected_loss_pct", "-2.0")).strip().replace("%", ""))
                        if loss > 0: loss = -loss
                    except Exception:
                        loss = -2.0

                    if is_kr:
                        s["buy_target"]  = f"{int(cp * 0.97):,}원 ~ {int(cp * 1.00):,}원 (현재가 대비 1~3% 분할 눌림목 매수 대기)"
                        s["sell_target"] = f"{int(cp * (1 + gain / 100)):,}원 (+{gain:.1f}%)"
                        s["stop_loss"]   = f"{int(cp * (1 + loss / 100)):,}원 ({loss:.1f}%)"
                    else:
                        s["buy_target"]  = f"${cp * 0.97:.2f} ~ ${cp * 1.00:.2f} (1~3% 분할 눌림목 매수 대기)"
                        s["sell_target"] = f"${cp * (1 + gain / 100):.2f} (+{gain:.1f}%)"
                        s["stop_loss"]   = f"${cp * (1 + loss / 100):.2f} ({loss:.1f}%)"
                else:
                    s["buy_target"]  = "관망 (진입 타점 없음)"
                    s["sell_target"] = "관망"
                    s["stop_loss"]   = "관망"
            else:
                # 가격 조회 실패
                if rating in ("추천", "매우 강력 추천"):
                    s["buy_target"]  = "시세 조회 중 (잠시 후 새로고침)"
                    s["sell_target"] = "시세 조회 중"
                    s["stop_loss"]   = "시세 조회 중"
                else:
                    s["buy_target"]  = "관망 (진입 타점 없음)"
                    s["sell_target"] = "관망"
                    s["stop_loss"]   = "관망"

    for issue in res.get("issues", [res]):
        for sc in issue.get("scenarios", []):
            _process_group(sc.get("rising_stocks", []))
            _process_group(sc.get("falling_stocks", []))
            _process_group(sc.get("theme_stocks", []))
            
    return res


def get_market_news(category="general"):
    """Yahoo Finance를 활용해 최신 시장 뉴스를 가져옵니다."""
    import yfinance as yf
    try:
        news_items = []
        try:
            spy_news = yf.Ticker("SPY").news
            if spy_news:
                news_items.extend(spy_news[:5])
            qqq_news = yf.Ticker("QQQ").news
            if qqq_news:
                news_items.extend(qqq_news[:5])
        except Exception:
            pass

        if not news_items:
            return "최신 뉴스 데이터를 가져올 수 없습니다."

        extracted_news = []
        for item in news_items[:8]:
            content = item.get('content', item)
            headline = content.get('title', item.get('title', ''))
            summary = content.get('summary', item.get('summary', ''))

            url = ""
            if 'link' in item:
                url = item['link']
            elif 'canonicalUrl' in content:
                url = content['canonicalUrl'].get('url', '')
            elif 'clickThroughUrl' in content:
                url = content['clickThroughUrl'].get('url', '')

            if headline and url:
                extracted_news.append(f"Headline: {headline}\nSummary: {summary}\nURL: {url}")

        if not extracted_news:
            return "최신 뉴스 데이터를 파싱할 수 없습니다."

        return "\n\n".join(extracted_news)
    except Exception as e:
        return f"뉴스 데이터 로드 실패: {e}"


# 모델 폴백 순서 — 2026-06 기준 이 API 키로 generate_content 실측 통과 + thinking_budget=0 수용 모델만.
#   (구 gemini-2.0-flash=신규사용자 404, gemini-1.5-flash=v1alpha 미존재로 제거.
#    gemini-2.5-pro는 budget=0을 거부(400)하므로 제외, gemini-flash-latest는 항상 현행 flash 별칭)
_MODEL_FALLBACK = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
]

# thinking ON일 때 사용할 thinking 예산(토큰). 무제한(-1) 대신 적당히 묶어 비용 폭주 방지.
# 등급 산정·심층 시나리오 등 '판단'이 중요한 분석형 함수에만 thinking=True로 적용.
_THINKING_BUDGET_ON = 2048

# 할당량/속도 제한(429) 차단 만료 시각 — 시간 기반 백오프.
# [v3.127.2] 기존 불리언 플래그는 한 번 켜지면 모든 호출을 차단해 성공 기회가 없어
# 영원히 안 풀리는 데드락이었음(7/8 저녁 429 1회 → 7/9~10 이틀간 AI 전면 마비 실측).
# 429 시 10분 차단 후 자동 재시도 — 순간 속도 제한이면 즉시 회복, 일일 소진이면
# 10분마다 1회 프로브만 나가고 자정 리셋 후 자연 복구.
_QUOTA_BLOCK_UNTIL = 0.0
_QUOTA_BACKOFF_SEC = 600

# API 호출 타임아웃 (초)
_API_TIMEOUT_SEC = 90


def _strip_hanja(text: str) -> str:
    """AI 출력에서 CJK 한자를 제거합니다. 자주 나오는 析(석), 分(분) 등 포함."""
    # 자주 등장하는 한자 → 한글 치환 (문맥상 분석, 분기 등)
    _MAP = {
        "析": "석",  # 분析 → 분석
        "分": "분",  # 分析 → 분析 (이미 앞에서 처리되어 잔여 제거)
        "報": "보",
        "株": "주",
        "場": "장",
        "高": "고",
        "低": "저",
        "買": "매",
        "賣": "매",
        "益": "익",
        "損": "손",
    }
    for hanja, hangul in _MAP.items():
        text = text.replace(hanja, hangul)
    # 나머지 CJK 통합 한자 전체 제거 (U+4E00~U+9FFF)
    text = re.sub(r'[一-鿿]', '', text)
    return text


def _clean_ai_json(raw: str) -> str:
    """AI 응답 텍스트에서 JSON을 추출 가능한 형태로 정제합니다."""
    # 한자 제거 (먼저 처리)
    text = _strip_hanja(raw)
    # BOM 제거
    text = text.lstrip('﻿').strip()
    # 백틱 코드블록 제거
    text = re.sub(r'```(?:json)?', '', text).strip()
    # /* ... */ 블록 주석 제거
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
    # // 한줄 주석 제거
    text = re.sub(r'//[^\n"]*', '', text)
    # bare ellipsis placeholder: "key": ... → "key": null
    text = re.sub(r':\s*\.\.\.', ': null', text)
    # trailing comma 제거: ,} 또는 ,]
    text = re.sub(r',\s*([}\]])', r'\1', text)
    return text


def _friendly_error(e: Exception) -> str:
    """Exception을 사용자 친화적 한국어 메시지로 변환합니다."""
    err = str(e)
    if "API_TIMEOUT" in err:
        return "AI 응답 시간이 초과됐습니다. 잠시 후 다시 시도해주세요."
    if "QUOTA_EXHAUSTED" in err or "429" in err or "RESOURCE_EXHAUSTED" in err:
        return "오늘 AI 사용량이 초과됐습니다. 내일 자정 이후 다시 시도해주세요."
    if "503" in err or "UNAVAILABLE" in err:
        return "AI 서버가 일시적으로 과부하 상태입니다. 잠시 후 다시 시도해주세요."
    if "empty_response" in err or (isinstance(e, AttributeError) and "text" in err):
        return "AI로부터 응답을 받지 못했습니다. 잠시 후 다시 시도해주세요."
    if isinstance(e, (json.JSONDecodeError, ValueError)):
        return "AI 응답 형식 오류입니다. 잠시 후 다시 시도해주세요."
    return "AI 분석 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."


def _repair_truncated_json(fragment: str):
    """잘린 JSON 복구 시도. 성공 시 parsed 결과, 실패 시 None."""
    s = fragment.rstrip()
    s = re.sub(r',\s*$', '', s)
    s = re.sub(r',?\s*"[^"\\]*(?:\\.[^"\\]*)?\s*:\s*$', '', s)  # 불완전 key:
    s = re.sub(r',?\s*"[^"\\]*$', '', s)                          # 불완전 문자열
    s = re.sub(r',\s*$', '', s)

    depth_brace = s.count('{') - s.count('}')
    depth_bracket = s.count('[') - s.count(']')
    if depth_brace < 0 or depth_bracket < 0:
        return None

    repaired = s + ']' * depth_bracket + '}' * depth_brace
    try:
        return json.loads(repaired)
    except Exception:
        return None


def _parse_json_response(response) -> dict:
    """API 응답에서 JSON 추출 (빈 응답·잘린 JSON 자동 복구). 실패 시 ValueError."""
    if response is None:
        raise ValueError("empty_response")
    raw = getattr(response, 'text', None) or ""
    if not raw.strip():
        raise ValueError("empty_response")

    text = _clean_ai_json(raw)

    for start_char in ('{', '['):
        idx = text.find(start_char)
        if idx == -1:
            continue
        try:
            result, _ = json.JSONDecoder().raw_decode(text, idx)
            return result
        except json.JSONDecodeError:
            repaired = _repair_truncated_json(text[idx:])
            if repaired is not None:
                return repaired

    try:
        return json.loads(text)
    except Exception:
        # [진단] 파싱 실패 시 원문 일부를 로그로 남김 (서버 콘솔 확인용)
        try:
            print(f"[_parse_json_response 실패] 길이={len(raw)} 앞150={raw[:150]!r} 끝150={raw[-150:]!r}")
        except Exception:
            pass
        raise ValueError("no_json_found")


class LLMResponse:
    """Gemini 및 OpenAI 응답을 동일한 인터페이스(text, model, tokens, latency 등)로 추상화한 래퍼."""
    def __init__(self, text: str, model: str = "", in_tokens: int = 0, out_tokens: int = 0,
                 latency_sec: float = 0.0, provider: str = "openai", search_used: bool = False,
                 raw_response: any = None):
        self.text = text
        self.model = model
        self.in_tokens = in_tokens
        self.out_tokens = out_tokens
        self.total_tokens = in_tokens + out_tokens
        self.latency_sec = round(latency_sec, 3)
        self.provider = provider
        self.search_used = search_used
        self.raw_response = raw_response

    def __str__(self):
        return self.text

    def __repr__(self):
        return f"<LLMResponse provider={self.provider} model={self.model} in={self.in_tokens} out={self.out_tokens} lat={self.latency_sec}s>"


def _calc_estimated_cost(provider: str, model: str, in_tokens: int, out_tokens: int) -> float:
    """토큰 수 기반 추정 비용 (USD) 계산.

    ⚠️ out_tokens에는 반드시 thinking 토큰이 포함된 값을 넘길 것 (호출부에서 total-in으로 계산).
    gemini-2.5 계열은 thinking을 출력 단가로 과금하는데, usage_metadata의
    candidates_token_count에는 thinking이 빠져 있어 그대로 쓰면 실측이 절반 아래로 나온다.
    [v3.150.0] 단가도 2.5-flash 실단가($0.30 / $2.50)로 정정 — 종전 값(0.075/0.30)은
    단종된 1.5/2.0-flash 기준이라 출력 비용을 8.3배 낮게 잡고 있었다."""
    p = provider.lower()
    m = model.lower()
    # 긴 이름부터 매칭 — gpt-4.1-mini가 gpt-4.1에, gemini-2.5-flash-lite가 2.5-flash에 잘못 붙지 않도록
    table = _OPENAI_COST_TABLE if ("gpt" in m or m.startswith("o")) else _GEMINI_COST_TABLE
    for key in sorted(table, key=len, reverse=True):
        if key in m:
            in_rate, out_rate = table[key]
            if key in _GEMINI_2027_DOUBLE and time.localtime().tm_year >= 2027:
                in_rate, out_rate = in_rate * 2, out_rate * 2
            return (in_tokens * in_rate + out_tokens * out_rate) / 1_000_000
    if "gemini" in m or "gemini" in p:
        # 표에 없는 Gemini는 현행 주력(2.5-flash) 단가로 — 0원으로 두면 비용 집계에서 사라진다
        return (in_tokens * 0.30 + out_tokens * 2.50) / 1_000_000
    return 0.0


# [v3.209.0] 2026-10-26 공식 가격표 기준 (USD / 100만 토큰, 입력·출력). 출력에는 thinking/추론 토큰 포함.
#   https://developers.openai.com/api/docs/pricing · https://ai.google.dev/gemini-api/docs/pricing
_OPENAI_COST_TABLE = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "o3-mini": (1.10, 4.40),
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-5.5": (5.00, 30.00),
    "gpt-5.6-luna": (0.20, 1.20),
    "gpt-6-luna": (0.10, 0.50),
    "gpt-6-sol": (2.00, 10.00),
    "gpt-6-astra": (10.00, 50.00),
}

_GEMINI_COST_TABLE = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.1-pro": (2.00, 12.00),   # 프롬프트 20만 토큰 이하 기준
}
# 2026년 말까지 할인가 — 2027-01-01부터 입력·출력 모두 두 배(가격표 명시)
_GEMINI_2027_DOUBLE = {"gemini-3.6-flash", "gemini-3.8-flash"}


def _log_llm_usage(response, source: str, use_search: bool = False, provider: str = "gemini", latency_sec: float = 0.0):
    """[비용/성능 추적] 각 LLM(Gemini/OpenAI) 호출의 토큰·비용·지연시간을 JSONL에 1줄 기록."""
    try:
        from datetime import datetime
        if isinstance(response, LLMResponse):
            in_t = response.in_tokens
            out_t = response.out_tokens
            tot_t = response.total_tokens
            mdl = response.model
            prov = response.provider
            lat = response.latency_sec
        else:
            # Gemini 원본 응답 객체
            um = getattr(response, "usage_metadata", None)
            in_t = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
            out_t = int(getattr(um, "candidates_token_count", 0) or 0) if um else 0
            tot_t = int(getattr(um, "total_token_count", 0) or 0) if um else 0
            mdl = str(getattr(response, "model_version", "") or getattr(response, "model", "") or "gemini")
            prov = provider
            lat = round(latency_sec, 3)

        # [v3.150.0] thinking 토큰을 다시 기록한다.
        # candidates_token_count(out_t)에는 thinking이 빠져 있는데 과금은 출력 단가로 되므로,
        # out_t만 쓰면 비용이 절반 아래로 나온다(실측: 딥다이브 1회 15원 → 실제 31원).
        # 예전에는 이 필드가 있었는데 LLMResponse 래퍼로 리팩터하면서 유실됐다 — 집계 쪽은
        # 계속 think를 읽고 있어서(없으면 0) 그때부터 조용히 누락된 값을 보고하고 있었다.
        # ⚠️ total - in - out 으로 역산하지 말 것. total_token_count에는 검색 그라운딩의
        #    도구 토큰까지 섞여 있어 thinking을 과대계상한다(실측 3,360 vs 역산 6,457).
        _um_src = getattr(response, "raw_response", None) if isinstance(response, LLMResponse) else response
        _um2 = getattr(_um_src, "usage_metadata", None) if _um_src is not None else None
        think_t = int(getattr(_um2, "thoughts_token_count", 0) or 0) if _um2 is not None else 0
        cost = _calc_estimated_cost(prov, mdl, in_t, out_t + think_t)
        rec = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": source or "unknown",
            "provider": prov,
            "model": mdl,
            "in": in_t,
            "out": out_t,
            "think": think_t,
            "total": tot_t,
            "latency_sec": lat,
            "cost_usd": round(cost, 6),
            "search": bool(use_search),
        }

        # 1. 통합 로깅
        path_all = os.path.join(os.path.dirname(__file__), "data_csv", "ai_usage.jsonl")
        os.makedirs(os.path.dirname(path_all), exist_ok=True)
        with open(path_all, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        # 2. 기존 gemini_usage.jsonl 호환 기록 (Gemini인 경우)
        if prov == "gemini":
            path_gem = os.path.join(os.path.dirname(__file__), "data_csv", "gemini_usage.jsonl")
            with open(path_gem, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _shadow_compare(provider, response, latency, prompt, source, use_search, temperature,
                    response_mime_type, max_output_tokens, thinking):
    """[v3.209.0] 메인 응답이 나간 뒤 같은 질문을 신형 모델에도 던져 기록만 한다(model_shadow.py).
    실행에는 영향 없음 — 어떤 실패도 삼킨다."""
    try:
        import model_shadow
        if isinstance(response, LLMResponse):
            text, mdl, in_t, out_t = response.text, response.model, response.in_tokens, response.out_tokens
        else:
            try:
                text = response.text or ""
            except Exception:
                text = ""
            um = getattr(response, "usage_metadata", None)
            in_t = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
            out_t = (int(getattr(um, "candidates_token_count", 0) or 0)
                     + int(getattr(um, "thoughts_token_count", 0) or 0)) if um else 0
            mdl = str(getattr(response, "model_version", "") or "gemini")
        model_shadow.maybe_shadow(
            provider, mdl, text, latency, _calc_estimated_cost(provider, mdl, in_t, out_t),
            prompt, source, use_search=use_search, temperature=temperature,
            response_mime_type=response_mime_type, max_output_tokens=max_output_tokens, thinking=thinking)
    except Exception:
        pass


def _log_gemini_usage(response, source: str, use_search: bool = False, latency_sec: float = 0.0):
    """기존 _log_gemini_usage 호환 래퍼."""
    _log_llm_usage(response, source, use_search=use_search, provider="gemini", latency_sec=latency_sec)


def log_engine_benchmark(ticker: str, name: str, market: str, position: str,
                          primary_provider: str, primary: dict,
                          secondary_provider: str, secondary: dict):
    """[엔진 비교 벤치마크 v3.129.0] 실거래를 결정한 기본 엔진과, 참고용으로 물어본
    다른 엔진의 매매 판단을 나란히 JSONL에 축적한다 (실행은 항상 기본 엔진만).
    나중에 '두 엔진이 얼마나 자주 다른 판단을 내리는지 / 어느 쪽이 확신도가 더 후한지'를
    집계하는 데 쓴다 (실현손익 귀속까지는 아직 없음 — 향후 표본이 쌓이면 확장)."""
    try:
        from datetime import datetime
        rec = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "ticker": ticker, "name": name, "market": market, "position": position,
            "primary_provider": primary_provider,
            "primary_action": (primary or {}).get("action"),
            "primary_confidence": (primary or {}).get("confidence"),
            "secondary_provider": secondary_provider,
            "secondary_action": (secondary or {}).get("action"),
            "secondary_confidence": (secondary or {}).get("confidence"),
            "agree": (primary or {}).get("action") == (secondary or {}).get("action"),
        }
        path = os.path.join(os.path.dirname(__file__), "data_csv", "ai_engine_benchmark.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def get_engine_benchmark_report(days: int = 30) -> dict:
    """log_engine_benchmark로 쌓인 표본을 집계 — 합의율, 프로바이더별 평균 확신도, 액션 분포."""
    from datetime import datetime, timedelta
    from collections import Counter
    path = os.path.join(os.path.dirname(__file__), "data_csv", "ai_engine_benchmark.jsonl")
    cutoff = datetime.now() - timedelta(days=days)
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    if datetime.strptime(d["ts"], "%Y-%m-%d %H:%M:%S") >= cutoff:
                        rows.append(d)
                except Exception:
                    continue
    except FileNotFoundError:
        pass

    if not rows:
        return {"sample": 0, "period_days": days}

    agree_n = sum(1 for r in rows if r.get("agree"))
    by_provider = {}
    for key in ("primary", "secondary"):
        actions = Counter(r.get(f"{key}_action") for r in rows)
        confs = [r.get(f"{key}_confidence") for r in rows if r.get(f"{key}_confidence") is not None]
        prov_names = Counter(r.get(f"{key}_provider") for r in rows)
        for prov, n in prov_names.items():
            by_provider.setdefault(prov, {"n": 0, "actions": Counter(), "conf_sum": 0.0, "conf_n": 0})
        for r in rows:
            p = r.get(f"{key}_provider")
            a = r.get(f"{key}_action")
            c = r.get(f"{key}_confidence")
            if p is None:
                continue
            by_provider[p]["n"] += 1
            by_provider[p]["actions"][a] += 1
            if c is not None:
                by_provider[p]["conf_sum"] += c
                by_provider[p]["conf_n"] += 1

    provider_stats = {}
    for prov, s in by_provider.items():
        provider_stats[prov] = {
            "n": s["n"],
            "action_dist": dict(s["actions"]),
            "avg_confidence": round(s["conf_sum"] / s["conf_n"], 1) if s["conf_n"] else None,
        }

    return {
        "sample": len(rows),
        "period_days": days,
        "agree_rate_pct": round(agree_n / len(rows) * 100, 1),
        "provider_stats": provider_stats,
    }


_OPENAI_CLIENT = None
_OPENAI_CLIENT_LOCK = threading.Lock()

def _get_openai_client():
    """OpenAI 클라이언트 싱글톤 반환."""
    global _OPENAI_CLIENT
    if _OPENAI_CLIENT is None:
        with _OPENAI_CLIENT_LOCK:
            if _OPENAI_CLIENT is None:
                from openai import OpenAI
                api_key = os.getenv("OPENAI_API_KEY", "")
                if not api_key:
                    raise ValueError("OPENAI_API_KEY가 .env 파일에 설정되어 있지 않습니다.")
                # max_retries=0: SDK 기본 재시도(2회)가 켜져 있으면 timeout_sec가 시도당 예산이 되어
                # 최악의 경우 timeout_sec의 3배까지 조용히 늘어남(에러 없이 성공) — 자율매매 스캔이
                # 순차 동기 호출이라 이게 누적되면 스캔 1회가 몇 분씩 걸려 백엔드가 멈춘 것처럼 보임.
                # 상위(_call_llm)에 이미 모델 폴백 로직이 있으므로 SDK 이중 재시도는 불필요.
                _OPENAI_CLIENT = OpenAI(api_key=api_key, max_retries=0)
    return _OPENAI_CLIENT


def _is_reasoning_openai(model: str) -> bool:
    """[v3.228.0 V31] 추론형 모델(gpt-5·6 세대, o-시리즈)은 4o-mini와 파라미터가 다르다(10-26 실측):
    temperature 거부 · max_tokens 대신 max_completion_tokens(추론 토큰 포함) ·
    웹검색과 JSON 모드 동시 사용 불가. 이름으로 가른다."""
    m = (model or "").lower()
    return m.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))


def _openai_create_dropping(fn, kw, tries=3):
    """400 'Unsupported parameter: X'면 X만 떼고 다시 보낸다(모델·SDK 버전 차이 흡수)."""
    for _ in range(tries):
        try:
            return fn(**kw)
        except Exception as e:
            msg = str(e)
            for p in ("temperature", "reasoning_effort", "reasoning", "max_completion_tokens", "text"):
                if p in kw and f"'{p}'" in msg:
                    print(f"[openai] {kw.get('model')} '{p}' 거부 → 빼고 재시도")
                    kw.pop(p)
                    break
            else:
                raise
    return fn(**kw)


def _call_openai(prompt, use_search=False, temperature=0.7, response_mime_type=None,
                 timeout_sec=None, max_output_tokens=8000, model=None, _source=None) -> LLMResponse:
    """OpenAI API 호출 헬퍼 (Chat Completions / Responses 호환 + 지연시간 및 비용 로깅).

    use_search=True면 Responses API의 web_search 도구로 실시간 웹 검색을
    실제로 수행한다 (그냥 켜기만 하고 검색은 안 하면 Gemini 대비 시황·뉴스 그라운딩이
    통째로 빠지는 것과 같아서, 반드시 실검색 경로를 타도록 분리했다).
    _source: 호출 출처(기능명) 강제 지정 — _call_llm 경유 시 원래 호출자 함수명을 그대로
    비용 로그에 남기기 위함 (지정 없으면 직접 호출자를 inspect로 추정).
    """
    import inspect as _inspect
    import time as _t
    if _source:
        _usage_src = _source
    else:
        try:
            _usage_src = _inspect.stack()[1].function
        except Exception:
            _usage_src = "unknown"

    _timeout = timeout_sec if timeout_sec else _API_TIMEOUT_SEC
    target_model = model or os.getenv("OPENAI_MODEL", "gpt-6-luna")
    _reasoning = _is_reasoning_openai(target_model)
    # V24 그림자 비교: @low가 4o-mini와 판단 98.4% 일치·비용 x1.09. @none은 타임아웃이 잦았다.
    _effort = os.getenv("OPENAI_REASONING_EFFORT", "low").strip() or "low"
    client = _get_openai_client()

    start_t = _t.perf_counter()
    try:
        if use_search:
            # ── 실시간 웹 검색 그라운딩 (Responses API) ──────────────────────
            # [v3.201.0] JSON 강제가 이 경로에만 빠져 있었다. 아래 else(Chat Completions)는
            # response_format={"type":"json_object"}를 넣는데 여기는 아무 지시가 없어서,
            # Gemini 장애 시 넘어온 종목분석이 **줄글**로 돌아와 파서가 통째로 버렸다.
            #   실측(2026-09-30): Gemini 크레딧 고갈 → openai로 failover → 내용은 정상인
            #   1,475자 리포트를 받았는데 JSON이 아니라 "분석 오류"로 떨어졌다.
            #   즉 이중화의 반쪽이 실제로는 못 쓰는 상태였다.
            want_json = (response_mime_type == "application/json"
                         or "json" in prompt.lower())
            _input = prompt
            if want_json:
                # SDK/모델 버전에 따라 Responses API의 구조화 출력 파라미터 이름이 달라
                # 거부될 수 있다. 그래서 **프롬프트 지시를 1차 수단**으로 두고,
                # 구조화 파라미터는 되면 얹는 식으로 쓴다(아래 TypeError 폴백).
                _input = prompt + (
                    "\n\n[출력 형식] 인사말·설명·마크다운 코드펜스 없이 "
                    "**JSON 객체 하나만** 출력하라. 다른 텍스트를 덧붙이지 말 것.")
            kwargs = {
                "model": target_model,
                "input": _input,
                "tools": [{"type": "web_search"}],
                "temperature": temperature,
                "timeout": _timeout,
            }
            if max_output_tokens:
                kwargs["max_output_tokens"] = max_output_tokens
            if _reasoning:
                # 추론형: temperature 거부, 검색+JSON 모드 동시 불가 → 프롬프트 지시만으로 JSON을 받는다.
                kwargs.pop("temperature", None)
                kwargs["reasoning"] = {"effort": _effort}
            elif want_json:
                kwargs["text"] = {"format": {"type": "json_object"}}
            try:
                response = _openai_create_dropping(client.responses.create, kwargs)
            except Exception as _je:
                # 구조화 파라미터를 지원하지 않는 SDK/모델이면 그것만 떼고 재시도한다.
                # (프롬프트 지시는 남으므로 JSON 요구 자체는 유지된다)
                if want_json and "text" in kwargs:
                    kwargs.pop("text", None)
                    print(f"[openai] Responses 구조화 출력 미지원 → 프롬프트 지시로 대체 ({str(_je)[:60]})")
                    response = client.responses.create(**kwargs)
                else:
                    raise
            latency = _t.perf_counter() - start_t

            res_text = getattr(response, "output_text", "") or ""
            usage = getattr(response, "usage", None)
            in_tokens = int(getattr(usage, "input_tokens", 0) or 0) if usage else 0
            out_tokens = int(getattr(usage, "output_tokens", 0) or 0) if usage else 0
            actual_model = getattr(response, "model", target_model)
        else:
            messages = [
                {"role": "user", "content": prompt}
            ]
            kwargs = {
                "model": target_model,
                "messages": messages,
                "temperature": temperature,
                "timeout": _timeout,
            }
            if _reasoning:
                kwargs.pop("temperature", None)
                kwargs["reasoning_effort"] = _effort
                if max_output_tokens:
                    # max_completion_tokens는 추론 토큰까지 포함한다 — 본문이 잘리지 않게 여유를 둔다.
                    kwargs["max_completion_tokens"] = int(max_output_tokens) + 2000
            elif max_output_tokens:
                kwargs["max_tokens"] = max_output_tokens

            # JSON 응답 요청 처리 — prompt에 'json' 단어가 포함되어야 json_object 모드가 동작함
            if response_mime_type == "application/json" or "json" in prompt.lower():
                kwargs["response_format"] = {"type": "json_object"}

            response = _openai_create_dropping(client.chat.completions.create, kwargs)
            latency = _t.perf_counter() - start_t

            res_text = response.choices[0].message.content or ""
            in_tokens = int(getattr(response.usage, "prompt_tokens", 0) or 0)
            out_tokens = int(getattr(response.usage, "completion_tokens", 0) or 0)
            actual_model = getattr(response, "model", target_model)

        llm_res = LLMResponse(
            text=res_text,
            model=actual_model,
            in_tokens=in_tokens,
            out_tokens=out_tokens,
            latency_sec=latency,
            provider="openai",
            search_used=bool(use_search),
            raw_response=response
        )
        _log_llm_usage(llm_res, _usage_src, use_search=use_search, provider="openai", latency_sec=latency)
        _shadow_compare("openai", llm_res, latency, prompt, _usage_src,
                        use_search, temperature, response_mime_type, max_output_tokens, False)
        return llm_res

    except Exception as e:
        latency = _t.perf_counter() - start_t
        print(f"[_call_openai 에러] model={target_model} latency={latency:.2f}s error={e}")
        raise e


def _call_llm(prompt, use_search=False, temperature=0.7, response_mime_type=None,
              timeout_sec=None, max_output_tokens=8000, thinking=False,
              provider=None, model=None, allow_failover=True):
    """통합 LLM 라우터 (AI_PROVIDER 환경변수 또는 provider 인자에 따라 분기).

    지원 모드:
    - 'gemini' (기본): Gemini 우선 호출. 실패 시(할당량 소진·타임아웃·장애 등) OpenAI로 자동 전환.
    - 'openai': OpenAI 우선 호출. 실패 시 Gemini로 자동 전환.
    - 'hybrid': 역할 분담 — use_search=True(실시간 검색/그라운딩 필요)면 Gemini 우선,
      False(냉철한 판단·JSON 구조화)면 OpenAI 우선. 각각 실패 시 반대쪽으로 자동 전환.
    - 'benchmark': Gemini와 OpenAI를 항상 동시 실행해 지연시간/비용/성능을 나란히 로깅
      (failover가 아니라 매 호출 2배 비용 — 비교/실험 전용, 상시 운영 비추천).

    allow_failover=False: provider를 명시적으로 강제 지정해 "그 엔진 자체의" 응답이 필요한
    호출(예: 엔진 비교 벤치마크에서 참고 엔진의 판단을 따로 관측할 때)에서, 실패 시 반대
    엔진으로 조용히 대체되어 비교 표본이 오염되는 것을 막는다.

    [비용 로그 출처 보존] _call_gemini/_call_openai는 "바로 위 호출자 함수명"을
    inspect로 추정해 ai_usage.jsonl의 source로 남긴다. 이 라우터를 한 겹 거치면
    그 추정값이 항상 "_call_llm"이 되어 기능별 비용 추적(예: generate_market_scenarios가
    비용의 주범이라는 식의 분석)이 무력화되므로, 진짜 호출자를 여기서 한 번만 잡아
    _source로 그대로 흘려보낸다.
    """
    import inspect as _inspect
    try:
        _caller_src = _inspect.stack()[1].function
    except Exception:
        _caller_src = "unknown"

    active_provider = (provider or os.getenv("AI_PROVIDER", "gemini")).strip().lower()

    def _call_gem():
        import time as _t
        t0 = _t.perf_counter()
        gem_res = _call_gemini(prompt, use_search=use_search, temperature=temperature,
                               response_mime_type=response_mime_type, timeout_sec=timeout_sec,
                               max_output_tokens=max_output_tokens, thinking=thinking,
                               _source=_caller_src)
        lat = _t.perf_counter() - t0
        text = getattr(gem_res, "text", "") or str(gem_res)
        um = getattr(gem_res, "usage_metadata", None)
        in_t = int(getattr(um, "prompt_token_count", 0) or 0) if um else 0
        out_t = int(getattr(um, "candidates_token_count", 0) or 0) if um else 0
        mdl = str(getattr(gem_res, "model_version", "") or getattr(gem_res, "model", "") or "gemini-2.5-flash")
        return LLMResponse(
            text=text, model=mdl, in_tokens=in_t, out_tokens=out_t, latency_sec=lat,
            provider="gemini", search_used=bool(use_search), raw_response=gem_res
        )

    def _call_oai():
        return _call_openai(prompt, use_search=use_search, temperature=temperature,
                            response_mime_type=response_mime_type, timeout_sec=timeout_sec,
                            max_output_tokens=max_output_tokens, model=model, _source=_caller_src)

    if active_provider == "benchmark":
        import time as _t
        gem_res = None
        gem_err = None
        try:
            gem_res = _call_gem()
        except Exception as ge:
            gem_err = ge

        oai_res = None
        oai_err = None
        try:
            oai_res = _call_oai()
        except Exception as oe:
            oai_err = oe

        print(f"[BENCHMARK] Gemini={'OK' if gem_res else str(gem_err)} | OpenAI={'OK' if oai_res else str(oai_err)}")
        if oai_res is not None:
            return oai_res
        if gem_res is not None:
            return gem_res
        raise gem_err or oai_err or Exception("All LLM providers failed in benchmark mode")

    if active_provider == "hybrid":
        if use_search:
            primary, secondary, primary_name, secondary_name = _call_gem, _call_oai, "gemini", "openai"
        else:
            primary, secondary, primary_name, secondary_name = _call_oai, _call_gem, "openai", "gemini"
    elif active_provider == "openai":
        primary, secondary, primary_name, secondary_name = _call_oai, _call_gem, "openai", "gemini"
    else:
        primary, secondary, primary_name, secondary_name = _call_gem, _call_oai, "gemini", "openai"

    try:
        return primary()
    except Exception as e1:
        if not allow_failover:
            raise
        # [v3.136.3] 프로세스 종료 중 실패는 폴백하지 않는다.
        # _call_gemini는 호출마다 ThreadPoolExecutor를 만드는데, 인터프리터 종료가 시작되면
        # "cannot schedule new futures after interpreter shutdown"으로 실패한다. 이때 폴백하면
        # 어차피 버려질 응답을 받으려고 반대 엔진을 유료로 호출하게 된다(재시작마다 반복).
        # 엔진 장애가 아니라 우리 쪽 생명주기 문제이므로 그대로 올린다.
        if "interpreter shutdown" in str(e1) or "cannot schedule new futures" in str(e1):
            raise
        print(f"[failover] {primary_name} 호출 실패({e1}) → {secondary_name}로 전환")
        try:
            return secondary()
        except Exception:
            # 둘 다 실패하면 1차(원래 활성 엔진) 에러가 원인 파악에 더 유용하므로 그걸 올린다.
            raise e1


def _call_gemini(prompt, use_search=False, temperature=0.7, response_mime_type=None, timeout_sec=None, max_output_tokens=8000, thinking=False, _source=None):
    """Gemini API 호출 공통 헬퍼 (모델 폴백 + 재시도 + 타임아웃).
    [비용방어] gemini-2.5 계열은 기본적으로 thinking_budget=0으로 thinking 토큰(출력 토큰으로 과금되는
    주범)을 차단한다. thinking=True를 주면 _THINKING_BUDGET_ON(제한된 예산)만큼 추론을 켠다 —
    등급 산정·심층 시나리오 등 '판단'이 중요한 분석형 함수에만 사용할 것.
    기본 max_output_tokens=8000 — 구조화 JSON이 잘리지 않도록 충분히 확보하되 출력은 자연 종료(STOP).
    초장문 시나리오가 필요하면 호출부에서 명시적으로 더 늘릴 것.
    _source: 호출 출처(기능명) 강제 지정 — _call_llm 경유 시 원래 호출자 함수명을 그대로
    비용 로그에 남기기 위함 (지정 없으면 직접 호출자를 inspect로 추정).
    """
    import concurrent.futures
    import copy
    _timeout = timeout_sec if timeout_sec else _API_TIMEOUT_SEC
    global _QUOTA_BLOCK_UNTIL
    # [비용 추적] 어느 기능이 이 호출을 했는지 = 바로 위 호출자 함수명 (없으면 강제 지정값 사용)
    if _source:
        _usage_src = _source
    else:
        try:
            import inspect as _inspect
            _usage_src = _inspect.stack()[1].function
        except Exception:
            _usage_src = "unknown"

    import time as _qt
    if _qt.time() < _QUOTA_BLOCK_UNTIL:
        _left = int((_QUOTA_BLOCK_UNTIL - _qt.time()) / 60) + 1
        raise Exception(f"QUOTA_EXHAUSTED: Gemini 할당량/속도 제한으로 약 {_left}분간 호출을 쉬는 중입니다. 자동 재시도됩니다.")

    import time as _gt
    _start_t = _gt.perf_counter()

    api_key = os.getenv("GEMINI_API_KEY", "")
    client = genai.Client(api_key=api_key, http_options={"api_version": "v1alpha"})

    config_kwargs = {"temperature": temperature}
    if max_output_tokens:
        config_kwargs["max_output_tokens"] = max_output_tokens
    if use_search:
        config_kwargs["tools"] = [{"google_search": {}}]
    elif response_mime_type:
        config_kwargs["response_mime_type"] = response_mime_type

    config = types.GenerateContentConfig(**config_kwargs)

    def _do_call(mdl, cfg):
        # gemini-2.5 계열은 thinking이 기본 활성화되어 max_output_tokens 예산을 소모하고 thinking 토큰이
        # 출력 토큰으로 과금됨. 기본은 thinking_budget=0으로 차단(비용/예산 보호), 분석형 호출만 thinking=True.
        if str(mdl).startswith("gemini-2.5") or str(mdl).startswith("gemini-flash"):
            try:
                cfg = copy.copy(cfg)
                cfg.thinking_config = types.ThinkingConfig(thinking_budget=(_THINKING_BUDGET_ON if thinking else 0))
            except Exception:
                pass
        return client.models.generate_content(model=mdl, contents=prompt, config=cfg)

    last_err = None
    for model in _MODEL_FALLBACK:
        for attempt in range(2):
            try:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                future = ex.submit(_do_call, model, config)
                try:
                    response = future.result(timeout=_timeout)
                except concurrent.futures.TimeoutError:
                    ex.shutdown(wait=False)  # 블로킹 없이 즉시 해제
                    raise Exception(f"API_TIMEOUT: AI 응답 대기 시간({_timeout}초)을 초과했습니다. 잠시 후 다시 시도해주세요.")
                ex.shutdown(wait=False)

                _log_gemini_usage(response, _usage_src, use_search, latency_sec=_gt.perf_counter() - _start_t)
                _shadow_compare("gemini", response, _gt.perf_counter() - _start_t, prompt, _usage_src,
                                use_search, temperature, response_mime_type, max_output_tokens, thinking)
                return response

            except Exception as api_err:
                err_str = str(api_err)
                last_err = api_err

                # 타임아웃 — 즉시 중단 (재시도 무의미)
                if "API_TIMEOUT" in err_str:
                    raise api_err

                # 할당량/속도 제한 — 10분 백오프 후 자동 재시도 (영구 차단 금지)
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                    _QUOTA_BLOCK_UNTIL = _qt.time() + _QUOTA_BACKOFF_SEC
                    raise api_err

                # 서버 일시 오류 — 1회 재시도 후 다음 모델로
                if "503" in err_str or "UNAVAILABLE" in err_str:
                    if attempt == 0:
                        time.sleep(3)
                        continue
                    break

                # 모델 없음 혹은 그라운딩 v1beta 모델 404 오류 → 검색 없이 순수 AI 즉시 재시도
                if ("404" in err_str or "NOT_FOUND" in err_str) and use_search:
                    print(f"[AI] 모델 404 감지 (그라운딩 v1beta 호환성 우려) → 검색 없이 즉시 우회 재시도합니다. 모델: {model}")
                    config_no_search = types.GenerateContentConfig(temperature=temperature)
                    if response_mime_type:
                        config_no_search.response_mime_type = response_mime_type
                    try:
                        ex2 = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                        future2 = ex2.submit(_do_call, model, config_no_search)
                        try:
                            response = future2.result(timeout=_timeout)
                        finally:
                            ex2.shutdown(wait=False)
                        return response
                    except Exception as fallback_err:
                        print(f"Fallback without search for 404 also failed: {fallback_err}")

                # 순수 404 오류이거나 검색이 이미 꺼져있었을 때만 다음 모델로 폴백
                if "404" in err_str or "NOT_FOUND" in err_str:
                    print(f"[AI] 모델 {model} 사용 불가 (404), 다음 모델로 폴백. 에러: {err_str[:120]}")
                    break

                # Google Search 권한 오류 (403) → 검색 없이 재시도
                if "403" in err_str and use_search:
                    config_no_search = types.GenerateContentConfig(temperature=temperature)
                    if response_mime_type:
                        config_no_search.response_mime_type = response_mime_type
                    try:
                        ex2 = concurrent.futures.ThreadPoolExecutor(max_workers=1)
                        future2 = ex2.submit(_do_call, model, config_no_search)
                        try:
                            response = future2.result(timeout=_timeout)
                        finally:
                            ex2.shutdown(wait=False)
                        return response
                    except Exception as fallback_err:
                        print(f"Fallback without search also failed: {fallback_err}")
                        break

                raise api_err

    raise last_err


def _fetch_target_news(query: str, limit: int = 4) -> str:
    """구글 뉴스 RSS를 활용해 특정 키워드에 대한 최신 뉴스 헤드라인과 요약을 초고속(0.5초 이내) 수집합니다."""
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests
    import re

    if not query or not query.strip():
        return ""

    try:
        # 구글 뉴스 RSS 검색 API 호출 (hl=ko, gl=KR)
        encoded_query = urllib.parse.quote(query.strip())
        url = f"https://news.google.com/rss/search?q={encoded_query}&hl=ko&gl=KR&ceid=KR:ko"
        
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
        }
        
        # 2.5초 내로 타임아웃 주어 딜레이 최소화
        resp = requests.get(url, headers=headers, timeout=2.5)
        if resp.status_code != 200:
            return ""
            
        root = ET.fromstring(resp.content)
        items = root.findall(".//item")
        
        news_list = []
        for idx, item in enumerate(items[:limit]):
            title_el = item.find("title")
            desc_el = item.find("description")
            pub_el = item.find("pubDate")
            
            title = title_el.text if title_el is not None else ""
            desc = desc_el.text if desc_el is not None else ""
            pub_date = pub_el.text if pub_el is not None else ""
            
            # HTML 태그 제거 (구글 뉴스 RSS description에는 간혹 html이 섞여 있음)
            desc_clean = re.sub(r'<[^>]*>', '', desc).strip()
            
            # 너무 긴 설명 축소
            if len(desc_clean) > 200:
                desc_clean = desc_clean[:200] + "..."
                
            news_list.append(f"[{idx+1}] {title}\n    - 요약: {desc_clean}\n    - 보도일시: {pub_date}")
            
        if not news_list:
            return "최근 24시간 동안 관련된 특정 뉴스 팩트가 조회되지 않았습니다."
            
        return "\n\n".join(news_list)
        
    except Exception as e:
        print(f"[RAG 뉴스 검색 오류] {e}")
        return ""


def _fetch_target_news_us(query: str, limit: int = 5) -> str:
    """구글 뉴스 RSS를 활용해 미국 주식(영문) 특정 키워드에 대한 최신 뉴스 헤드라인과 요약을 초고속(0.5초 이내) 수집합니다."""
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests
    import re

    if not query or not query.strip():
        return ""

    try:
        # 구글 뉴스 RSS 미국(영어) 검색 API 호출
        encoded_query = urllib.parse.quote(query.strip())
        url = f"https://news.google.com/rss/search?q={encoded_query}&hl=en&gl=US&ceid=US:en"
        
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36"
        }
        
        resp = requests.get(url, headers=headers, timeout=2.5)
        if resp.status_code != 200:
            return ""
            
        root = ET.fromstring(resp.content)
        items = root.findall(".//item")
        
        news_list = []
        for idx, item in enumerate(items[:limit]):
            title_el = item.find("title")
            desc_el = item.find("description")
            pub_el = item.find("pubDate")
            
            title = title_el.text if title_el is not None else ""
            desc = desc_el.text if desc_el is not None else ""
            pub_date = pub_el.text if pub_el is not None else ""
            
            desc_clean = re.sub(r'<[^>]*>', '', desc).strip()
            if len(desc_clean) > 200:
                desc_clean = desc_clean[:200] + "..."
                
            news_list.append(f"[{idx+1}] {title}\n    - Summary: {desc_clean}\n    - Published: {pub_date}")
            
        if not news_list:
            return "No recent target news found for the US market query."
            
        return "\n\n".join(news_list)
        
    except Exception as e:
        print(f"[RAG US 뉴스 검색 오류] {e}")
        return ""


def generate_daily_briefing():
    """
    Google Search Grounding을 사용해 오늘 주도 섹터 브리핑을 생성합니다.
    """
    prompt = """
    당신은 월스트리트 최고의 단타 트레이딩 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
    지금 즉시 구글 검색을 통해 오늘 미국 주식 시장에서 가장 자금이 많이 쏠리고 강력하게 급등하고 있는 '주도 섹터(테마)' 3가지를 정확하게 분석해주세요.

    ⚠️ [종목 신뢰성 원칙] related_stocks에 포함하는 모든 종목은 NYSE/NASDAQ에 실제 상장된 심볼인지 구글 검색으로 반드시 확인하세요. 확인되지 않는 심볼은 절대 포함하지 마세요.

    반드시 아래 JSON 형식으로만 응답해야 하며, 어떠한 주석(//)이나 부가 설명도 하지 마세요.
    {
      "sectors": [
        {
          "keyword": "섹터명 (예: 반도체, 비트코인 등)",
          "is_main": true 또는 false,
          "reason": "해당 섹터가 현재 왜 급등하고 있는지 구글 검색된 최신 뉴스를 바탕으로 심도 있게 분석",
          "reference_news_title": "관련된 실제 최신 뉴스 헤드라인 (구글 검색 결과 기반)",
          "reference_news_url": "해당 뉴스의 실제 원문 URL 링크",
          "related_stocks": [
            {"name_kr": "종목명(한국어)", "ticker": "티커기호"}
          ]
        }
      ]
    }
    """
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.7)
        return _parse_json_response(response)
    except Exception as e:
        return {"error": _friendly_error(e), "sectors": []}


def generate_market_commentary() -> dict:
    """리딩방 칼럼 스타일의 '시장 해설' — 지금 장이 왜 이렇게(한쪽으로 쏠려) 움직이는지를
    구조적·심리적 요인(패시브 자금 집중, 알고리즘 동조매매, 군집행동, 센티먼트 쏠림 등)으로
    풀어준다. 구글 검색 그라운딩 + 실제 외국인·기관 수급 데이터를 근거로 엮는다.
    반환: {title, commentary(마크다운), generated_at} 또는 {error, ...}."""
    from datetime import datetime

    # 실데이터 컨텍스트: 외국인·기관 순매수/순매도 상위 (코스피)
    ctx_lines = []
    try:
        from data_kr import get_kr_frgn_inst_rank
        fb = get_kr_frgn_inst_rank("J", 6, "buy") or []
        fs = get_kr_frgn_inst_rank("J", 6, "sell") or []
        if fb:
            ctx_lines.append("외국인·기관 순매수 상위(코스피): " + ", ".join(x.get("종목명", "") for x in fb if x.get("종목명")))
        if fs:
            ctx_lines.append("외국인·기관 순매도 상위(코스피): " + ", ".join(x.get("종목명", "") for x in fs if x.get("종목명")))
    except Exception:
        pass
    ctx = "\n".join(ctx_lines) or "(보조 수급 데이터 없음 — 검색 기반으로 작성)"

    _today = datetime.now().strftime("%Y년 %m월 %d일")
    prompt = f"""당신은 거시경제·환율·수급·정책을 두루 꿰는 한국 주식시장 칼럼니스트입니다. 반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
오늘은 {_today}입니다. 지금 즉시 구글 실시간 검색으로 최근 1~2주 한국·미국 증시와 거시 환경을 폭넓게 파악하세요: 미국 고용·물가 지표와 연준 금리경로, 달러/원 환율과 엔화 동향, 유가·미국채 금리, 외국인·기관 수급, 트럼프 행정부 정책(관세·제조업 리쇼어링·금리 압박)과 미국 중간선거, 반도체 수출·실적 사이클, 주도 테마와 소외 업종.

[참고 실데이터]
{ctx}

'지금 시장을 움직이는 진짜 동인이 무엇인가'를 다각도로 해부하는 칼럼을 작성하세요.

[가장 중요한 원칙 — 매번 다른 글이 나와야 함]
- 매번 똑같은 '패시브 ETF·알고리즘 쏠림·군집행동' 프레임을 기본값으로 반복하지 마세요. 그것은 오늘 검색으로 확인한 실제 주된 동인일 때만 쓰세요.
- 오늘 검색으로 확인한 '오늘자 핵심 동인' 1가지를 메인 앵글로 잡고, 아래 [관점 메뉴]에서 오늘 가장 적합한 보조 관점 2~3개를 골라 엮으세요. 날마다 메인 앵글과 조합이 달라져야 합니다.
- 추상적 일반론 금지. 구체적 수치(환율 레벨, 경상수지 규모, 순매수 금액, 지표 수치, 종목명)를 반드시 인용하세요.

[관점 메뉴 — 오늘 가장 설명력 있는 것들을 골라 깊게 파세요]
- 환율 구조: 달러/원 레벨과 방향. 경상수지 흑자에도 원화가 약세인 자본이동 메커니즘(외국인 리밸런싱 매도, 국민연금·서학개미 해외투자 유출, 수출 대기업의 달러 보유, 대미 투자 약속, 엔저 동조 등)을 데이터로.
- 글로벌 매크로: 미국 고용·물가, 연준 금리경로(인상/인하/동결 베팅), 유가, 미국채 금리, 달러인덱스가 한국 증시에 미치는 경로.
- 정책·정치: 트럼프 행정부의 관세·제조업 리쇼어링·금리 압박, 미국 중간선거 일정과 그 이후 시나리오, 한국 정책 변수.
- 수급 구조: 위 실데이터(외국인·기관 순매수/순매도)와 검색 수치를 근거로 자금이 어디로 쏠리고 빠지는지. 패시브·국민연금·개인 해외투자 흐름.
- 펀더멘털: 반도체 수출·실적 사이클, 업종별 이익 모멘텀. 지금 움직임이 실적 때문인지 심리 때문인지 냉정히 구분.
- 심리·행동: 센티먼트 쏠림, 공포·탐욕, '되는 놈만 되는' 양극화가 왜 나타나고 어떻게 전개되는지의 흐름.
- 구조적 아이디어·전망: 환율·수급 문제에 대한 구조적 대응(예: 삼성전자·하이닉스의 미국 ADR 상장 가능성 등)이나 향후 분기 시나리오.

[톤·깊이 — 신문 경제칼럼처럼]
- 좋은 시장 칼럼니스트의 목소리로 쓰세요: 차분하고 통찰력 있게, 현상을 '이야기'로 풀어주는 어조. 독자가 '아, 그래서 이렇게 움직였구나' 하고 무릎을 치게.
- 비판이 목적이 아니라 '이해'가 목적입니다. 위험과 모순도 다루되, 경고·훈계·공포 조장 톤이 아니라 균형 잡힌 관찰자의 시선으로. 좋은 점과 우려스러운 점을 함께 짚으세요.
- 단정·과장 금지. 모든 주장은 메커니즘·데이터로 뒷받침하고, 불확실한 것은 '~할 가능성', '지켜볼 대목' 식으로 열어두세요.
- 충분히 깊고 길게: 7~11개 단락. 각 논점마다 '왜 그런가'의 메커니즘과 구체적 수치·사례·종목을 들어 설명하세요. 표면적 요약 금지.

[마무리 — 칼럼의 맺음말]
- 이 흐름이 앞으로 어떻게 전개될 수 있는지, 무엇을 지켜봐야 하는지(쏠림 해소, 정책 변화, 금리 방향 전환 등) 차분히 짚으며 닫으세요.
- 훈계조의 '반드시 지켜야 할 원칙' 대신, 이 장을 바라보는 투자자에게 건네는 사려 깊은 통찰 2~3줄로 여운 있게 마무리하세요.

형식: 첫 줄은 제목(마크다운 기호 없이 한 줄, 칼럼 제목답게 함축적이고 품위 있게), 그 다음 줄부터 본문(마크다운 문단, 핵심은 **굵게**, 적당한 이모지)."""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.85,
                                max_output_tokens=4096, timeout_sec=95)
        text = _strip_hanja((getattr(response, "text", "") or "").strip())
        if not text:
            raise ValueError("empty_response")
        phys = text.splitlines()
        title, body_start = "", 0
        for i, line in enumerate(phys):
            if line.strip():
                title = line.strip().lstrip("#*>- ").strip()
                body_start = i + 1
                break
        body = "\n".join(phys[body_start:]).strip() or text
        return {
            "title": title or "오늘의 시장 해설",
            "commentary": body,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    except Exception as e:
        return {"error": _friendly_error(e), "title": "시장 해설 생성 실패",
                "commentary": "잠시 후 다시 시도해주세요."}


def _recent_issue_titles(days: int = 5) -> list:
    """최근 며칠간 생성한 시나리오 이슈 제목 목록 (스카우트 대조·반복 회피 공용)."""
    try:
        from db import list_daily_market_log_dates, load_daily_market_log
        seen = []
        for di in (list_daily_market_log_dates("scenarios", days) or [])[:days]:
            log = load_daily_market_log(di.get("log_date"), "scenarios") or {}
            for issue in (log.get("issues") or []):
                t = str(issue.get("title") or "").strip()
                if t and t not in seen:
                    seen.append(t)
        return seen
    except Exception as e:
        print(f"[recent issue titles] {e}")
        return []


def _recent_scenario_context(days: int = 4) -> str:
    """최근 며칠간 생성한 시나리오의 이슈 제목을 모아 '반복 회피' 지시문을 만든다.
    AI가 매일 백지에서 같은 상시 테마(반도체·연준·비트코인)로만 수렴하는 문제를 막기 위해,
    최근에 이미 다룬 이슈를 프롬프트에 주입해 '새로운 각도/전개'를 요구한다."""
    try:
        seen = _recent_issue_titles(days)
        if not seen:
            return ""
        joined = " / ".join(seen[:16])
        return (
            "\n【반복 회피 — 매우 중요】\n"
            f"최근 며칠간 이미 다룬 이슈 제목들: {joined}\n"
            "- 위와 '똑같은 이슈를 똑같은 각도로' 반복하지 마세요. 상시 테마(반도체·연준 금리·비트코인 등)를 "
            "다루더라도, 오늘 새로 나온 촉매·수치·일정·뉴스로 '전개가 달라진 지점'을 반드시 반영해 차별화하세요.\n"
            "- 가능하면 위 목록에 없는 새로운 이슈(신규 정책·실적·지정학 이벤트 등)를 최소 1개 발굴하세요.\n"
        )
    except Exception as e:
        print(f"[recent scenario ctx] {e}")
        return ""


def _generate_market_scenarios_legacy() -> dict:
    """[레거시 폴백] 단일 호출 방식 — 2단계 파이프라인(스카우트→딥다이브) 실패 시에만 사용."""
    prompt = (
        "당신은 월스트리트 20년 경력의 매크로 전략가이자 퀀트 트레이더입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.\n"
        "구글 검색으로 오늘 글로벌 금융시장(주식·암호화폐 포함)에 가장 큰 영향을 줄 수 있는\n"
        "주요 이슈를 최대 4개까지 파악하세요. 실제로 중요한 이슈만 포함하고, 억지로 채우지 마세요. 시장에서 실제로 유의미할 때만 비트코인·암호화폐 이슈를 포함하고, 매일 기계적으로 넣지는 마세요.\n"
        "이슈는 시장 파급력이 큰 순서대로 정렬하세요 (issue_no 1이 가장 중요).\n"
        "(예: 미·중 무역협상, 반도체, 전쟁·지정학, 연준 금리, 유가, 비트코인 법안/ETF, SpaceX 등)\n"
        + _recent_scenario_context() + _current_market_snapshot() +
        "\n각 이슈별로 2가지 시나리오(A: 낙관, B: 비관)를 작성하세요.\n"
        "PER/밸류에이션 관점을 반드시 포함하고, 단타전략과 장타전략을 구분해서 작성하세요.\n"
        "economic_analysis에는 '오늘 새로 확인된 촉매·수치·일정'을 최소 1개 구체적으로 담아, 어제와 다른 분석이 되게 하세요.\n\n"
        "⚠️ [종목 신뢰성 원칙 — 최우선 적용]\n"
        "rising_stocks, falling_stocks, theme_stocks에 포함하는 모든 종목은 구글 검색으로 반드시 검증하세요:\n"
        "① 국내 종목: 해당 6자리 코드가 실제 KRX(KOSPI/KOSDAQ) 상장 종목코드인지 확인\n"
        "② 미국 종목: 해당 심볼이 NYSE/NASDAQ에 실제 상장된 심볼인지 확인\n"
        "확인되지 않는 종목은 절대 포함하지 마세요. 거래정지·상장폐지 절차 중인 종목도 제외하세요.\n\n"
        "【종목 선정 규칙 — 개수보다 연결고리가 중요합니다】\n"
        "- ⛔ 칸을 채우지 마세요. 이 규칙이 다른 모든 종목 규칙보다 우선합니다.\n"
        "  falling_stocks는 **비워도 됩니다**. 이 이슈로 실제 실적·비용이 악화되는 종목이 뚜렷하지 않으면 빈 배열 []을 쓰세요.\n"
        "  '수혜 하나, 피해 하나' 식으로 균형을 맞추려고 억지 배정하는 것은 명백한 실패입니다.\n"
        "  실제 관측된 실패 사례: 중국 부동산 부양책 이슈에서 대우건설을 수혜, 현대건설을 피해로 나눠 배정한 적이 있습니다.\n"
        "  같은 정책의 같은 업종인데 한쪽만 피해로 몰아넣은 것으로, 이런 배정은 절대 하지 마세요.\n"
        "- rising_stocks는 2~3개면 충분합니다. 각 종목의 reason에는 **이 이슈가 그 회사의 매출·비용·수주·규제 중\n"
        "  무엇을 통해 영향을 주는지 구체적 경로**를 쓰세요. 경로를 한 문장으로 못 쓰겠으면 그 종목은 빼세요.\n"
        "  (나쁜 예: '반도체 대표주라 수혜' / 좋은 예: 'BOJ 엔화 강세 시 일본 경쟁사 대비 가격경쟁력 개선 → 수출 단가 방어')\n"
        "- ⛔ 서로 다른 이슈에 같은 대형주 묶음(삼성전자·현대차·LG화학 등)을 반복해서 넣지 마세요.\n"
        "  실제 관측된 실패 사례: '일본 BOJ 금리 정책'과 '미국 제조업 PMI'라는 완전히 다른 이슈에\n"
        "  삼성전자(수혜)·현대차(피해)·LG화학(테마)이라는 똑같은 구성이 나온 적이 있습니다.\n"
        "  파급 경로가 다르면 종목도 달라야 합니다. 이슈마다 그 이슈에 고유한 종목을 찾으세요.\n"
        "- 국내 종목 ticker는 KOSPI/KOSDAQ 6자리 숫자 코드(예: 삼성전자=005930, SK하이닉스=000660, 카카오=035720)를 사용하세요.\n"
        "- 미국 종목 ticker는 NYSE/NASDAQ 심볼(예: NVDA, TSLA, AAPL)을 사용하세요.\n"
        "- 불가피하게 불확실한 종목을 포함할 경우 reason 필드에 '⚠️ 코드 직접 확인 필요' 문구를 포함하세요.\n\n"
        "【추가 관련주 선정 규칙 — theme_stocks】\n"
        "theme_stocks는 rising_stocks(주로 대장주) 외에, 이 이슈로 수혜가 예상되는 '추가 종목' 섹션입니다.\n"
        "단타 급등주만 담지 말고 중장기 보유 관점의 종목도 함께 담아 균형을 맞추세요.\n"
        "핵심: 대형주(삼성전자·SK하이닉스·현대차 등 시총 10조↑)는 이미 rising_stocks에 있으므로 여기엔 절대 포함하지 마세요.\n"
        "✅ 구성 (총 2~4개, 국내 KOSPI/KOSDAQ만, 각 종목에 horizon 반드시 명시):\n"
        "   개수를 채우는 것보다 연결고리가 분명한 종목만 담는 것이 중요합니다. 2개만 확실하면 2개만 쓰세요.\n"
        "- 단타·스윙주 (1~2개, horizon='단타'): 이슈에 직접 연동되거나 과거 동일 이슈 때 시장 심리로 함께 급등한 이력이 있는 중소형주. 시총 1조 미만 코스닥 우선, 하루 5~15% 변동 가능. 역사적 패턴 근거 권장.\n"
        "- 중장기주 (1~2개, horizon='중장기'): 이 이슈의 구조적 수혜를 받을 중소형~중형 성장주·가치주. 단기 급등보다 실적 성장·펀더멘털 관점으로 선정. 시총 제한은 완화(중형 허용)하되 10조↑ 대형주는 제외.\n"
        "- ⚠️ rising_stocks·falling_stocks에 이미 있는 종목은 제외하세요.\n"
        "【확률(probability_pct) 산정 규칙 — 매우 중요, 반드시 준수】\n"
        "- 한 이슈의 A/B 두 시나리오는 상호 배타적이므로 확률 합이 정확히 100이 되게 하세요.\n"
        "- 근거가 실제로 한쪽에 기울 때만 확률을 벌리세요. 근거가 팽팽하면 50/50이나 55/45라고 정직하게 쓰는 것이 맞습니다 — 억지로 벌린 숫자는 틀린 숫자입니다.\n"
        "- 검색으로 확인한 근거(촉매 강도·수급·일정·과거 사례·정책 방향)의 우열을 반영해 5~95 범위에서 과감하고 세밀하게 책정하세요. 근거가 분명하면 82/18, 73/27처럼 벌리고, 정말 박빙일 때만 55/45.\n"
        "- 이슈마다 확률 분포가 달라야 합니다. 모든 이슈가 60/40으로 똑같이 나오면 잘못된 것입니다.\n"
        "- 확률은 실제 확신도만큼만 세밀하게 쓰세요. 70%면 70, 73%라고 볼 근거가 있으면 73 — 정밀해 보이려고 끝자리를 꾸미지 마세요(그 자릿수는 나중에 실제 적중률과 대조해 검증됩니다).\n"
        "- probability(높음/보통/낮음)는 pct와 일치시키세요(70+ 높음 / 40~69 보통 / 40미만 낮음).\n"
        "반드시 아래 JSON 형식으로만 응답하세요 (마크다운 백틱, 주석 절대 금지):\n\n"
        "{\n"
        '  "issues": [\n'
        "    {\n"
        '      "issue_no": 1,\n'
        '      "title": "이슈 제목",\n'
        '      "summary": "현황 요약 (1~2문장)",\n'
        '      "urgency": "긴급/보통/장기",\n'
        '      "category": "주식/암호화폐/매크로/지정학",\n'
        '      "scenarios": [\n'
        "        {\n"
        '          "label": "A",\n'
        '          "title": "시나리오 제목",\n'
        '          "probability_pct": 확률 정수(5~95, [확률 산정 규칙] 준수 — A+B=100),\n'
        '          "probability": "높음/보통/낮음 (pct와 일치)",\n'
        '          "market_direction": "강세/약세/혼조",\n'
        '          "trigger": "현실화 조건 (1문장)",\n'
        '          "economic_analysis": "경제적 영향 + PER/밸류에이션 관점 + 오늘 새로 확인된 촉매·수치·일정 1개 이상 (3~4문장, 어제와 차별화)",\n'
        '          "rising_stocks": [\n'
        '            {"name": "종목명", "ticker": "국내=6자리숫자코드/미국=심볼", "reason": "이유", "valuation_note": "PER 코멘트", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "현재 매수 관점 한 줄 요약", "expected_gain_pct": "호재/모멘텀 크기에 따른 합리적 단기 목표 상승률 (% 기호 없이, 예: 8.0)", "expected_loss_pct": "합리적 손절 기준율 (음수, 예: -3.0)"}\n'
        "          ],\n"
        '          "falling_stocks": [\n'
        '            {"name": "종목명", "ticker": "국내=6자리숫자코드/미국=심볼", "reason": "이유", "valuation_note": "PER 코멘트", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "현재 매수 관점 한 줄 요약", "expected_gain_pct": "기대 변동률 (% 기호 없이, 예: -12.0)", "expected_loss_pct": "손절 기준율 (예: 5.0)"}\n'
        "          ],\n"
        '          "theme_stocks": [\n'
        '            {"name": "종목명", "ticker": "KOSPI/KOSDAQ 6자리숫자코드", "horizon": "단타 또는 중장기", "type": "직접관련주 또는 간접테마주", "historical_pattern": "과거 유사 이슈 때 이 종목이 어떻게 움직였는지 (1문장, 중장기주는 생략 가능)", "reason": "이번에 수혜가 예상되는 이유 + 시총 규모 간략 언급", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "현재 매수 관점 한 줄 요약", "expected_gain_pct": "기대 상승률 (% 기호 없이, 단타는 단기·중장기는 보유기간 기준, 예: 12.0)", "expected_loss_pct": "손절 기준율 (음수, 예: -4.0)"}\n'
        "          ],\n"
        '          "short_strategy": "단타 전략: 진입 타이밍·청산 조건 (1~2문장)",\n'
        '          "long_strategy": "장타 전략: 포지션 방향·보유 기간 (1~2문장)"\n'
        "        }\n"
        "      ]\n"
        "    }\n"
        "  ]\n"
        "}"
    )
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.6, timeout_sec=220, max_output_tokens=16000, thinking=True)
        res = _parse_json_response(response)
        _fix_scenario_names(res)
        _diversify_probabilities(res)
        _override_targets(res)
        return res
    except Exception as e:
        return {"error": _friendly_error(e), "issues": []}


# ── 시나리오 2단계 파이프라인 (v3.114.0) ─────────────────────────────────────
# 문제: 단일 16k 호출은 ①상시 테마(연준·AI반도체·크립토)가 매일 슬롯 점유(반복)
#       ②최대 4개 한정 ③토큰이 넓고 얇게 발려 이슈당 디테일 부족.
# 해결: 스카우트(저비용 발굴·분류) → 신규/새국면만 이슈별 딥다이브(병렬) → 지속 이슈는
#       어제 로그에서 이월(재생성 0원, D+n 배지). 화면엔 6~8개, 이슈당 깊이 2~3배.

_SCENARIO_DEEP_MAX = 4      # 딥다이브(신규 생성) 이슈 수 상한 — 비용 상한선
_SCENARIO_CARRY_MAX = 4     # 이월(지속) 이슈 수 상한
_SCENARIO_CARRY_DAYS = 4    # 이월 최대 기간 — 이보다 오래된 지속 이슈는 자연 소멸

_MKT_SNAPSHOT_CACHE = {"t": 0.0, "text": ""}   # 30분 캐시 — 딥다이브 병렬 호출이 공유


def _current_market_snapshot() -> str:
    """현재 지수·환율·BTC 실측 레벨 프롬프트 블록 (best-effort, 30분 캐시).
    Gemini가 key_levels·경제분석에 학습 시점의 옛 수치(코스피 2,600pt 등)를 지어내는
    환각이 실측됨(2026-07-07, 실제 코스피 8,051pt) → 실측값을 그라운딩으로 주입."""
    import time as _time
    if _time.time() - _MKT_SNAPSHOT_CACHE["t"] < 1800 and _MKT_SNAPSHOT_CACHE["text"]:
        return _MKT_SNAPSHOT_CACHE["text"]
    parts = []
    try:
        import FinanceDataReader as fdr
        from datetime import datetime as _dt, timedelta as _td
        _start = (_dt.now() - _td(days=10)).strftime("%Y-%m-%d")
        for code, label, unit in [("KS11", "코스피", "pt"), ("KQ11", "코스닥", "pt"),
                                  ("US500", "S&P500", "pt"), ("USD/KRW", "원달러 환율", "원")]:
            try:
                v = float(fdr.DataReader(code, _start)["Close"].dropna().iloc[-1])
                parts.append(f"{label} {v:,.0f}{unit}")
            except Exception:
                continue
    except Exception:
        pass
    try:
        import yfinance as yf
        import numpy as _np
        arr = _np.asarray(yf.download("BTC-USD", period="5d", progress=False, timeout=8)["Close"]).ravel()
        arr = arr[~_np.isnan(arr)]
        if len(arr):
            parts.append(f"비트코인 {float(arr[-1]):,.0f}달러")
    except Exception:
        pass
    if not parts:
        return ""
    from datetime import datetime as _dt2
    text = (
        f"\n【현재 시장 실측 레벨 — {_dt2.now().strftime('%Y-%m-%d')} 기준, 시스템이 직접 조회한 값】\n"
        f"{' / '.join(parts)}\n"
        "⚠️ 관전 레벨(key_levels)·경제분석의 모든 지수·가격 수치는 반드시 위 실측값을 기준으로 "
        "±몇 % 범위에서 제시하세요. 당신의 기억 속 과거 레벨(예: 코스피 2,600pt대, 비트코인 4만달러대)은 "
        "현재와 전혀 다르므로 절대 사용 금지 — 위 실측값과 동떨어진 수치는 오류로 간주됩니다.\n"
    )
    _MKT_SNAPSHOT_CACHE["t"] = _time.time()
    _MKT_SNAPSHOT_CACHE["text"] = text
    return text


_SCOUT_GROUNDING = {"last": {}}   # 스카우트 호출이 본 출처 — 반환 스키마(list)를 안 바꾸려고 따로 둔다


def _scout_market_issues(recent_titles: list) -> list:
    """1단계 스카우트 — 오늘의 이슈 후보를 넓게 발굴하고 최근 이슈와 대조해 분류.
    출력이 짧아 저비용(검색 포함, thinking 억제). 실패 시 예외 전파(호출부가 레거시 폴백)."""
    recent_block = ("\n".join(f"- {t}" for t in recent_titles[:20])) if recent_titles else "(없음)"
    prompt = (
        "당신은 월스트리트 20년 경력의 매크로 전략가입니다.\n"
        "반드시 모든 출력을 한국어(한글)로 작성하세요. 영문은 종목 티커·고유명사에만 허용. 한자 금지.\n"
        "구글 검색으로 오늘 글로벌 금융시장(주식·암호화폐·매크로·지정학·산업)에 영향을 줄 이슈 후보를 "
        "6~10개 넓게 발굴하세요. 파급력 큰 순서로 정렬(impact_rank 1이 최대).\n\n"
        "【최근 며칠간 이미 다룬 이슈 목록】\n"
        f"{recent_block}\n\n"
        "각 후보를 위 목록과 대조해 status를 분류하세요:\n"
        "- '신규': 위 목록에 없는 새 이슈 (오늘 새로 부상)\n"
        "- '새국면': 목록에 있지만 오늘 명확히 새로운 촉매·수치·전개가 확인됨 (carry_of에 목록의 원제목, new_catalyst에 무엇이 달라졌는지)\n"
        "- '지속': 목록에 있고 어제와 본질적으로 같은 상황 (carry_of에 원제목, new_catalyst에 오늘 한 줄 업데이트)\n"
        "⚠️ 연준·AI반도체·암호화폐 같은 상시 테마를 습관적으로 '새국면'이라 하지 마세요 — "
        "구체적 신규 촉매(발표·수치·일정·사건)를 한 개 이상 적을 수 있을 때만 새국면입니다.\n"
        "⚠️ '신규' 이슈를 최소 2개 이상 발굴하려 노력하세요 (정책·실적·수급·산업·국내 고유 이슈 등).\n\n"
        "아래 JSON 형식으로만 응답 (백틱·주석 금지):\n"
        '{"candidates": [{"title": "이슈 제목", "summary": "현황 한 줄", '
        '"category": "주식/암호화폐/매크로/지정학", "urgency": "긴급/보통/장기", '
        '"impact_rank": 1, "status": "신규/새국면/지속", "carry_of": "원제목(신규면 빈값)", '
        '"new_catalyst": "오늘 확인된 촉매·업데이트 한 줄"}]}'
    )
    # 12-23 실측: 2500토큰 상한에서 한국어 응답이 2,027자로 잘려 JSON 파손 → 하루치가 레거시로 떨어졌다.
    # 상한을 넉넉히 두고, 그래도 깨지면 '짧게·JSON만'으로 한 번 더(스카우트는 싼 호출).
    res = None
    for attempt in range(2):
        p = prompt if attempt == 0 else (
            prompt + "\n\n⚠️ 직전 응답이 잘리거나 JSON이 아니어서 폐기됐습니다. 각 필드를 한 문장 이내로 짧게, '{'로 시작하는 JSON만 출력하세요.")
        response = _call_llm(p, use_search=True, temperature=0.5,
                             timeout_sec=70, max_output_tokens=6000, thinking=False)
        try:
            res = _parse_json_response(response)
        except Exception as pe:
            res = None
            print(f"[scenario scout] {attempt + 1}차 파싱 실패: {pe}")
        if isinstance(res, dict) and res.get("candidates"):
            break
    cands = res.get("candidates") if isinstance(res, dict) else None
    if not isinstance(cands, list) or not cands:
        raise ValueError("스카우트 결과 비어있음")
    _SCOUT_GROUNDING["last"] = _grounding_sources(response)
    out = []
    for c in cands:
        if isinstance(c, dict) and str(c.get("title") or "").strip():
            out.append(c)
    out.sort(key=lambda c: int(c.get("impact_rank") or 99))
    return out


def _grounding_sources(response) -> dict:
    """[v3.208.0] Gemini 검색 그라운딩이 실제로 본 출처(검색어·웹 문서)를 꺼낸다.
    시나리오가 틀렸을 때 '재료가 틀렸나(뉴스를 놓쳤나) vs 해석이 틀렸나'를 가르려면
    AI가 무엇을 보고 판단했는지가 남아 있어야 한다. OpenAI 폴백 응답엔 없으므로 빈 dict."""
    out = {"queries": [], "web": []}
    try:
        # _call_llm은 LLMResponse로 감싸 돌려준다 — Gemini 원본은 raw_response 안에 있다(v3.208.1)
        response = getattr(response, "raw_response", None) or response
        cand = (getattr(response, "candidates", None) or [None])[0]
        gm = getattr(cand, "grounding_metadata", None) if cand is not None else None
        if not gm:
            return out
        out["queries"] = [str(q) for q in (getattr(gm, "web_search_queries", None) or [])][:10]
        for ch in (getattr(gm, "grounding_chunks", None) or [])[:15]:
            web = getattr(ch, "web", None)
            if web is not None:
                out["web"].append({"title": str(getattr(web, "title", "") or ""),
                                   "uri": str(getattr(web, "uri", "") or "")})
    except Exception:
        pass
    return out


def _rss_items(query: str, limit: int) -> list:
    import re
    import urllib.parse
    import xml.etree.ElementTree as ET
    import requests
    ko = bool(re.search(r"[가-힣]", query))
    loc = "hl=ko&gl=KR&ceid=KR:ko" if ko else "hl=en-US&gl=US&ceid=US:en"
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&{loc}"
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4)
    if resp.status_code != 200:
        return []
    out = []
    for item in ET.fromstring(resp.content).findall(".//item")[:limit]:
        g = lambda tag: (item.findtext(tag) or "").strip()
        out.append({"title": g("title"), "link": g("link"), "published": g("pubDate"),
                    "source": g("source"), "query": query})
    return out


_NEWS_STOPWORDS = {"및", "가능성", "분석", "동향", "전망", "영향", "우려", "관련", "이슈", "본격화", "심화", "가속화"}


def _news_snapshot(title: str, grounding: dict | None = None, limit: int = 5) -> list:
    """[v3.208.0] 이슈마다 생성 시점의 뉴스 헤드라인을 떠 둔다 (구글 뉴스 RSS·무료).
    그라운딩 출처는 도메인·리다이렉트 링크만 주는 경우가 많아, 사람이 나중에 읽을 수 있는
    헤드라인·보도 시각·언론사를 따로 남긴다. 생성 시점의 스냅샷이라 사후에 끼워 맞출 수 없다.
    검색 순서: ① 제목 앞 핵심어 3개(최근 3일) ② AI가 실제로 던진 검색어(최근 3일, 영문이면 미국판).
    긴 제목을 통째로 넣으면 0건이거나 몇 년 전 기사가 나온다(실측 10-19: '미국 부채한도 협상
    재점화 및 셧다운 가능성' → 2023·2025년 기사). 결과가 0건이면 그 자체가 기록할 신호다."""
    import re
    words = [w for w in re.split(r"[\s,·/:()\[\]]+", title or "") if w and w not in _NEWS_STOPWORDS]
    queries = []
    if words:
        queries.append(" ".join(words[:3]) + " when:3d")
    for q in ((grounding or {}).get("queries") or [])[:3]:
        queries.append(f"{q} when:3d")
    out, seen = [], set()
    for q in queries:
        if len(out) >= limit:
            break
        try:
            for it in _rss_items(q, limit):
                if it["title"] not in seen:
                    seen.add(it["title"])
                    out.append(it)
        except Exception as e:
            print(f"[news snapshot] '{q[:30]}' 실패: {e}")
    return out[:limit]


def _deep_dive_issue(stub: dict) -> dict:
    """2단계 딥다이브 — 이슈 1개에 토큰을 온전히 써서 깊게 생성.
    기존 이슈 스키마 유지 + deep_analysis(관전 레벨·일정)·checkpoints 확장."""
    title = str(stub.get("title") or "").strip()
    catalyst = str(stub.get("new_catalyst") or "").strip()
    prompt = (
        "당신은 월스트리트 20년 경력의 매크로 전략가이자 퀀트 트레이더입니다.\n"
        "반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장 금지 — 영문은 종목 티커·고유명사에만 허용. 한자(漢字) 절대 금지.\n"
        f"오늘의 분석 대상 이슈(단 하나): [{title}]\n"
        + (f"오늘 확인된 촉매: {catalyst}\n" if catalyst else "")
        + _current_market_snapshot() +
        "구글 검색으로 이 이슈 하나만 깊게 파고들어 A(낙관)/B(비관) 시나리오를 작성하세요.\n"
        "이슈 하나에 집중하는 만큼, 표면적 요약이 아니라 '수치·일정·레벨·과거 사례'가 박힌 구체적 분석이어야 합니다.\n\n"
        "⚠️ [종목 신뢰성 원칙 — 최우선 적용]\n"
        "rising_stocks, falling_stocks, theme_stocks의 모든 종목은 구글 검색으로 반드시 검증:\n"
        "① 국내: 6자리 코드가 실제 KRX(KOSPI/KOSDAQ) 상장 코드인지 ② 미국: NYSE/NASDAQ 실존 심볼인지.\n"
        "확인 안 되는 종목·거래정지·상폐 절차 종목 절대 금지.\n\n"
        "【종목 선정 규칙 — 개수보다 연결고리】\n"
        "- ⛔ 칸을 채우지 마세요. falling_stocks는 **비워도 됩니다**(빈 배열 []). 실제로 실적·비용이 악화되는\n"
        "  종목이 뚜렷하지 않은데 '수혜 하나 피해 하나'로 균형 맞추려 억지 배정하는 것은 실패입니다.\n"
        "  (실패 사례: 중국 부동산 부양책에서 대우건설=수혜, 현대건설=피해로 나눈 배정 — 같은 정책·같은 업종인데 임의로 갈랐음)\n"
        "- rising_stocks 2~3개. reason에는 이 이슈가 그 회사의 매출·비용·수주·규제 중 무엇을 통해 영향을 주는지\n"
        "  구체적 경로를 쓰세요. 경로를 한 문장으로 못 쓰면 그 종목은 빼세요.\n"
        "- ⛔ 서로 다른 이슈에 같은 대형주 묶음(삼성전자·현대차·LG화학 등)을 반복 배치 금지.\n"
        "  (실패 사례: 'BOJ 금리'와 '미국 제조업 PMI'에 삼성전자·현대차·LG화학이 똑같은 역할로 나왔음)\n"
        "- 국내 ticker=6자리 숫자(예: 005930), 미국 ticker=심볼(예: NVDA).\n"
        "- ⛔ 유럽·일본·중국 등 제3국 거래소 종목(BMW, LVMH, 토요타 등) 금지 — KRX·NYSE·NASDAQ 상장 종목만. 해외 이슈라도 그 이슈에 연동되는 국내·미국 종목으로 표현하세요.\n"
        "【theme_stocks 규칙】 rising/falling에 없는 '추가 수혜주' 2~4개(확실한 것만, 부족하면 적게), 국내만, 대형주(시총 10조↑) 금지.\n"
        "- 단타·스윙(1~2개, horizon='단타'): 시총 1조 미만 코스닥 우선, 과거 동일 이슈 때 동반 급등 이력 근거.\n"
        "- 중장기(2~3개, horizon='중장기'): 구조적 수혜 성장주·가치주, 실적 관점.\n"
        "【연관 구조(linkages) 규칙 — v3.150.0 신규】\n"
        "- 이 이슈에 등장한 종목들이 왜 한 묶음인지를 종목↔종목 관계로 쓰세요. 이슈→종목 관계는 \n"
        "  이미 reason에 있으니 반복하지 말고, 종목 사이의 전달 경로만 쓰세요.\n"
        "- 3~5개. 억지로 채우지 말 것 — 전달 경로를 한 문장으로 못 쓰면 빼세요(빈 배열 허용).\n"
        "- mechanism에는 A가 움직이면 B가 왜 따라오는가를 매출·수주·재고·판가·수급 중 무엇을 통해 \n"
        "  전달되는지로 쓰세요. '같은 테마라서'는 근거가 아닙니다.\n"
        "- lag는 실제 관측되는 시차입니다: 동시 / 1~2일 / 주 단위 / 분기 단위. 장비 수주에서 \n"
        "  기판 발주로 가는 건 분기 단위지 당일이 아닙니다. 모르면 불명이라고 쓰세요.\n"
        "- 대체재·경쟁 관계처럼 방향이 반대인 것(A가 오르면 B가 눌림)도 그대로 쓰세요.\n"
        "- from/to에는 위 rising/falling/theme_stocks에 실제로 넣은 종목명을 그대로 쓰세요. \n"
        "  '후공정 장비 기업'같은 업종 일반명은 그 이슈에 해당 종목을 넣지 않았을 때만 허용합니다 — \n"
        "  일반명으로 쓰면 어느 종목을 봐야 하는지 알 수 없어 쓸모가 없습니다.\n"
        "【행위자 연쇄(actor_chain) 규칙 — v3.234.0 신규】\n"
        "- 이 이슈 때문에 어떤 주체(정부·연기금·외국인·기관·개인·기업·중앙은행 등)가 무엇에 묶이거나\n"
        "  무엇을 노리게 되고, 그 결과 다른 주체가 어떻게 움직이는지를 2~4단계로 쓰세요.\n"
        "  예: 정치 일정 때문에 연기금 리밸런싱 중단 → 연기금의 국내주식 비중 초과가 해소되지 못한 채 노출\n"
        "  → 외국인이 받쳐줄 매수 주체가 없다고 보고 먼저 순매도.\n"
        "- 각 단계의 bind에는 강제(규제·의무·한도·만기)나 유인(차익·평가·선거) 중 무엇 때문인지를 쓰세요.\n"
        "  '투자심리 악화'처럼 누가 왜 움직이는지 없는 단계는 금지.\n"
        "- check는 실제 수급 데이터로 맞았는지 확인할 단 하나의 예측입니다:\n"
        "  who=외국인/기관/개인, target=코스피·코스닥 또는 국내 종목명, ticker=KOSPI·KOSDAQ 또는 6자리 코드,\n"
        "  direction=순매수/순매도, within_days=1~10 영업일.\n"
        "- ⛔ 뚜렷한 연쇄가 없으면 actor_chain은 null. 대부분의 이슈는 null이 정상입니다. 억지로 만든 연쇄는 채점에서 드러납니다.\n"
        "【확률 규칙】 A+B=100. 근거가 한쪽에 기울면 과감하게 벌리고(예: 78/22, 27/73), 팽팽하면 50/50이라고 "
        "정직하게 쓰세요. 억지로 벌린 숫자는 실제 적중률과 대조해 검증되므로 무의미합니다.\n"
        "- 이슈마다 확률 분포가 달라야 합니다. 모든 이슈가 60/40·65/35처럼 똑같이 나오면 잘못된 것입니다.\n- 확률은 실제 확신도만큼만 세밀하게 쓰세요. 70%면 70, 73%라고 볼 근거가 있으면 73입니다. 5의 배수로 반올림하지 마세요 — 근거가 그만큼 정밀하지 않다면 그건 확신도가 낮다는 뜻이지 숫자를 둥글게 만들 이유가 아닙니다.\n\n"
        "반드시 아래 JSON 형식으로만 응답 (백틱·주석 금지):\n"
        "{\n"
        f'  "title": "{title}",\n'
        '  "summary": "현황 요약 (2문장, 오늘 확인된 수치·사실 포함)",\n'
        '  "urgency": "긴급/보통/장기",\n'
        '  "category": "주식/암호화폐/매크로/지정학",\n'
        '  "deep_analysis": {\n'
        '    "background": "이 이슈의 구조적 배경과 이해관계 (2~3문장 — 왜 지금 중요한가)",\n'
        '    "key_levels": [{"name": "관전 지표/가격 (예: 코스피, 환율, BTC, 미10년물)", "level": "구체적 수치·레벨", "meaning": "돌파/이탈 시 의미 한 줄"}],\n'
        '    "watch_calendar": [{"date": "MM-DD", "event": "향후 1~2주 내 관련 일정·발표", "why": "왜 중요한지 한 줄"}],\n'
        '    "linkages": [{"from": "먼저 움직이는 종목/섹터", "to": "따라 움직이는 종목", "relation": "밸류체인 상류→하류/대체재/경쟁/전방수요/수급전이", "mechanism": "무엇을 통해 전달되는지 1문장 (매출·수주·재고·판가·수급)", "direction": "동행 또는 역행", "lag": "동시/1~2일/주 단위/분기 단위/불명"}],\n'
        '    "actor_chain": {"steps": [{"actor": "주체", "bind": "무엇에 묶이거나 무엇을 노리는가", "action": "그래서 하는 행동"}], "check": {"who": "외국인/기관/개인", "target": "코스피/코스닥 또는 종목명", "ticker": "KOSPI/KOSDAQ 또는 6자리", "direction": "순매수/순매도", "within_days": 5}} 또는 null\n'
        "  },\n"
        '  "scenarios": [\n'
        "    {\n"
        '      "label": "A",\n'
        '      "title": "시나리오 제목",\n'
        '      "probability_pct": 확률 정수(5~95, 확률 규칙 엄수),\n'
        '      "probability": "높음/보통/낮음 (pct와 일치: 70+높음/40~69보통/40미만낮음)",\n'
        '      "market_direction": "강세/약세/혼조",\n'
        '      "trigger": "현실화 조건 (1문장)",\n'
        '      "checkpoints": ["이 시나리오로 가고 있는지 판정할 관찰 신호 2~3개 (수치·날짜 포함)"],\n'
        '      "economic_analysis": "경제적 영향 + PER/밸류에이션 + 오늘 확인된 촉매·수치·일정 (4~6문장, 깊게)",\n'
        '      "rising_stocks": [{"name": "종목명", "ticker": "국내=6자리/미국=심볼", "reason": "이유 (이슈와의 연결고리 구체적으로)", "valuation_note": "PER 코멘트", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "현재 매수 관점 한 줄", "expected_gain_pct": "단기 목표 상승률 (예: 8.0)", "expected_loss_pct": "손절 기준율 (예: -3.0)"}],\n'
        '      "falling_stocks": [{"name": "종목명", "ticker": "코드", "reason": "이유", "valuation_note": "PER 코멘트", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "한 줄", "expected_gain_pct": "기대 변동률 (예: -12.0)", "expected_loss_pct": "손절 기준율 (예: 5.0)"}],\n'
        '      "theme_stocks": [{"name": "종목명", "ticker": "6자리코드", "horizon": "단타 또는 중장기", "type": "직접관련주 또는 간접테마주", "historical_pattern": "과거 유사 이슈 때 움직임 (1문장)", "reason": "수혜 이유 + 시총 규모", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "한 줄", "expected_gain_pct": "기대 상승률 (예: 12.0)", "expected_loss_pct": "손절 기준율 (예: -4.0)"}],\n'
        '      "short_strategy": "단타 전략: 진입 타이밍·청산 조건 (2문장, 구체적 가격/조건)",\n'
        '      "long_strategy": "장타 전략: 포지션 방향·보유 기간·리밸런싱 조건 (2문장)"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "scenarios에는 A와 B 두 개를 모두 포함하세요."
    )
    # 검색 그라운딩과 JSON mime는 동시 사용 불가 → 산문으로 응답하는 경우가 간헐 발생.
    # 파싱 실패 시 'JSON만' 리마인더를 붙여 1회 재시도 (실측: 중국 지표 이슈가 마크다운 산문으로 탈락).
    issue = None
    for attempt in range(2):
        p = prompt if attempt == 0 else (
            prompt + "\n\n⚠️ 직전 응답이 JSON이 아니어서 폐기됐습니다. 설명·마크다운 없이 '{'로 시작하는 JSON 객체만 출력하세요.")
        try:
            response = _call_llm(p, use_search=True, temperature=0.6 if attempt == 0 else 0.4,
                                    timeout_sec=180, max_output_tokens=10000, thinking=True)
            parsed = _parse_json_response(response)
            if isinstance(parsed, dict) and parsed.get("scenarios"):
                issue = parsed
                issue["grounding"] = _grounding_sources(response)
                break
        except Exception as e:
            if attempt == 1:
                raise
            print(f"[scenario deep retry] '{title}' 1차 실패: {e}")
    if not issue:
        raise ValueError(f"딥다이브 결과 불량: {title}")
    issue["title"] = issue.get("title") or title
    issue["scout_status"] = stub.get("status") or "신규"
    return issue


def _carry_over_issues(scout_carries: list) -> list:
    """지속 이슈 이월 — 최근 로그에서 원본 이슈를 찾아 재생성 없이 재사용(비용 0).
    D+n 계산용 first_seen 유지, _SCENARIO_CARRY_DAYS 초과분은 자연 소멸."""
    from db import list_daily_market_log_dates, load_daily_market_log
    from datetime import datetime as _dt
    # 최근 로그들에서 제목 → (이슈, 로그날짜) 매핑 (가장 최신 버전 우선)
    title_map = {}
    try:
        for di in (list_daily_market_log_dates("scenarios", 6) or [])[:6]:
            d = di.get("log_date")
            log = load_daily_market_log(d, "scenarios") or {}
            for issue in (log.get("issues") or []):
                t = str(issue.get("title") or "").strip()
                if t and t not in title_map:
                    title_map[t] = (issue, d)
    except Exception as e:
        print(f"[scenario carry] 로그 로드 실패: {e}")
        return []
    today = _dt.now().date()
    out = []
    for stub in scout_carries:
        src_title = str(stub.get("carry_of") or stub.get("title") or "").strip()
        hit = title_map.get(src_title)
        if not hit:   # 완전 일치 실패 시 부분 일치 폴백
            for t, v in title_map.items():
                if src_title and (src_title in t or t in src_title):
                    hit = v
                    break
        if not hit:
            continue
        issue, log_date = hit
        issue = dict(issue)   # 원본 로그 오염 방지
        first_seen = str(issue.get("first_seen") or log_date or "")[:10]
        try:
            days = (today - _dt.strptime(first_seen, "%Y-%m-%d").date()).days
        except Exception:
            days = 1
        if days > _SCENARIO_CARRY_DAYS:
            continue   # 너무 오래된 지속 이슈는 소멸 (재부상하면 스카우트가 신규/새국면으로 올림)
        issue["carried"] = True
        issue["first_seen"] = first_seen
        issue["carried_days"] = max(1, days)
        issue["update_note"] = str(stub.get("new_catalyst") or "").strip()
        out.append(issue)
        if len(out) >= _SCENARIO_CARRY_MAX:
            break
    return out


def generate_market_scenarios() -> dict:
    """오늘의 주요 이슈별 시나리오 — 2단계 파이프라인(스카우트→이슈별 병렬 딥다이브+이월).
    실패 시 레거시 단일 호출로 폴백. 반환 스키마는 기존과 동일({"issues": [...]}) + 확장 필드."""
    import concurrent.futures as _fut
    from datetime import datetime as _dt
    try:
        recent = _recent_issue_titles(5)
        cands = _scout_market_issues(recent)

        new_stubs = [c for c in cands if str(c.get("status") or "") in ("신규", "새국면")][:_SCENARIO_DEEP_MAX]
        carry_stubs = [c for c in cands if str(c.get("status") or "") == "지속"]
        if not new_stubs:   # 전부 지속이면 최상위 1개는 새국면 취급해 갱신 (전량 이월 방지)
            if cands:
                new_stubs = [cands[0]]
                carry_stubs = [c for c in carry_stubs if c is not cands[0]]

        # 딥다이브 병렬 실행 (이슈당 별도 호출 — 깊이 확보, 총 소요는 max(개별))
        deep_issues = []
        with _fut.ThreadPoolExecutor(max_workers=_SCENARIO_DEEP_MAX) as ex:
            futs = {ex.submit(_deep_dive_issue, s): s for s in new_stubs}
            for f in _fut.as_completed(futs):
                try:
                    deep_issues.append(f.result())
                except Exception as de:
                    print(f"[scenario deep] '{futs[f].get('title')}' 실패: {de}")
        if not deep_issues:
            raise ValueError("딥다이브 전멸")

        # 스카우트 순위 순서 유지
        order = {str(s.get("title")): i for i, s in enumerate(new_stubs)}
        deep_issues.sort(key=lambda i: order.get(str(i.get("title")), 99))
        today_str = _dt.now().strftime("%Y-%m-%d")
        for it in deep_issues:
            it.setdefault("first_seen", today_str)
        try:   # 행위자 연쇄 예측 기록 [v3.234.0] — 새로 딥다이브한 이슈만(이월분은 같은 예측의 중복)
            import actor_chains as _ac
            _n = _ac.record(deep_issues)
            if _n:
                print(f"[actor chain] {_n}건 기록")
        except Exception as ae:
            print(f"[actor chain] 기록 실패: {ae}")

        carried = _carry_over_issues(carry_stubs)
        issues = (deep_issues + carried)[:_SCENARIO_DEEP_MAX + _SCENARIO_CARRY_MAX]
        for n, it in enumerate(issues, 1):
            it["issue_no"] = n

        # 재료 스냅샷 [v3.208.0] — 이슈마다 생성 시점의 뉴스 헤드라인을 떠 둔다(이월 이슈 포함,
        # 그날 시장이 그 이슈를 어떻게 보도했는지가 달라지므로). 실패해도 시나리오는 그대로 낸다.
        _now_s = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with _fut.ThreadPoolExecutor(max_workers=6) as ex:
                snaps = list(ex.map(lambda it: _news_snapshot(str(it.get("title") or ""),
                                                              it.get("grounding")), issues))
            for it, sn in zip(issues, snaps):
                it["news_snapshot"] = {"fetched_at": _now_s, "items": sn}
        except Exception as se:
            print(f"[news snapshot] 실패: {se}")

        res = {"issues": issues, "pipeline": "scout_deep_v2",
               "scout_grounding": _SCOUT_GROUNDING.get("last") or {},
               "generated_at": _now_s}
        _fix_scenario_names(res)
        _diversify_probabilities(res)
        _override_targets(res)   # 이월 이슈도 현재가 기준 타점 재계산
        return res
    except Exception as e:
        print(f"[scenario pipeline] 2단계 실패 → 레거시 폴백: {e}")
        return _generate_market_scenarios_legacy()


@st.cache_data(ttl=300)
def analyze_custom_issue(keyword: str) -> dict:
    """사용자 지정 이슈 키워드에 대한 A/B 시나리오 분석 + Python Override."""
    prompt = (
        f"당신은 월스트리트 20년 경력의 매크로 전략가이자 퀀트 트레이더입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.\n"
        f"사용자가 지정한 이슈 키워드: [{keyword}]\n"
        + _current_market_snapshot() +
        "\n구글 검색으로 이 이슈의 최신 현황을 파악한 후, A(낙관)·B(비관) 두 가지 시나리오를 작성하세요.\n\n"
        "⚠️ [종목 신뢰성 원칙 — 최우선 적용]\n"
        "모든 종목은 구글 검색으로 반드시 검증하세요:\n"
        "- 국내 ticker: KOSPI/KOSDAQ 6자리 숫자 코드 (예: 005930)\n"
        "- 미국 ticker: NYSE/NASDAQ 심볼 (예: NVDA)\n"
        "검증 안 된 종목 절대 금지. 거래정지·폐지 종목도 제외.\n\n"
        "【종목 선정 — 개수보다 연결고리】\n"
        "- ⛔ 칸 채우기 금지. falling_stocks는 비워도 됩니다(빈 배열 []). 실제로 악화되는 종목이 뚜렷하지 않은데\n"
        "  '수혜 하나 피해 하나'로 균형 맞추려 억지 배정하지 마세요.\n"
        "- rising_stocks 2~3개. reason에 이 이슈가 매출·비용·수주·규제 중 무엇을 통해 영향을 주는지 경로를 쓰세요.\n"
        "  경로를 못 쓰면 그 종목은 빼세요. 서로 다른 이슈에 같은 대형주 묶음을 반복 배치하지 마세요.\n"
        "theme_stocks는 단타·스윙에 유리한 국내 중소형주(시총 1조 미만 코스닥 우선) 2~3개(확실한 것만).\n"
        "rising_stocks·falling_stocks에 이미 있는 종목, 시총 10조↑ 대형주는 제외.\n\n"
        "【연관 구조(linkages)】 위 종목들이 왜 한 묶음인지를 종목↔종목 관계로 3~5개 쓰세요. \n"
        "이슈→종목 관계는 reason에 이미 있으니 반복하지 말고, A가 움직이면 B가 왜 따라오는지의 \n"
        "전달 경로(매출·수주·재고·판가·수급)와 시차만 쓰세요. '같은 테마라서'는 근거가 아닙니다. \n"
        "대체재·경쟁처럼 역행하는 관계도 그대로 쓰고, 경로를 한 문장으로 못 쓰면 빼세요(빈 배열 허용). \n"
        "from/to에는 위에 실제로 넣은 종목명을 그대로 쓰세요 — 업종 일반명은 그 종목을 넣지 않았을 때만.\n\n"
        "【확률(probability_pct) 산정 규칙】 A/B 확률 합=100. 근거 우열이 분명하면 과감하게 벌리고(예: 78/22, 27/73), "
        "근거가 팽팽하면 50/50·55/45라고 정직하게 쓰세요. 억지로 벌린 숫자는 무의미합니다 — "
        "이 수치는 나중에 실제 적중률과 대조해 검증됩니다.\n"
        "- 이슈마다 확률 분포가 달라야 합니다. 모든 이슈가 60/40·65/35처럼 똑같이 나오면 잘못된 것입니다.\n- 확률은 실제 확신도만큼만 세밀하게 쓰세요. 70%면 70, 73%라고 볼 근거가 있으면 73입니다. 5의 배수로 반올림하지 마세요 — 근거가 그만큼 정밀하지 않다면 그건 확신도가 낮다는 뜻이지 숫자를 둥글게 만들 이유가 아닙니다.\n\n"
        "반드시 아래 JSON 형식으로만 응답 (백틱·주석 절대 금지):\n\n"
        "{\n"
        '  "title": "이슈 제목",\n'
        '  "summary": "현황 요약 (1~2문장)",\n'
        '  "linkages": [{"from": "먼저 움직이는 종목/섹터", "to": "따라 움직이는 종목", "relation": "밸류체인 상류→하류/대체재/경쟁/전방수요/수급전이", "mechanism": "무엇을 통해 전달되는지 1문장", "direction": "동행 또는 역행", "lag": "동시/1~2일/주 단위/분기 단위/불명"}],\n'
        '  "scenarios": [\n'
        "    {\n"
        '      "label": "A",\n'
        '      "title": "시나리오 제목",\n'
        '      "probability_pct": 확률 정수(5~95, [확률 규칙] 준수),\n'
        '      "market_direction": "강세/약세/혼조",\n'
        '      "trigger": "현실화 조건 (1문장)",\n'
        '      "economic_analysis": "경제적 영향, PER·금리·수급 포함 (2~3문장)",\n'
        '      "rising_stocks": [\n'
        '        {"name": "종목명", "ticker": "코드", "reason": "이유", "valuation_note": "PER 코멘트", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "현재 매수 관점 한 줄"}\n'
        "      ],\n"
        '      "falling_stocks": [\n'
        '        {"name": "종목명", "ticker": "코드", "reason": "이유", "valuation_note": "", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "한 줄"}\n'
        "      ],\n"
        '      "theme_stocks": [\n'
        '        {"name": "종목명", "ticker": "6자리코드", "type": "직접관련주 또는 간접테마주", "historical_pattern": "과거 유사 이슈 때 움직임 (1문장)", "reason": "이번 연동 이유", "signal": "매우 강력 추천/추천/중간추천/비추천/매우 비추천", "signal_reason": "한 줄"}\n'
        "      ],\n"
        '      "short_strategy": "단타 전략: 진입 타이밍·청산 조건 (1~2문장)",\n'
        '      "long_strategy": "장타 전략: 포지션 방향·보유 기간 (1~2문장)"\n'
        "    },\n"
        "    {\n"
        '      "label": "B",\n'
        '      "title": "시나리오 제목",\n'
        '      "probability_pct": (100 - A의 probability_pct),\n'
        '      "market_direction": "강세/약세/혼조",\n'
        '      "trigger": "현실화 조건 (1문장)",\n'
        '      "economic_analysis": "경제적 영향 (2~3문장)",\n'
        '      "rising_stocks": [],\n'
        '      "falling_stocks": [],\n'
        '      "theme_stocks": [],\n'
        '      "short_strategy": "단타 전략",\n'
        '      "long_strategy": "장타 전략"\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.6, timeout_sec=220, max_output_tokens=16000, thinking=True)
        res = _parse_json_response(response)

        _fix_scenario_names(res)
        _diversify_probabilities(res)
        _override_targets(res)
        return res
    except Exception as e:
        return {"error": _friendly_error(e), "title": keyword, "scenarios": []}


def expand_mindmap_keywords(topic: str, context: str = "") -> dict:
    """[마인드맵 탐색] 주제 하나에 대한 연관 세부 키워드 5~7개를 가볍게 생성.
    구글 검색 미사용 + thinking=0 + 짧은 출력 → 거의 무과금. 시나리오 '본생성' 전의
    탐색(노드 펼치기) 단계 전용. 시나리오 생성 자체는 analyze_custom_issue가 담당한다."""
    ctx_line = f"지금까지 파고든 경로(상위 맥락): {context}\n" if context else ""
    prompt = (
        "당신은 한국 주식시장에 정통한 매크로 전략가입니다.\n"
        "반드시 모든 출력을 한국어(한글)로 작성하세요. 영문은 종목 티커에만 허용하고, 한자(漢字)는 금지합니다.\n"
        f"{ctx_line}"
        f"핵심 주제: [{topic}]\n\n"
        "이 주제에서 '한 단계 더 구체적으로' 파고들 수 있는 연관 세부 키워드 5~7개를 제시하세요.\n"
        "- 투자/시장 관점에서 의미 있는 하위 갈래여야 합니다(세부 테마, 수혜·피해 축, 정책·금리·환율·수급 변수, 관련 산업 등).\n"
        "- label은 12자 이내의 짧은 명사구(마인드맵 노드에 표시됨). desc는 한 줄로 왜 이 갈래로 갈라지는지.\n"
        "- 상위 주제와 단순 동어반복 금지. 키워드끼리도 서로 겹치지 않게 서로 다른 각도로.\n\n"
        "아래 JSON 형식으로만 응답하세요 (백틱·주석 절대 금지):\n"
        '{"keywords": [{"label": "짧은키워드", "desc": "한 줄 설명"}]}'
    )
    try:
        response = _call_llm(
            prompt, use_search=False, temperature=0.85,
            response_mime_type="application/json",
            timeout_sec=40, max_output_tokens=1200, thinking=False,
        )
        res = _parse_json_response(response)
        kws = res.get("keywords") if isinstance(res, dict) else None
        out = []
        seen = set()
        if isinstance(kws, list):
            for k in kws:
                if isinstance(k, dict):
                    label = str(k.get("label") or "").strip()
                    desc = str(k.get("desc") or "").strip()
                elif isinstance(k, str):
                    label, desc = k.strip(), ""
                else:
                    continue
                if label and label not in seen:
                    seen.add(label)
                    out.append({"label": label[:24], "desc": desc[:80]})
        return {"topic": topic, "keywords": out[:7]}
    except Exception as e:
        return {"topic": topic, "keywords": [], "error": _friendly_error(e)}


def generate_scenario_detail(issue_title: str, scenario_title: str, economic_analysis: str,
                              rising: list, falling: list) -> dict:
    """특정 시나리오의 상세 심층 분석을 생성합니다."""
    import re
    
    # ── [RAG] 이슈에 맞는 최신 뉴스 팩트 동적 수집 ───────────────────────────
    # 시나리오 타이틀에서 수식어(예: "시나리오 A: ") 제거
    sc_clean = re.sub(r'^시나리오\s+[A-Z]:\s*', '', scenario_title)
    search_query = f"{issue_title} {sc_clean}"
    # 특수문자 제거 및 공백 정규화
    search_query = re.sub(r'[\[\](){}:,.]', ' ', search_query)
    # 단어 조인 (너무 길지 않게 최대 3단어로 쿼리 구성)
    keywords = [w for w in search_query.split() if len(w) >= 2]
    final_query = " ".join(keywords[:3])
    
    # 구글 뉴스 RSS 기반으로 4개 수집
    news_txt = _fetch_target_news(final_query, limit=4)
    if not news_txt or "조회되지 않았습니다" in news_txt:
        # Fallback: 개별 키워드가 너무 길어 조회가 안 되었을 때를 대비해 이슈 타이틀 단독으로 재조회
        fallback_query = " ".join([w for w in re.sub(r'[\[\](){}:,.]', ' ', issue_title).split() if len(w) >= 2][:2])
        news_txt = _fetch_target_news(fallback_query, limit=3)
        
    rising_txt = ", ".join(f"{s.get('name','?')}({s.get('ticker','?')})" for s in rising)
    falling_txt = ", ".join(f"{s.get('name','?')}({s.get('ticker','?')})" for s in falling)
    
    prompt = (
        f"당신은 월스트리트 20년 경력의 매크로 전략가이자 퀀트 트레이더입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.\n"
        f"아래 시나리오에 대한 심층 상세 분석을 제공하세요.\n\n"
        f"## 이슈: {issue_title}\n"
        f"## 시나리오: {scenario_title}\n"
        f"## 기본 분석: {economic_analysis}\n"
        f"## 상승 후보: {rising_txt}\n"
        f"## 하락 후보: {falling_txt}\n\n"
        f"## [현재 시나리오 관련 최신 뉴스 팩트 (실시간 RAG)]:\n"
        f"{news_txt}\n\n"
        "⚠️ [가격 신뢰성 원칙] short_detail.stocks의 entry_point, target, stop은 구글 검색으로 각 종목의 실제 현재가를 확인한 뒤, "
        "그 가격에 기반한 합리적인 수준으로 설정하세요. 현재가와 동떨어진(±50% 이상 차이나는) 가격은 절대 제시하지 마세요.\n\n"
        "제공된 실시간 뉴스 팩트 및 최신 정보를 바탕으로 분석하되 아래 JSON 형식으로만 응답하세요 (백틱, 주석 금지):\n\n"
        "{\n"
        '  "deep_analysis": "심층 경제·시장 분석 (4~5문장, PER·금리·수급·섹터 로테이션 포함)",\n'
        '  "historical_precedent": "유사한 역사적 사례와 당시 시장 반응 (2~3문장)",\n'
        '  "key_risks": ["주요 리스크 1", "주요 리스크 2", "주요 리스크 3"],\n'
        '  "short_detail": {\n'
        '    "entry": "단타 진입 조건·가격대",\n'
        '    "exit": "청산 조건·목표가·손절선",\n'
        '    "timing": "최적 진입 타이밍 (장 초반/중반/후반)",\n'
        '    "stocks": [\n'
        '      {"name": "종목명", "ticker": "티커", "entry_point": "진입가 기준", "expected_gain_pct": "해당 종목의 당일 호재 강도·모멘텀에 따른 단기 기대 수익률 (% 기호 없이 정수/실수만, 예: 8.5 또는 15.0)", "expected_loss_pct": "단기 감내 리스크 비율 (음수, 예: -3.0)", "note": "추가 코멘트"}\n'
        "    ]\n"
        "  },\n"
        '  "long_detail": {\n'
        '    "thesis": "장타 투자 근거 (2~3문장)",\n'
        '    "hold_period": "예상 보유 기간",\n'
        '    "position_sizing": "포지션 비중 권고 (예: 포트폴리오의 X%)  ",\n'
        '    "stocks": [\n'
        '      {"name": "종목명", "ticker": "티커", "reason": "장기 보유 이유", "catalyst": "주요 촉매 이벤트", "entry_point": "장기 분할매수 타점", "expected_gain_pct": "해당 종목의 장기 성장성/비즈니스 모델 분석에 따른 중장기 목표 기대 수익률 (% 기호 없이 정수/실수만, 예: 45.0 또는 120.0)", "expected_loss_pct": "장기 투자 감내 리스크 비율 (음수, 예: -15.0)", "hold_period": "권장 보유 기간 (예: 6개월~1년)"}\n'
        "    ]\n"
        "  }\n"
        "}"
    )
    try:
        response = _call_llm(prompt, use_search=False, temperature=0.5, timeout_sec=45, max_output_tokens=8000, thinking=True)
        res = _parse_json_response(response)
        # [Python Override - 실시간 현재가 기반 단타 & 장타 타점 교정]
        try:
            short_stocks = (res.get("short_detail") or {}).get("stocks", [])
            long_stocks = (res.get("long_detail") or {}).get("stocks", [])
            all_detail_stocks = short_stocks + long_stocks
            
            if all_detail_stocks:
                tickers = [s.get("ticker", "") for s in all_detail_stocks if s.get("ticker")]
                if tickers:
                    price_map = {}
                    us_tickers = [t for t in tickers if not str(t).isdigit()]
                    kr_tickers = [t for t in tickers if str(t).isdigit()]
                    
                    if us_tickers:
                        try:
                            from data import get_us_stock_data
                            df_prices = get_us_stock_data(us_tickers)
                            if not df_prices.empty:
                                for _, row in df_prices.iterrows():
                                    price_map[row["심볼"]] = float(row["현재가($)"])
                        except Exception:
                            pass
                            
                    if kr_tickers:
                        try:
                            from data_kr import get_kr_stock_price
                            for t in kr_tickers:
                                kr_data = get_kr_stock_price(t)
                                if kr_data and kr_data.get("price", 0) > 0:
                                    price_map[t] = float(kr_data["price"])
                        except Exception:
                            pass

                    # 1. 단타 타점 교정 (현재가 기준 AI 예측 기대 수익률/손절률 반영)
                    for s in short_stocks:
                        tk = s.get("ticker", "")
                        cp = price_map.get(tk, 0)
                        if cp > 0:
                            is_kr = str(tk).isdigit()
                            curr_sym = "₩" if is_kr else "$"
                            
                            # AI 예측 단기 목표 수익률 파싱 (Fallback: +6%)
                            try:
                                gain = float(str(s.get("expected_gain_pct", "6.0")).strip().replace("%", "").replace("+", ""))
                            except Exception:
                                gain = 6.0
                            # AI 예측 단기 손절 리스크 파싱 (Fallback: -2%)
                            try:
                                loss = float(str(s.get("expected_loss_pct", "-2.0")).strip().replace("%", ""))
                                if loss > 0: loss = -loss # 양수로 오면 음수로 교정
                            except Exception:
                                loss = -2.0
                            
                            if is_kr:
                                s["entry_point"] = f"{curr_sym}{int(cp * 0.97):,} ~ {curr_sym}{int(cp):,} (현재가 대비 1~3% 분할 눌림목 매수)"
                                s["target"] = f"{curr_sym}{int(cp * (1 + gain / 100)):,} (+{gain:.1f}%)"
                                s["stop"] = f"{curr_sym}{int(cp * (1 + loss / 100)):,} ({loss:.1f}%)"
                            else:
                                s["entry_point"] = f"{curr_sym}{cp * 0.97:.2f} ~ {curr_sym}{cp:.2f} (1~3% 눌림목 매수)"
                                s["target"] = f"{curr_sym}{cp * (1 + gain / 100):.2f} (+{gain:.1f}%)"
                                s["stop"] = f"{curr_sym}{cp * (1 + loss / 100):.2f} ({loss:.1f}%)"
                        else:
                            s["entry_point"] = "시세 조회 실패"
                            s["target"] = "시세 조회 실패"
                            s["stop"] = "시세 조회 실패"

                    # 2. 장타 타점 교정 (현재가 기준 AI 예측 기대 수익률/손절률 반영)
                    for s in long_stocks:
                        tk = s.get("ticker", "")
                        cp = price_map.get(tk, 0)
                        if cp > 0:
                            is_kr = str(tk).isdigit()
                            curr_sym = "₩" if is_kr else "$"
                            
                            # AI 예측 장기 목표 수익률 파싱 (Fallback: +30%)
                            try:
                                gain = float(str(s.get("expected_gain_pct", "30.0")).strip().replace("%", "").replace("+", ""))
                            except Exception:
                                gain = 30.0
                            # AI 예측 장기 손절 리스크 파싱 (Fallback: -15%)
                            try:
                                loss = float(str(s.get("expected_loss_pct", "-15.0")).strip().replace("%", ""))
                                if loss > 0: loss = -loss # 양수로 오면 음수로 교정
                            except Exception:
                                loss = -15.0
                            
                            if is_kr:
                                s["entry_point"] = f"{curr_sym}{int(cp * 0.95):,} ~ {curr_sym}{int(cp * 1.02):,}원"
                                s["target"] = f"{curr_sym}{int(cp * (1 + gain / 100)):,}원 (+{gain:.1f}%)"
                                s["stop"] = f"{curr_sym}{int(cp * (1 + loss / 100)):,}원 ({loss:.1f}%)"
                            else:
                                s["entry_point"] = f"{curr_sym}{cp * 0.95:.2f} ~ {curr_sym}{cp * 1.02:.2f}"
                                s["target"] = f"{curr_sym}{cp * (1 + gain / 100):.2f} (+{gain:.1f}%)"
                                s["stop"] = f"{curr_sym}{cp * (1 + loss / 100):.2f} ({loss:.1f}%)"
                            if not s.get("hold_period"):
                                s["hold_period"] = "6개월 ~ 1년"
                        else:
                            s["entry_point"] = "시세 조회 실패"
                            s["target"] = "시세 조회 실패"
                            s["stop"] = "시세 조회 실패"
                            if not s.get("hold_period"):
                                s["hold_period"] = "-"
        except Exception:
            pass
        return res
    except Exception as e:
        return {"error": _friendly_error(e)}


def generate_mindmap_data():
    """
    최신 뉴스를 바탕으로 급등/급락 인과관계 마인드맵(Mermaid 문법)을 생성합니다.
    """
    news_text = get_market_news("general")
    prompt = f'''
    다음 최신 뉴스를 바탕으로 미국 증권 시장의 '실시간 급등/급락 테마 마인드맵'을 작성해주세요.
    반드시 Mermaid.js의 graph TD 문법으로만 응답하세요. (마크다운 백틱이나 다른 설명 절대 제외)
    핵심 시장 이슈가 어떤 섹터와 종목에 영향을 만들어 내는지 원인-결과 형태로 연결해야 합니다.

    뉴스 데이터:
    {news_text}

    예시:
    graph TD
      A[AI 반도체 수요 급증] -->|수혜| B(엔비디아 급등)
      A -->|수혜| C(TSMC 상승)
      D[금리 인하 우려] -->|악재| E(비트코인 하락)
    '''
    try:
        response = _call_llm(prompt, use_search=False, temperature=0.5)
        code = response.text.replace('```mermaid', '').replace('```', '').strip()
        if not code.startswith('graph'):
            code = 'graph TD\n' + code
        return code
    except Exception as e:
        return f"graph TD\n  A[\"분석 시스템\"] --> B[\"{str(e)[:30]}\"]"
def analyze_autonomous_trading(ticker: str, name: str, current_price: float, market: str, position: str, avg_price: float,
                                provider: str = None, record_decision: bool = True, allow_failover: bool = True,
                                hold_days: int = None, horizon_tag: str = "") -> dict:
    """AI 자율 매매 에이전트를 위한 매수/매도/홀딩 판단 함수.
    position: "NONE" (미보유) 또는 "HOLDING" (보유중)
    provider: None이면 AI_PROVIDER 환경변수(기본 엔진) 사용. "gemini"/"openai"로 강제 지정 가능
    (엔진 비교 벤치마크용 — 지정 시 캐시 키에 포함되어 기본 엔진 결과와 캐시가 섞이지 않음).
    allow_failover: False면 provider로 지정한 엔진이 실패해도 반대 엔진으로 대체하지 않고 그대로
    예외를 올림 — 엔진 비교 벤치마크에서 "참고 엔진"이 조용히 기본 엔진으로 바뀌어 비교가
    무의미해지는 것을 방지(이 경우 caller가 실패를 감수해야 함).
    record_decision: False면 agent_decisions 자기학습 테이블에 기록하지 않음 — 실거래로 이어지지 않는
    벤치마크용 그림자 호출이 실현 안 될 BUY row로 학습 데이터를 오염시키는 것을 방지."""
    try:
        from db import load_ai_cache, save_ai_cache

        # [초정밀 비용 세이브 락] 1차 캐시 확인 (NONE 종목은 4시간, HOLDING 종목은 30분 유효)
        # 가격 버킷: 현재가를 2% 단위로 반올림하여 캐시 키에 포함 → 가격 크게 변동 시 캐시 무효화
        price_bucket = round(current_price / max(current_price * 0.02, 1)) if current_price > 0 else 0
        cache_key = f"auto_trade_{ticker}_{position}_{market}_{price_bucket}"
        if provider:
            cache_key += f"_{provider}"
        cached_res = load_ai_cache(cache_key)
        if cached_res:
            return cached_res
            
        from data_kr import get_kr_stock_price
        from data import get_us_stock_detail

        info = ""
        if market == "국내":
            d = get_kr_stock_price(ticker)
            if d:
                info = f"변동률: {d.get('change_pct', 0)}%, 52주최고: {d.get('w52_high', 0)}, 52주최저: {d.get('w52_low', 0)}, 거래량: {d.get('volume', 0)}"
        else:
            d = get_us_stock_detail(ticker)
            if d:
                info = f"변동률: {d.get('change_pct', 0)}%, P/E: {d.get('trailingPE', 'N/A')}, P/B: {d.get('priceToBook', 'N/A')}"

        # ── [강화] 기술적 지표 수집 (RSI/MA/52주위치/거래량비율/갭) ──
        tech_info = ""
        ind_snapshot = {}
        try:
            ind = _get_trade_indicators(ticker, "")
            daily = ind.get("daily", {})
            _mlx = daily.get("ml_extra") or {}   # 확장 피처(모멘텀·볼린저%b 등) — 눌림목 판정용
            ind_snapshot = {
                "rsi":        daily.get("rsi"),
                "ma_aligned": daily.get("ma_aligned"),
                "pos_52w":    daily.get("pos_52w_pct"),
                "vol_ratio":  daily.get("volume_ratio"),
                "gap_pct":    daily.get("gap_pct"),
                "mom_5":      _mlx.get("mom_5"),     # 에이전트 급등추격 하드필터가 사용
                "bb_pctb":    _mlx.get("bb_pctb"),
                "px_daily":   daily.get("current_price"),   # 일봉 기준가 — 실시간가 순단 검증용
                # 20일선 이격도(%) — 섀도우 C '지지 구간 재접근' 판정용 (v3.119.0)
                "ma20_dist":  (round((float(daily["current_price"]) / float(daily["ma20"]) - 1) * 100, 2)
                               if daily.get("ma20") and daily.get("current_price") else None),
            }
            tech_info = (
                f"\n[기술적 지표] RSI(14)={daily.get('rsi','N/A')}, "
                f"MA정배열(5>20>60)={'O' if daily.get('ma_aligned') else 'X'}, "
                f"52주위치={daily.get('pos_52w_pct','N/A')}%, "
                f"거래량비율(20일평균대비)={daily.get('volume_ratio','N/A')}배, "
                f"당일갭={daily.get('gap_pct','N/A')}%, "
                f"5일모멘텀={_mlx.get('mom_5','N/A')}%, "
                f"볼린저%b={_mlx.get('bb_pctb','N/A')} (0=하단·1=상단)"
            )
            # 하승훈式 결정론 시그널(돌파눌림목·볼린저상단돌파·MACD히스토전환) — BUY 판단 가점 신호
            _hsh = daily.get("hsh") or {}
            if _hsh.get("hsh_label"):
                tech_info += f"\n[하승훈式 시그널 ★] {_hsh.get('hsh_label')} (점수 {_hsh.get('hsh_score')}/5) — 강한 진입 신호이므로 BUY 판단에 가점 요인"
            # [v3.116.0] 자체 ML 상승확률 주입 — 스크리너·매도타이밍·리포트에 이어 5번째 소비처.
            # 이미 수집한 daily+_mlx를 재사용하므로 추가 다운로드 0, 예측은 로컬(무과금).
            try:
                from ml_model import predict_win_proba
                _mlf = {"rsi": daily.get("rsi"), "pos_52w": daily.get("pos_52w_pct"),
                        "vol_ratio": daily.get("volume_ratio"),
                        "is_us": 0.0 if str(ticker).strip().isdigit() else 1.0}
                _mlf.update(_mlx)
                _mp3 = predict_win_proba(_mlf, "d3")
                _mp7 = predict_win_proba(_mlf, "d7")
                _mp20 = predict_win_proba(_mlf, "d20")
                if any(v is not None for v in (_mp3, _mp7, _mp20)):
                    # ml_d7은 계속 담는다 — 섀도우 B(ML 순종 대조군)가 이 값으로 판정하고,
                    # 사후검증(pred_d7 vs 실제)도 이 기록에 의존한다.
                    ind_snapshot["ml_d7"] = _mp7
                    # [v3.136.0] 다만 LLM 프롬프트 주입은 차단 — 실전 AUC 0.524로 복귀 기준
                    # 미달인 확률을 "통계적 뒷받침"이라고 제시하면 판단을 노이즈로 흔든다.
                    from ml_model import ml_decisions_enabled
                    if ml_decisions_enabled():
                        tech_info += (
                            f"\n[★ 자체 ML 상승확률 — 이 시스템의 실제 매매결과 학습 모델] "
                            f"3일 {_mp3 if _mp3 is not None else '?'}% / 7일 {_mp7 if _mp7 is not None else '?'}% / 20일 {_mp20 if _mp20 is not None else '?'}%. "
                            "7일 확률 40% 미만이면 다른 신호가 좋아도 강한 감점 요인, 55% 이상이면 통계적 뒷받침 근거로 반영하세요."
                        )
            except Exception:
                pass
        except Exception:
            pass

        # ── [강화] 외국인·기관 수급 (국내만) ──
        supply_info = ""
        if market == "국내":
            try:
                from data_kr import get_kr_frgn_inst_rank
                buy_set = {}
                for mkt in ["J", "Q"]:
                    for s in get_kr_frgn_inst_rank(mkt, top_n=30, sort="buy") or []:
                        buy_set[str(s.get("종목코드", "")).zfill(6)] = (s.get("외국인순매수", 0), s.get("기관순매수", 0))
                tk6 = str(ticker).zfill(6)
                if tk6 in buy_set:
                    frgn, orgn = buy_set[tk6]
                    supply_info = f"\n[수급 신호] ★ 이 종목은 현재 외국인·기관 순매수 상위권 (외인 {frgn:,}주 / 기관 {orgn:,}주) — 주포 자금 유입 중"
                else:
                    supply_info = "\n[수급 신호] 외국인·기관 순매수 상위권에 없음 (개인 매수 위주일 가능성)"
            except Exception:
                pass

        # ── [강화] 자기학습 인사이트 (과거 모의매매 결과로 학습한 규칙) ──
        learning_info = ""
        try:
            from db import load_agent_learning_summary
            summary = load_agent_learning_summary()
            if summary.get("sample", 0) >= 5 and summary.get("rules"):
                top_rules = summary["rules"][:4]
                rule_lines = "\n".join(
                    f"  - {r['label']}: 승률 {r['win_rate']}% (평균 {r['avg_return']:+.1f}%, {r['count']}건)"
                    for r in top_rules
                )
                learning_info = (
                    f"\n[★ 나의 과거 모의매매 학습 결과 — 실현 거래 {summary.get('realized_trades', 0)}건 기준]\n"
                    f"{rule_lines}\n"
                    f"  → 승률과 평균 수익률을 함께 보세요(승률이 낮아도 평균 수익이 크게 양수면 유효한 조건). "
                    f"이 통계는 참고 신호이며, 위 실측 플레이북(눌림목 우선)이 우선합니다. 낮은 승률을 이유로 모든 매수를 기각하지 마세요."
                )
        except Exception:
            pass

        # ── [강화] 오늘의 이슈/심리 매칭 (에이전트 자동분석 + 수동 시나리오 공용) ──
        issue_info = ""
        try:
            from db import load_agent_daily_issues, load_scenario_stocks_by_ticker
            tk_norm = str(ticker).zfill(6) if str(ticker).isdigit() else str(ticker).upper()

            # 1) 에이전트 일일 이슈에서 이 종목 관련 항목 찾기
            matched_issues = []
            for iss in load_agent_daily_issues(days=2):
                related = str(iss.get("related_tickers", ""))
                if tk_norm in related or str(ticker) in related:
                    matched_issues.append(f"{iss.get('title','')} (심리: {iss.get('sentiment','')})")

            # 2) 수동 시나리오에 등장한 이력
            scenario_hits = load_scenario_stocks_by_ticker(tk_norm)

            if matched_issues:
                issue_info += "\n[★ 오늘의 이슈 연관] 이 종목은 오늘 핫이슈와 직접 연관됨:\n  - " + "\n  - ".join(matched_issues[:3])
            if scenario_hits:
                sc_lines = [f"{s.get('scenario_keyword','')}({s.get('role','')})" for s in scenario_hits[:3]]
                issue_info += f"\n[시나리오 등장 이력] {', '.join(sc_lines)} — 과거 시나리오 분석에서 주목받은 종목"
            if not matched_issues and not scenario_hits:
                issue_info = "\n[이슈 연관] 오늘 핫이슈·시나리오와 직접 연관성 낮음"
        except Exception:
            pass

        info = info + tech_info + supply_info + learning_info + issue_info

        # 쉐도우 연관 리스크 감지 로직
        shadow_warning = ""
        shadow_anchors_map = {
            "041190": "⛓️ 두나무 지분연동 (비트코인 테마) - 두나무 지분 7.2% 보유",
            "003530": "⛓️ 두나무/토스/야놀자 3대 지분 연계 변동주 - 지분 보유",
            "021080": "⛓️ 두나무 지분 간접연동 - 펀드를 통한 간접 지분",
            "006800": "🚀 스페이스X 지분연동 (우주항공 테마) - 스페이스X 1000억대 지분 투자",
            "274090": "🚀 스페이스X 밸류체인 연동 - 원소재 가공 공급",
            "211050": "🚀 위성통신 밸류체인 연계",
            "041020": "🧠 오픈AI (인공지능 테마) - GPT Store 서비스 연동",
            "047560": "🧠 오픈AI (인공지능 테마) - 파트너십 기반 사업",
            "084680": "💳 토스 지분연동 - 토스뱅크 지분 7.5% 보유",
            "053300": "💳 토스 지분연동 - 토스뱅크 주주사",
            "041270": "🏦 케이뱅크 지분연동 - 케이뱅크 지주 주주사",
            "035600": "🏦 케이뱅크 지분연동 - 간편결제 연동 주주사",
            "019550": "✈️ 야놀자 지분연동 - 대규모 펀드 투자",
            "086280": "🤖 현대차 로봇 밸류체인 - 보스턴 다이내믹스 지분 직접 보유",
            "108490": "🤖 현대차 로봇 밸류체인 - 자율주행 로봇 협력 실증",
            "018670": "⚡ 초전도체 간접 연동 (퀀텀에너지 테마) - L&S벤처 지분 연동형",
            "047310": "⚡ 초전도체 간접 연동 (퀀텀에너지 테마) - 지분 연동형",
            "047920": "🧪 HLB 바이오 그룹 순환 테마 - 판권/제조 연계",
            "003520": "🧪 HLB 바이오 그룹 순환 테마 - 계열사 유통 연동",
            "000660": "🔌 엔비디아 AI 가속기 공급망 - HBM3E 핵심 독점 공급",
            "042700": "🔌 엔비디아 AI 가속기 공급망 - TC 본더 장비 독점 납품"
        }
        
        ticker_clean = str(ticker).strip().upper()
        if ticker_clean in shadow_anchors_map:
            shadow_warning = f"\n[★ ⚠️ 쉐도우 자산 연동 감지] 이 종목은 {shadow_anchors_map[ticker_clean]}로 인해 시장에서 급등락하는 대표적 지분연동/간접 수혜 쉐도우 종목입니다. 본업 실적보다 연계 자산(비트코인, 스페이스X, 초전도성 검증 등)의 외생적 요소로 요동치므로, 신중하고 극도로 방어적인 포지션을 결정하세요."

        # 수수료 정보 계산 (AI에게 실질 손익 기준 제시)
        if market == "국내":
            fee_roundtrip_pct = 0.21   # 매수 0.015% + 매도 0.015% + 거래세 0.18%
            min_profit_pct    = 0.35   # 수수료(0.21%) + 기대수익 마진(0.14%) = 최소 0.35% 이상이어야 SELL 고려
        else:
            fee_roundtrip_pct = 0.15   # 매수 0.07% + 매도 0.07% + SEC Fee 0.01%
            min_profit_pct    = 0.25   # 수수료(0.15%) + 기대수익 마진(0.10%) = 최소 0.25% 이상이어야 SELL 고려

        # 현재 실질 손익률 계산 (수수료 공제 후)
        net_pct = 0.0
        if avg_price > 0:
            gross_pct = (current_price - avg_price) / avg_price * 100
            net_pct = gross_pct - fee_roundtrip_pct  # 왕복 수수료 차감

        # 보유 중일 때만 SELL 복기용 learning_point 필드를 JSON에 추가 (미보유는 불필요)
        lp_field = (
            ',\n  "learning_point": "SELL 결정 시에만: 이 거래에서 배운 교훈·복기 포인트 1문장 (HOLD/BUY면 빈 문자열)"'
            if position == "HOLDING" else ""
        )
        # 신규 매수일 때만 포지션 성격(horizon) 지정 — 강제 청산 가드가 차등 적용됨(v3.113.0)
        hz_field = (
            ',\n  "horizon": "BUY 결정 시에만: \'swing\'(수일 내 스윙, 손절 -3% 원칙) 또는 \'long\'(수주~수개월 중장기 — 차트 구조·기업가치·섹터 흐름이 장기 보유를 지지할 때만)"'
            if position == "NONE" else ""
        )

        # ── [장기 정체 포지션 재점검 v3.133.0] ──────────────────────────────────
        # 강제 청산 규칙이 없는 레거시/중장기 보유분은 코드가 끊지 않는다(사용자 결정).
        # 대신 '정리 여부 판단'을 LLM에게 명시적으로 맡기되, 판단에 필요한 실측을 함께 준다.
        # 그동안 이 포지션들은 매 스캔 HOLD만 반복되며 2~3개월씩 묶여 있었는데,
        # 프롬프트에 "오래 들고 있다"는 사실 자체가 없어서 재점검 계기가 없었다.
        stale_block = ""
        if position == "HOLDING" and hold_days is not None and hold_days >= 21 and "[스윙]" not in str(horizon_tag):
            stale_block = f"""

[★ 장기 정체 포지션 재점검 — 반드시 이 관점으로 판단하세요]
이 종목은 매수 후 {hold_days}일째 보유 중이며, 강제 익절·손절 규칙이 적용되지 않는 포지션입니다.
이 시스템의 실측 데이터:
  · 21일 이상 보유한 실현 거래 23건: 승률 30.4%, 평균 -11.01%
  · 눌림목 진입의 통계적 우위는 7일에 정점(승률 55.2%)을 찍고 20일이면 소멸(31.5%, -5.78%)
즉 "언젠가 오르겠지"로 계속 들고 있는 것은 이 시스템에서 통계적으로 손실 전략이었습니다.
지금 다음을 냉정하게 판단하세요:
  ① 처음 매수했던 투자 논리(재료·차트 구조·수급)가 지금도 유효한가? 소멸했다면 SELL.
  ② 지금 이 자금을 계속 여기 묶어두는 것이, 새로운 눌림목 기회에 쓰는 것보다 나은가?
     (아니라면 손실 중이어도 SELL — 기회비용도 손실입니다)
  ③ 명확한 반등 근거(지지선 확인, 수급 유입, 재료 부활)가 지금 보이는가? 없다면 SELL.
위 셋 중 하나라도 부정적이면 SELL을 우선 고려하세요. 단순히 "손실 중이라 팔기 아깝다"는
이유로 HOLD하지 마세요 — 그것이 위 30.4% 승률을 만든 판단입니다."""

        full_prompt = f"""당신은 월스트리트 출신의 냉철한 AI 퀀트 트레이더입니다.
반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.{shadow_warning}
지금 당신은 [{name} ({ticker})] 종목에 대해 {position} 상태입니다.
시장: {market}
현재가: {current_price:,} | 평단가: {avg_price:,}
수수료 구조: 왕복 {fee_roundtrip_pct:.2f}% (매수+매도+거래세 합산)
수수료 공제 후 실질 손익률: {net_pct:+.2f}%
추가정보: {info}{tech_info}{stale_block}

[핵심 규칙 - 반드시 준수]
- 당신은 스캘핑(초단타)을 절대 하지 않으며, 하루 1~3회 내외로 극도로 신중하게 매매하는 중단기/스윙 트레이더입니다. 잦은 거래는 잦은 수수료와 슬리피지 손실을 부릅니다.
- SELL은 수수료 공제 후 실질 손익률이 최소 +2.50% 이상(안정적인 스윙 수익실현) 또는 -3.0% 이하(안정적인 스윙 손절)일 때만 고려하세요. (0.3% 내외의 이익으로 조기 청산하는 단타성 매도는 엄격히 금지됩니다.)
- BUY는 1분/5분 차트의 일시적 노이즈에 유혹당하지 말고, 일봉/시간봉 상 확실한 눌림목이나 바닥 다지기가 확인되어 최소 몇 시간에서 며칠간 진득하게 보유할 만한 가치가 있는 강력한 타점에서만 결정하세요. 확신이 없다면 무조건 HOLD하세요.
- [★ 실측 매매 플레이북 — 이 시스템의 실전 추천 561건 사후 검증 결과] 매수 형태별 실제 7일 승률:
  · 볼린저 %b 0.2 미만 '눌림목' 매수: 승률 62~71% (최상. 특히 52주 상위권 강한 종목의 눌림목은 승률 66.7%·평균 +6.1%로 기대값 최상)
  · 5일 모멘텀 +10% 이상 '급등 추격' 매수: 승률 22%, 평균 -8% (최악 — 어떤 재료·수급 근거가 있어도 BUY 금지)
  · 볼린저 상단(%b 0.8+) 돌파 추격: 승률 27% (금지)
  → BUY는 눌림목 형태(볼린저 하단권·5일 모멘텀 마이너스·조용한 거래량)에 부합할 때 가장 적극적으로, 이미 오른 종목은 눌림을 기다리세요.
- 보유 중(HOLDING)일 때, 뚜렷한 추세 이탈이 없고 실질 손익률이 목표 청산 구간(+2.50% 이상 또는 -3.0% 이하)에 도달하지 않았다면 차분하게 추세를 길러가며 보유(HOLD) 상태를 유지하세요.

만약 미보유(NONE) 상태라면, 지금이 매수 적기인지(BUY) 아니면 관망할지(HOLD) 결정하고, BUY라면 이 포지션의 성격(horizon)을 함께 정하세요 — 눌림목 스윙이면 'swing', 차트 구조와 기업가치가 수주~수개월 보유를 지지하면 'long'.
만약 보유중(HOLDING) 상태라면 SELL / HOLD / BUY(추가매수) 중 결정하세요:
- SELL·HOLD는 위 스윙 트레이더 핵심 규칙을 완벽히 엄수.
- BUY(물타기·추가매수)는 다음을 전부 충족할 때만: ①중장기 관점의 투자 논리가 여전히 유효(재료 소멸·구조 붕괴 아님) ②현재가가 눌림목 형태(볼린저 하단권, 투매 아닌 조정) ③실질 손익 -3%~-25% 구간. -15% 이하 깊은 구간의 물타기는 투자 논리가 아주 확실할 때만(확신도 80 이상으로 표현) — 통계적으로 -15% 이상 밀린 종목의 86%는 더 떨어졌으므로, 하락 이유가 이슈 소멸·구조 붕괴라면 물타기 대신 SELL을 고려하세요. 단기 반등을 노린 물타기는 금지. 확신 없으면 HOLD.

당신의 결정을 반드시 다음 JSON 형식으로만 응답하세요:
{{
  "action": "BUY" 또는 "SELL" 또는 "HOLD",
  "confidence": 1에서 100 사이의 확신도 (정수),
  "reason": "결정에 대한 명확한 사유 (1-2문장 이내)"{hz_field}{lp_field}
}}
절대 다른 마크다운이나 설명을 덧붙이지 마세요."""

        # [v3.210.0] 그림자 비교가 이 판단을 종목·가격과 함께 기록해 나중에 수익률로 채점한다
        import model_shadow as _ms
        with _ms.decision_context(ticker, market, current_price, position):
            response = _call_llm(
                prompt=full_prompt,
                use_search=False,
                temperature=0.3,
                response_mime_type="application/json",
                provider=provider,
                allow_failover=allow_failover
            )
        res_text = str(response).strip()
        if res_text.startswith("```json"):
            res_text = res_text[7:-3].strip()
        elif res_text.startswith("```"):
            res_text = res_text[3:-3].strip()
        result_dict = json.loads(res_text)
        
        # 지표 스냅샷을 결과에 병합 (에이전트 기록용)
        result_dict["_indicators"] = ind_snapshot

        # BUY 판단이면 학습 테이블에 지표와 함께 기록 (나중에 결과 채워짐)
        try:
            if record_decision and str(result_dict.get("action", "")).upper() == "BUY":
                from db import save_agent_decision
                save_agent_decision({
                    "ticker": ticker, "name": name, "market": market,
                    "action": "BUY", "confidence": result_dict.get("confidence", 0),
                    "entry_price": current_price,
                    "rsi": ind_snapshot.get("rsi"),
                    "ma_aligned": ind_snapshot.get("ma_aligned"),
                    "pos_52w": ind_snapshot.get("pos_52w"),
                    "vol_ratio": ind_snapshot.get("vol_ratio"),
                    "reason": result_dict.get("reason", ""),
                })
        except Exception:
            pass

        # 2차: 캐시 저장 (NONE 은 4시간, HOLDING 은 30분)
        ttl_hours = 4.0 if position == "NONE" else 0.5
        save_ai_cache(cache_key, result_dict, ttl_hours=ttl_hours)

        return result_dict
    except Exception as e:
        print(f"analyze_autonomous_trading error: {e}")
        return {"action": "HOLD", "confidence": 0, "reason": "AI Error"}



@st.cache_data(ttl=300)
def _ml_win_context(ticker: str) -> tuple:
    """자체 ML 상승확률 컨텍스트 — (프롬프트 블록 str, 수치 dict) 반환.
    패턴 스크리너(v3.108.0)에 이어 매도타이밍·종목리포트에도 주입하는 공용 헬퍼.
    _get_trade_indicators로 판단시점 지표+확장피처(ml_extra)를 얻어 d3/d7/d20 확률 예측.
    모델 미학습·지표 수집 실패 시 ("", {}) — 호출부는 조용히 생략(리포트 품질 저하 없음)."""
    try:
        from ml_model import predict_win_proba, ml_decisions_enabled
        # [v3.136.0] 매도타이밍·종목리포트 주입 차단 — 실전 AUC 0.524로 복귀 기준 미달.
        # 호출부는 ("", {})를 조용히 생략하도록 이미 구현돼 있어 부작용이 없다.
        if not ml_decisions_enabled():
            return "", {}
        ind = _get_trade_indicators(str(ticker).strip(), "")
        d = (ind or {}).get("daily") or {}
        if d.get("rsi") is None:
            return "", {}
        f = {"rsi": d.get("rsi"), "ma_aligned": 1.0 if d.get("ma_aligned") else 0.0,
             "pos_52w": d.get("pos_52w_pct"), "vol_ratio": d.get("volume_ratio"),
             "is_us": 0.0 if str(ticker).strip().isdigit() else 1.0}
        f.update(d.get("ml_extra") or {})
        probas = {h: predict_win_proba(f, h) for h in ("d3", "d7", "d20")}
        if all(v is None for v in probas.values()):
            return "", {}
        parts = [f"{lbl} {probas[h]}%" for h, lbl in (("d3", "3일"), ("d7", "7일"), ("d20", "20일"))
                 if probas[h] is not None]
        line = ("[자체 ML 상승확률 — 이 시스템의 실제 추천·매매 결과로 학습된 통계 모델 (확률보정 완료)]\n"
                + " · ".join(parts)
                + "\n※ 7일 확률 40% 미만 = 통계적으로 불리한 구간(신중·보수 판단의 근거), "
                  "55% 이상 = 통계적 뒷받침. 분석 본문에 이 수치를 반드시 언급하고 판단에 반영하세요.")
        return line, {k: v for k, v in probas.items() if v is not None}
    except Exception as e:
        print(f"[ml ctx] {ticker} 실패: {e}")
        return "", {}


# ── 정량 근거 팩 & 실측 변동성 앵커 (v3.138.0) ─────────────────────────────
# [배경] 종목 리포트가 "근거 부족 + 마이너스 과대"로 신뢰를 잃던 원인은 두 가지였다.
#   (1) AI에게 주는 데이터가 오늘 OHLC·PER/PBR 정도뿐이라(입력 2.6k 토큰) 판단 재료가 없었다.
#   (2) 프롬프트가 "부정 요인을 50% 이상 강도로 차감", "관성적 -10% 금지, 과감하게"라고
#       지시해 기준점 없이 극단값을 유도했다.
# 여기서는 (1)을 차트 1회 조회로 채우고, (2)의 기준점이 될 '이 종목이 실제로 움직인 폭'을
# 과거 실측 분포에서 뽑아 프롬프트와 사후 클램프 양쪽에 쓴다. 추가 과금 없음(시세 조회뿐).



def _pctile(sorted_vals: list, q: float) -> float:
    """정렬된 리스트의 q 백분위(선형보간). 빈 리스트면 0."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (q / 100.0)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return float(sorted_vals[lo]) * (1 - frac) + float(sorted_vals[hi]) * frac


def _horizon_stats(closes: list, h: int) -> dict:
    """h거래일 보유 시 실제로 관측된 수익률 분포. 표본 부족이면 {}.

    √t 스케일링(일간 σ × √h)은 주가가 랜덤워크라고 가정해 몇 주 이상 구간에서 폭을
    크게 과대평가한다(삼성전자 4주 ±73% 같은 값이 나와 가드레일 역할을 못 함).
    그래서 겹치는 창(overlapping window)으로 실제 h일 수익률을 직접 뽑아 쓴다.
    창이 겹쳐 표본끼리 상관이 있지만, 백분위 가드레일 용도로는 충분하고
    '이 종목이 실제로 움직인 폭'이라는 해석이 명확하다.
    """
    if len(closes) < h + 15:
        return {}
    rets = [(closes[i + h] / closes[i] - 1) * 100 for i in range(len(closes) - h)
            if closes[i] > 0]
    if len(rets) < 15:
        return {}
    abs_sorted = sorted(abs(r) for r in rets)
    return {
        "typical": round(_pctile(abs_sorted, 50), 1),   # 통상 변동폭
        "p90": round(_pctile(abs_sorted, 90), 1),       # 큰 움직임
        "p95": round(_pctile(abs_sorted, 95), 1),       # 가드레일 기준
        "max_up": round(max(rets), 1),
        "max_dn": round(min(rets), 1),
        "n": len(rets),
    }


def _cap_horizon(longer: dict, shorter: dict, ratio: float) -> bool:
    """긴 구간 통계를 짧은 구간 × √ratio로 상한 제한. 실제 보정이 일어났으면 True."""
    import math
    if not longer or not shorter:
        return False
    hit = False
    for k in ("typical", "p90", "p95"):
        cap = round(shorter.get(k, 0) * math.sqrt(ratio), 1)
        if cap > 0 and longer.get(k, 0) > cap:
            longer[k] = cap
            hit = True
    return hit


def _scenario_link_count(ticker: str) -> int:
    """이 종목이 등장한 시나리오(재료) 개수. 조회 실패 시 0.

    섀도우 C의 `linked` 판정과 동일한 소스를 쓴다. shadow_league는 사이클당 전체 맵을
    한 번 로드하지만, 여기서는 단건 조회라 티커로 직접 센다(집계 정의는 동일).
    """
    tk = str(ticker or "").strip()
    if not tk:
        return 0
    try:
        from db import get_db_conn
        conn = get_db_conn()
        try:
            row = conn.cursor().execute(
                "SELECT COUNT(DISTINCT scenario_keyword) FROM scenario_stocks WHERE ticker = ?",
                (tk,)).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return 0


def catalyst_strength(ticker: str, name: str = "", market: str = "국내") -> dict:
    """이 종목에 '지금' 주가를 움직일 강한 촉매가 있는지 검색으로 판정.

    {strength: 강/중/약/없음, catalyst, catalyst_type, theme, found} 반환. 실패 시 {}.

    [근거] 2026-09-04 리딩방 실거래 25건 사후 복원 + 대조군 검정:
      같은 날짜·비슷한 모멘텀(5일 +3~60%)인데 사지 않은 종목 16개를 대조군으로 세웠을 때,
        산 것   : 강한 촉매 보유 58% (14/24)
        안 산 것 : 강한 촉매 보유 25% (4/16)     → z=+2.08, p=0.038 (유의)
      성과는 리딩방 +6.02%/승률 96% vs 대조군 -1.38%/승률 38%(d3).
      모멘텀은 양쪽 다 있었으므로 갈린 축은 모멘텀이 아니라 **촉매의 강도**였다.
      대조군 내부에서도 '이슈 있음'은 도움이 안 됐다(-4.12%) — '강'만이 갈랐다.

    ⚠️ 위 실측은 사후 검색이라 강도 판정에 결과가 섞였을 수 있다(오른 종목은 기사도 많다).
       그 오염을 없애는 유일한 방법이 **매수 전에 같은 질문을 던지는 것**이고, 이 함수가 그것이다.
       그래서 이 값으로 판정한 섀도우 G/H의 성적이 진짜 검증이다.

    비용: 종목당 하루 1회(날짜 캐시). 검색 켠 호출이라 회당 수 원.
    """
    tk = str(ticker or "").strip()
    if not tk:
        return {}
    from datetime import datetime as _dt
    # 접두사 주의: ai_cache에 이미 `catalyst_alerted_<날짜>` 네임스페이스가 있다(다른 기능).
    # 헷갈리지 않도록 이쪽은 cat_str_(catalyst strength) 로 분리한다.
    key = f"cat_str_{tk}_{_dt.now():%Y%m%d}"
    try:
        from db import load_ai_cache, save_ai_cache
        cached = load_ai_cache(key)
        if cached:
            return cached
    except Exception:
        save_ai_cache = None

    where = "한국 상장사" if market == "국내" else "미국 상장사"
    prompt = f"""구글 검색으로 사실을 확인해 답하라. 추측 금지.

대상: {where} {name or tk}({tk})
시점: 오늘과 직전 1주일

이 종목의 주가를 지금 움직이고 있는 뉴스·공시·테마·수급 이슈가 있는지 조사하라.
검색으로 확인되지 않으면 반드시 found=false로 하고 지어내지 마라.

strength 기준 — 엄격하게 매겨라:
  "강" = 이 종목에 직접적인 신규 재료가 확인됨 (수주·실적 서프라이즈·신제품·정책 수혜·M&A 등)
  "중" = 섹터·테마 전반의 순풍은 있으나 이 종목 고유의 신규 재료는 아님
  "약" = 오래된 이야기이거나 영향이 불분명
  "없음" = 확인되는 재료 없음
대부분의 종목은 "중" 이하다. 애매하면 낮춰 매겨라.

JSON으로만 응답 (백틱·주석 금지):
{{"found": true/false, "strength": "강/중/약/없음", "catalyst": "핵심 촉매 한 줄",
  "catalyst_type": "수주/실적/신제품·기술/정책·규제/테마확산/지수편입/증자·M&A/업황회복/기타",
  "theme": "테마·섹터", "evidence": "확인 근거 1~2문장"}}"""
    try:
        resp = _call_llm(prompt, use_search=True, temperature=0.2,
                         max_output_tokens=900, thinking=False)
        res = _parse_json_response(resp)
        if not isinstance(res, dict):
            return {}
    except Exception as e:
        print(f"[catalyst] {tk} 판정 실패: {e}")
        return {}
    try:
        from db import save_ai_cache as _sc
        _sc(key, res, 12)          # 같은 날 재스캔 시 재호출 방지
    except Exception:
        pass
    return res


def compare_verdict(rows: list) -> dict:
    """[종목 비교 추천 v3.165.0] 담아둔 종목들 중 무엇이 이슈를 더 타고 있고,
    지금 매수 관점에서 나은지를 하나 골라 준다.

    [설계] 저장된 AI 판단만으로는 비교가 안 된다 — 종목분석(analysis_history)은 5종목뿐이고,
    에이전트 판단(agent_decisions)을 합쳐도 65종목이라 임의의 두 종목을 고르면 없는 쪽이 많다.
    그래서 이미 모아둔 실측값을 전부 넣고 판단하게 한다 —
      · 지표(5일 모멘텀·RSI·볼린저%b·MA20 이격·52주 위치)
      · 수급(외국인·기관 순매수 5일 합, 국내)
      · 이슈(시나리오 등장 횟수 + 최근 이슈 제목·역할)
      · 섀도우 리그 실측 구간 라벨(있으면)
      · 해당 종목의 저장된 AI 분석(있는 것만)
    LLM 1회 호출. 검색은 켜지 않는다 — 판단 근거를 우리 데이터로 한정해,
    모델이 밖에서 주워온 이야기로 결론을 바꾸지 못하게 한다.
    """
    if not rows or len(rows) < 2:
        return {"error": "비교하려면 종목이 2개 이상 필요합니다."}

    def _fmt(r: dict) -> str:
        z = r.get("zone") or {}
        sup = r.get("supply") or {}
        iss = r.get("issues") or {}
        mk = "국내" if r.get("market") == "국내" else "미국"
        px = r.get("price")
        lines = [f"[{r.get('name') or r.get('ticker')} ({r.get('ticker')}, {mk})]"]
        lines.append(
            f"- 현재가 {px} / 당일 {r.get('change_pct')}% / 5일 모멘텀 {r.get('mom_5')}%"
            f" / RSI {r.get('rsi')} / 볼린저%b {r.get('bb_pctb')}"
            f" / MA20 이격 {r.get('ma20_dist')}% / 52주 위치 {r.get('pos_52w')}%")
        if sup.get("combined") is not None:
            lines.append(f"- 수급: 외국인 {sup.get('frgn')}주, 기관 {sup.get('orgn')}주,"
                         f" 최근 {sup.get('days')}일 합 {sup.get('sum5')}주 ({sup.get('date')} 기준)")
        else:
            lines.append("- 수급: 데이터 없음")
        lines.append(f"- 이슈 등장: {iss.get('count', 0)}회")
        for x in (iss.get("recent") or [])[:3]:
            lines.append(f"    · {x.get('at')} [{x.get('role')}] {x.get('title')}")
        if z.get("key") and z.get("key") != "neutral":
            wr = z.get("win_rate")
            lines.append(f"- 섀도우 리그 실측 구간: {z.get('label')}"
                         + (f" (실측 승률 {wr}%)" if wr is not None else " (이 시장에서는 미검증)"))
        if r.get("ai_analysis"):
            lines.append(f"- 저장된 AI 판단: {str(r['ai_analysis'])[:600]}")
        else:
            lines.append("- 저장된 AI 판단: 없음 (이 종목은 분석 이력이 없다 — 지표·수급·이슈로만 판단할 것)")
        return "\n".join(lines)

    blocks = "\n\n".join(_fmt(r) for r in rows)
    names = ", ".join(str(r.get("name") or r.get("ticker")) for r in rows)

    prompt = (
        "당신은 국내·미국 주식을 함께 보는 트레이더입니다. 모든 출력을 한국어로 작성하세요.\n"
        "아래는 사용자가 비교하려고 담아둔 종목들의 실측 데이터입니다.\n"
        "제공된 데이터 안에서만 판단하세요 — 여기 없는 사실을 지어내지 마세요.\n\n"
        f"{blocks}\n\n"
        "【판단 규칙 — 이 시스템의 실측을 따르세요】\n"
        "이 규칙들은 이 사용자의 실제 매매 결과에서 측정된 값입니다. 일반적인 시장 통념보다 "
        "우선합니다. 규칙과 어긋나게 판단하려면 그 이유를 명시해야 합니다.\n"
        "- ⛔ **5일 모멘텀이 높다는 것 자체를 매수 근거로 쓰지 마세요.** 실측에서 모멘텀 추격은 "
        "승률 33.3%로 랜덤 대조군(32.5%)과 구분되지 않았습니다. +10% 이상은 오히려 **감점 요인**입니다. "
        "'모멘텀이 강하다', '상승세가 좋다'를 pick_reason의 근거로 삼지 마세요.\n"
        "- ⛔ **볼린저%b가 높은 것(0.7 이상)도 매수 근거가 아닙니다.** 밴드 상단은 이미 간 자리입니다.\n"
        "- ✅ 볼린저%b가 낮고(0.35 이하) 재료가 있는 자리 = 실측 승률 **61.0%**. 가장 강한 가점입니다.\n"
        "- ✅ 볼린저 하단 눌림(%b 0.25 미만, 5일 -3% 이하, 조용한 거래량) = 실측 승률 **52.5%**.\n"
        "- '이슈를 타고 있다'는 등장 횟수가 아니라 **최근성과 역할**입니다. "
        "오래된 등장 100회보다 최근 수혜 3회가 강합니다.\n"
        "- 수급은 5일 합의 방향으로 보세요. 하루치는 노이즈입니다.\n"
        "- 국내·미국 비교에서 통화와 주가 절대값은 의미 없습니다. 비율로만 보세요.\n"
        "- 데이터에 '섀도우 리그 실측 구간'이 적힌 종목은 **그 구간의 승률을 최우선 근거로** 쓰세요.\n"
        "- ⚠️ 두 종목 다 좋은 자리가 아니면 **억지로 고르지 마세요.** pick을 빈 문자열로 두고 "
        "'지금은 둘 다 진입 자리가 아니다'라고 쓰는 것이 옳은 답입니다. 이 사용자는 "
        "안 사는 판단도 판단으로 칩니다.\n\n"
        "아래 JSON 형식으로만 응답 (백틱·주석 금지):\n"
        "{\n"
        '  "issue_leader": "지금 이슈를 가장 타고 있는 종목명 — 티커 말고 이름 (없으면 빈 문자열)",\n'
        '  "issue_reason": "왜 그렇게 봤는지 — 최근성·역할 근거로 2문장",\n'
        '  "pick": "매수 관점에서 더 나은 종목명 — 티커 말고 이름. 둘 다 자리가 아니면 빈 문자열",\n'
        '  "pick_reason": "왜 그 종목인지 3~4문장. 자리(볼린저%b·MA20 이격)·수급 5일합·재료의 최근성을 엮어서. pick이 비었으면 왜 둘 다 아닌지",\n'
        '  "caution": "그 선택에서 조심할 점 1~2문장 (추격 위험·수급 이탈 등)",\n'
        '  "ranking": [{"name": "종목명(티커 아님)", "score": 0~100, "zone": "그 종목의 실측 구간(없으면 해당 없음)", "one_line": "한 줄 평"}],\n'
        '  "verdict": "두 줄 요약 — 결론과 조건"\n'
        "}\n"
        f"ranking에는 {len(rows)}개 종목을 모두 포함하고 score 내림차순으로 정렬하세요."
    )

    try:
        response = _call_llm(prompt, use_search=False, temperature=0.4,
                             timeout_sec=90, max_output_tokens=2500, thinking=False)
        res = _parse_json_response(response)
        if not isinstance(res, dict):
            return {"error": "AI 응답을 해석하지 못했습니다."}
        res["compared"] = names
        return res
    except Exception as e:
        print(f"[compare verdict] 실패: {e}")
        return {"error": f"판단 실패: {e}"}


def issue_zone_signal(ticker: str, pct_b, disp20, mom5, is_kr: bool) -> dict:
    """섀도우 C "이슈×지지구간" 조건 판정 → {ok, linked, zone, not_hot, detail}.

    [근거] 2026-09-04 실측, 섀도우 리그 2개월(실현 172건). 전략 6개 중 랜덤 대조군(E)
    대비 승률이 통계적으로 유의한 것은 C 하나뿐이었다.
      · 전체   승률 61.0% (n=41)  vs 대조군 32.5%  → z=+2.57, p=0.010
      · 국내   승률 70.8% (n=24)  vs 대조군 28.6%  → z=+3.04, p=0.0024
      · 미국   승률 47.1% (n=17)  vs 대조군 41.7%  → p=0.774 (신호 없음)
    같은 규칙인데 시장이 갈렸다. 그래서 **국내에서만** 신호로 쓴다.
    (참고: A 눌림목은 p=0.070으로 유의 기준 미달, F 모멘텀추격은 랜덤과 구분 불가 p=0.867.)

    조건은 shadow_league._wants_buy의 SHADOW_C와 동일하게 유지할 것 — 어긋나면 실측
    근거와 실제 동작이 따로 놀아 위 수치를 인용할 수 없게 된다.
    """
    if not is_kr:
        return {"ok": False, "reason": "국내 전용(미국은 실측 우위 없음)"}
    linked_n = _scenario_link_count(ticker)
    linked = linked_n > 0
    # shadow_league는 bb를 0~1로 다루고 여기 pct_b는 0~100 — 스케일만 맞춘다.
    bb = (pct_b / 100.0) if pct_b is not None else None
    zone = ((bb is not None and bb <= 0.35)
            or (disp20 is not None and -3.0 <= disp20 <= 1.0))
    not_hot = mom5 is None or mom5 < 5.0
    return {
        "ok": bool(linked and zone and not_hot),
        "linked": linked, "linked_n": linked_n, "zone": zone, "not_hot": not_hot,
        "detail": (f"재료 {linked_n}건" if linked else "재료 없음")
                  + f" · 지지구간 {'O' if zone else 'X'}(%b {pct_b}·MA20 {disp20}%)"
                  + f" · 과열아님 {'O' if not_hot else 'X'}(5일 {mom5}%)",
    }


def _build_evidence_pack(ticker: str, market: str = "KR") -> tuple:
    """종목분석 프롬프트용 정량 근거 팩 + 변동성 앵커. (프롬프트 블록 str, anchor dict) 반환.

    한 번의 시세 조회로 기술적 지표·지지/저항·실측 변동성 분포를 모두 계산한다.
    실패 시 ("", {}) — 호출부는 조용히 생략하고 기존 동작을 유지한다.
    """
    import math
    sym = str(ticker).strip()
    is_kr = (market or "KR").upper() == "KR" or sym.isdigit()
    try:
        if is_kr:
            import FinanceDataReader as fdr
            from datetime import datetime as _dt, timedelta as _td
            _start = (_dt.now() - _td(days=800)).strftime("%Y-%m-%d")
            hist = fdr.DataReader(sym.zfill(6), _start)
        else:
            import yfinance as yf
            hist = yf.Ticker(sym.upper()).history(period="2y", interval="1d")
        if hist is None or hist.empty:
            return "", {}
        # yfinance는 당일 장 시작 전 행을 NaN으로 끼워 넣는다 — 이 한 줄이 없으면
        # MA·표준편차가 전부 nan으로 오염된다(실측 확인).
        hist = hist.dropna(subset=["Close", "High", "Low"])
        hist = hist[hist["Close"] > 0]
        if len(hist) < 40:
            return "", {}
        closes = [float(x) for x in hist["Close"].values]
        highs = [float(x) for x in hist["High"].values]
        lows = [float(x) for x in hist["Low"].values]
        vols = [float(x) for x in hist["Volume"].values]
    except Exception as e:
        print(f"[evidence pack] {ticker} 시세 조회 실패: {e}")
        return "", {}

    try:
        cur = closes[-1]

        # RSI(14)
        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        avg_g = sum(d for d in deltas[-14:] if d > 0) / 14
        avg_l = sum(-d for d in deltas[-14:] if d < 0) / 14
        rsi = 100 - (100 / (1 + avg_g / avg_l)) if avg_l > 0 else 100.0

        # 이동평균 & 정배열 / 이격도
        ma5 = sum(closes[-5:]) / 5
        ma20 = sum(closes[-20:]) / 20
        ma60 = sum(closes[-60:]) / 60 if len(closes) >= 60 else ma20
        aligned = cur > ma5 > ma20 > ma60
        disp20 = (cur - ma20) / ma20 * 100 if ma20 else 0.0
        disp60 = (cur - ma60) / ma60 * 100 if ma60 else 0.0

        # 거래량 비율(오늘 / 20일 평균)
        v20 = sum(vols[-20:]) / 20
        vol_ratio = vols[-1] / v20 if v20 > 0 else 1.0

        # 5일 모멘텀 — 급등 추격 배제 판정(섀도우 C의 not_hot)에 쓰인다
        mom5 = (cur / closes[-6] - 1) * 100 if len(closes) >= 6 and closes[-6] else None

        # 볼린저(20,2) %b — 눌림목 판단의 핵심 좌표
        sd20 = math.sqrt(sum((c - ma20) ** 2 for c in closes[-20:]) / 20)
        bb_up, bb_lo = ma20 + 2 * sd20, ma20 - 2 * sd20
        pct_b = (cur - bb_lo) / (bb_up - bb_lo) * 100 if bb_up > bb_lo else 50.0

        # 52주 위치
        n52 = min(len(closes), 252)
        hi52, lo52 = max(highs[-n52:]), min(lows[-n52:])
        pos52 = (cur - lo52) / (hi52 - lo52) * 100 if hi52 > lo52 else 50.0

        # 최근 20거래일 지지/저항 (박스권 분석과 동일 정의로 일관성 유지)
        sup, res_ = min(lows[-20:]), max(highs[-20:])

        # ATR(14) %
        trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
               for i in range(len(closes) - 14, len(closes))]
        atr_pct = (sum(trs) / 14) / cur * 100 if cur else 0.0

        # 일간 변동성(참고용)
        rets_d = [(closes[i] / closes[i - 1] - 1) * 100 for i in range(max(1, len(closes) - 60), len(closes))]
        mu = sum(rets_d) / len(rets_d)
        sigma_d = math.sqrt(sum((r - mu) ** 2 for r in rets_d) / max(1, len(rets_d) - 1))

        # 섀도우 C "이슈×지지구간" 신호 — 리그 실측에서 유일하게 유의했던 진입 형태
        izs = issue_zone_signal(sym, round(pct_b, 1), round(disp20, 1),
                                round(mom5, 1) if mom5 is not None else None, is_kr)

        # ── 구간별 실측 수익률 분포 (가드레일의 근거) ──
        h4w, h3m, h1y = _horizon_stats(closes, 20), _horizon_stats(closes, 63), _horizon_stats(closes, 252)
        # 장기 구간은 표본이 사실상 '최근 단일 추세 국면' 하나라, 대세상승/급락을 한 번 겪은
        # 종목이면 1년 밴드가 ±500%처럼 터져 가드레일 구실을 못 한다(삼성전자 실측 확인).
        # 짧은 구간 밴드를 √t로 늘린 값을 상한으로 씌워 그 왜곡만 눌러준다.
        _capped = _cap_horizon(h3m, h4w, 63 / 20) | _cap_horizon(h1y, h3m, 252 / 63)
    except Exception as e:
        print(f"[evidence pack] {ticker} 계산 실패: {e}")
        return "", {}

    # mom5가 None이면 아래 f-string 포맷이 터진다 — 표시용 기본값을 미리 채운다.
    mom5 = mom5 if mom5 is not None else 0.0
    unit = "원" if is_kr else "달러"
    _p = (lambda v: f"{int(round(v)):,}{unit}") if is_kr else (lambda v: f"${v:,.2f}")

    _cap_note = ("\n※ 장기 구간 통계는 최근 단일 추세 국면이 표본을 지배해, 단기 밴드 기준으로 상한 보정됨."
                 if _capped else "")

    # 이슈×지지구간 신호는 국내에서만 실측 우위가 확인됐다 — 충족했을 때만, 국내에서만 노출.
    _izs_line = ("\n· ⭐ 이슈×지지구간 조건 충족 — " + izs["detail"]
                 + "\n  (섀도우 리그 실측: 이 조건의 국내 승률 70.8%, n=24, 랜덤 대조군 28.6% 대비 p=0.0024."
                   " 진입 근거로 명시적으로 언급하세요.)") if izs.get("ok") else ""

    def _band_line(label, st):
        if not st:
            return f"· {label}: 표본 부족 — 밴드 미적용"
        return (f"· {label}: 통상 ±{st['typical']}% / 큰 움직임 ±{st['p90']}% / "
                f"관측 최대 {st['max_up']:+.1f}% ~ {st['max_dn']:+.1f}%  (표본 {st['n']}구간)")

    block = f"""
[📐 정량 근거 팩 — 실제 시세로 계산한 값. 아래 수치만 사실로 인용하고, 없는 수치는 지어내지 마세요]
· 추세: MA5 {_p(ma5)} / MA20 {_p(ma20)} / MA60 {_p(ma60)} → {'정배열(상승 추세)' if aligned else '정배열 아님'}
· 이격도: MA20 대비 {disp20:+.1f}% / MA60 대비 {disp60:+.1f}%
· RSI(14): {rsi:.1f}  ({'과매수권' if rsi >= 70 else '과매도권' if rsi <= 30 else '중립권'})
· 볼린저(20,2) %b: {pct_b:.1f}%  (0=하단밴드, 100=상단밴드 / 상단 {_p(bb_up)} · 하단 {_p(bb_lo)})
· 거래량: 20일 평균 대비 {vol_ratio:.2f}배
· 52주 위치: {pos52:.1f}% (최저 {_p(lo52)} ~ 최고 {_p(hi52)})
· 최근 20거래일 박스: 지지 {_p(sup)} (현재가 대비 {(sup - cur) / cur * 100:+.1f}%) / 저항 {_p(res_)} ({(res_ - cur) / cur * 100:+.1f}%)
· 일간 변동성: ATR(14) {atr_pct:.2f}% · 60일 표준편차 {sigma_d:.2f}%/일
· 5일 모멘텀: {mom5:+.1f}%{_izs_line}

[📏 실측 변동폭 — 최근 {len(closes)}거래일 동안 이 종목이 '실제로' 움직인 범위]
{_band_line('4주 보유 시(단기)', h4w)}
{_band_line('3개월 보유 시(중기)', h3m)}
{_band_line('1년 보유 시(장기)', h1y)}
※ 전망 수치는 이 관측 범위를 기준으로 산정하세요. '통상' 범위가 기본값이고,
   확인된 촉매·악재가 있을 때만 '큰 움직임'까지 갑니다. 이 범위를 크게 벗어나는 수치는
   시스템이 자동으로 잘라내므로, 그런 값을 쓰려면 근거를 반드시 본문에 적으세요.{_cap_note}
"""

    def _limit(st):
        # 가드레일 = 관측 p95에 15% 여유. 표본 없으면 None(클램프 미적용).
        return round(max(3.0, st["p95"] * 1.15), 1) if st else None

    anchor = {
        "sigma_daily_pct": round(sigma_d, 2),
        "atr_pct": round(atr_pct, 2),
        "band_4w": _limit(h4w),
        "band_3m": _limit(h3m),
        "band_1y": _limit(h1y),
        "obs_4w": h4w, "obs_3m": h3m, "obs_1y": h1y,
        "rsi": round(rsi, 1),
        "pct_b": round(pct_b, 1),
        "vol_ratio": round(vol_ratio, 2),
        "ma_aligned": bool(aligned),
        "support": round(sup, 2),
        "resistance": round(res_, 2),
        "bars": len(closes),
        "long_horizon_capped": bool(_capped),
        "mom_5_pct": round(mom5, 1),
        "issue_zone": izs,
    }
    return block, anchor


def _clamp_pct_text(text, limit: float):
    """문자열 안의 모든 퍼센트 수치를 ±limit으로 잘라 되돌린다.

    "+5~+8" 같은 구간 표기도 형식을 보존한 채 각 숫자만 교정한다.
    (잘림 발생 여부, 교정된 문자열)을 반환.
    """
    s = str(text)
    hit = {"v": False}

    def _fix(m):
        try:
            v = float(m.group(0))
        except Exception:
            return m.group(0)
        c = max(-limit, min(limit, v))
        if abs(c - v) > 0.05:
            hit["v"] = True
            return f"{c:+.1f}" if m.group(0).lstrip().startswith(("+", "-")) else f"{c:.1f}"
        return m.group(0)

    out = re.sub(r'[-+]?\d+(?:\.\d+)?', _fix, s)
    return hit["v"], out


# 전망 필드 → 적용할 변동성 밴드 키
_ANCHOR_FIELD_BANDS = (
    ("short_term_view_pct",   "band_4w"),
    ("upside_scenario_pct",   "band_4w"),
    ("downside_scenario_pct", "band_4w"),
    ("mid_term_view_pct",     "band_3m"),
    ("long_term_target_pct",  "band_1y"),
)


def _apply_volatility_anchor(res: dict, anchor: dict) -> dict:
    """AI가 낸 전망 수치를 실측 관측 범위(구간별 |수익률| p95 × 1.15) 안으로 강제 교정한다.

    프롬프트로 "밴드 기준으로 쓰라"고 지시해도 모델은 종종 -25% 같은 근거 없는 극단값을
    낸다. 지시가 아니라 코드로 잘라야 실제로 막힌다. 잘린 필드는 volatility_anchor.clamped에
    남겨 UI가 "AI 원값이 조정됐다"고 밝힐 수 있게 한다.
    """
    if not isinstance(res, dict) or not anchor:
        return res
    clamped = []
    for field, band_key in _ANCHOR_FIELD_BANDS:
        limit = anchor.get(band_key)
        if not limit or field not in res:
            continue
        hit, fixed = _clamp_pct_text(res.get(field), float(limit))
        if hit:
            clamped.append({"field": field, "before": str(res.get(field)), "after": fixed, "limit_pct": limit})
            res[field] = fixed
    # basis 라벨 교차검증 — 자기신고라 어긋난다. 실측: AI가 upside를 밴드 p90 그대로 적고도
    # "촉매반영: HBM 점유율 확대"라고 라벨링한 사례 확인. 수치가 밴드 값과 사실상 같으면
    # 그건 정의상 기저율이므로, 라벨을 코드가 바로잡는다(클램프와 같은 철학 — 지시가 아니라 강제).
    _obs = {"upside_scenario_pct": anchor.get("obs_4w"), "downside_scenario_pct": anchor.get("obs_4w")}
    for field, st in _obs.items():
        bkey = field.replace("_pct", "_basis")
        if not st or field not in res or bkey not in res:
            continue
        try:
            nums = re.findall(r'[-+]?\d+(?:\.\d+)?', str(res.get(field)))
            if not nums:
                continue
            v = abs(float(nums[0]))
        except Exception:
            continue
        band_vals = [st.get("typical"), st.get("p90"), st.get("p95")]
        if any(b and abs(v - float(b)) <= 0.15 for b in band_vals):
            if not str(res.get(bkey) or "").startswith("기저"):
                res[bkey] = "기저 (실측 변동폭 값과 동일 — AI가 촉매반영이라 적었으나 시스템이 교정)"

    res["volatility_anchor"] = {**anchor, "clamped": clamped}
    if clamped:
        print(f"[anchor] 변동성 밴드 초과 {len(clamped)}건 교정: "
              + ", ".join(f"{c['field']} {c['before']}→{c['after']}" for c in clamped))
    return res


def analyze_sell_timing(ticker: str, name: str, avg_price: float, current_price: float, market: str = "KR", buy_reason: str = "", owner: str = "") -> dict:
    """평단가 기준 AI 매도 타이밍 분석. 최초 매수 사유가 있으면 논리 유효성 + 그 사유 유형의 내 과거 승률도 반영."""
    pnl_pct = (current_price - avg_price) / avg_price * 100 if avg_price > 0 else 0

    # 내 매수 사유 유형의 과거 성과(승률) — AI가 '이 유형은 내가 잘 못 맞춘다' 등을 고려하도록 주입
    reason_perf_line = ""
    if str(buy_reason).strip():
        try:
            from db import load_buy_reason_performance, _BUY_REASON_BUCKETS
            bmap = {b["label"]: b for b in (load_buy_reason_performance(owner or None).get("buckets") or [])}
            rl = str(buy_reason).lower()
            matched = []
            for label, kws in _BUY_REASON_BUCKETS:
                if any(k in rl for k in kws) and label in bmap:
                    b = bmap[label]
                    matched.append(f"'{label}' 유형 내 과거 승률 {b['win_rate']}%(평균 {b['avg_return']}%·{b['n']}건)")
            if matched:
                reason_perf_line = "[내 과거 성과 참고] " + " · ".join(matched)
        except Exception:
            pass
    sign = "+" if pnl_pct >= 0 else ""
    if market == "KR":
        avg_str = f"{int(avg_price):,}원"
        cp_str  = f"{int(current_price):,}원"
    else:
        avg_str = f"${avg_price:.2f}"
        cp_str  = f"${current_price:.2f}"

    # 자체 ML 상승확률 — 물타기/청산 판단에 통계적 근거 주입 (v3.109.0)
    ml_line, ml_probas = _ml_win_context(ticker)

    prompt = f"""당신은 개인 투자자의 실전 포트폴리오를 관리하는 전문 트레이딩 어드바이저입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.

[보유 종목 현황]
종목: {name} ({ticker})
평단가: {avg_str}
현재가: {cp_str}
현재 수익률: {sign}{pnl_pct:.2f}%
{("최초 매수 선정이유(투자자 본인 작성): " + str(buy_reason).strip()) if str(buy_reason).strip() else "최초 매수 선정이유: (작성 안 됨)"}
{reason_perf_line}
{ml_line}
{("★ 위 자체 ML 확률을 매도 판단에 반영하세요: 7일 확률이 40% 미만이면 '반등 기대 물타기'를 강하게 억제하고 청산·비중축소 쪽으로 기울이고, 55% 이상이면 보유/추가매수 논리의 통계적 근거로 언급하세요. 단 ML은 기술적 지표 기반이므로 펀더멘털 훼손 여부 판단(아래 원칙)이 항상 우선입니다." if ml_line else "")}

구글 검색으로 {name}({ticker})의 최신 뉴스, 차트 흐름, 수급 동향, 거시경제 변수를 파악하세요.
위 투자자가 보유 중인 포지션 기준으로, 지금 매도하는 것이 좋은지, 기다려야 하는지, 타이밍을 어떻게 잡아야 하는지 분석하세요.
[손절 vs 보유 판단 원칙 — 매우 중요] 단순히 많이 떨어졌다는 이유만으로 손절하지 마세요. (1) 실적·성장성·산업 전망 등 펀더멘털과 미래 가치가 여전히 살아있으면 급락은 오히려 분할매수/보유 기회일 수 있습니다. (2) 반대로 미래 가치·논리가 훼손(실적 악화·구조적 악재·추세 붕괴)됐다면 손실이 작아도 손절이 맞습니다. → 손절 결정은 '하락폭'이 아니라 '미래 가치 훼손 여부'로 판단하고, stop_loss·reason에 그 근거를 명확히 적으세요.
{("★ 위 '최초 매수 선정이유'가 지금도 유효한지 반드시 검증하세요. 그 이유(예: 돌파·실적·테마·수급)가 깨졌으면 매도/물타기 금지 쪽으로, 여전히 살아있으면 보유/추가매수 쪽으로 판단을 기울이고, thesis_check에 그 판정과 근거를 적으세요. 또한 '[내 과거 성과 참고]'가 주어졌고 그 유형의 승률이 낮다면(예: 50% 미만) 더 보수적으로(빠른 청산 우선, 물타기 자제) 판단하고 reason에 그 점을 언급하세요." if str(buy_reason).strip() else "")}
또한 **추가 매수(물타기)로 평단가를 낮추는 전략이 타당한지**, 타당하다면 어느 가격에·어느 평단까지 낮추고 그 평단 기준으로 언제 매도하면 좋은지도 함께 제시하세요.

[가격대 다각도 평가 — 매우 중요] '현재 수익률(평단 대비 손익 {sign}{pnl_pct:.1f}%)'은 '매수 타이밍'의 결과일 뿐, 지금 가격이 싼지 비싼지와는 별개입니다. 그 숫자(−15%든 −5%든)에 휘둘리지 말고 현재 '가격 자체'를 ①밸류에이션(PER/PBR·이익) ②52주 위치·주요 지지/저항 ③최신 이슈·업황 ④외국인·기관 수급 등 여러 각도로 평가해 '저평가/적정/고평가 구간'인지 판정하고 price_zone에 적으세요.

[일관성 원칙 — 매우 중요] 펀더멘털이 동일하다면 같은 종목은 '더 낮은 가격'이 추가매수에 '더 유리'합니다. 따라서 −15%(저점)에선 손절을 권하다가 −5%로 회복하자 추가매수를 권하는 식의 모순된 판단을 절대 하지 마세요. 추매가 타당한 종목이면 '더 쌌을 때(더 큰 하락)'를 오히려 더 적극적인 기회로 봐야 하고, 반대로 손절이 맞다면 회복했어도 추매가 아니라 비중축소가 맞습니다. 즉 손절/추매 방향은 '현재 손익률'이 아니라 '가치 대비 가격대 + 펀더멘털 훼손 여부'로 일관되게 결정하세요.

[추가 매수(물타기) 판단 원칙 — 매우 중요]
- 추가 매수는 (1) 상승 논리(펀더멘털·수급·기술적 지지)가 여전히 유효하고 (2) 명확한 지지선 부근일 때만 "추천" 또는 "조건부"로 제시하세요.
- 실적 악화·추세 붕괴·악재 등으로 매수 논리가 훼손됐다면 "물타기 금지"로 명확히 말하고 add_buy_price는 빈 문자열로 두세요. 단순히 "내렸으니 더 사라"는 무지성 물타기는 절대 금지입니다.

반드시 아래 JSON 형식으로만 응답하세요 (마크다운 백틱 없이):
{{
  "verdict": "즉시 매도 | 분할 매도 | 보유 유지 | 추가 매수 고려",
  "price_zone": "현재 '가격대' 자체를 다각도(밸류·52주위치·지지/저항·이슈·수급)로 본 평가 — '저평가 구간/적정 구간/고평가 구간' 중 하나로 시작하고 근거 1~2문장. 평단 대비 손익률과 무관하게 '가격 자체' 기준으로 판단",
  "thesis_check": "최초 매수 선정이유가 지금도 유효한지 판정 — '유효/약화/훼손' 중 하나로 시작하고, 그 이유(예: 돌파가 실패함, 실적이 꺾임, 테마가 식음 등)를 1~2문장으로. 매수 사유가 없으면 빈 문자열",
  "timing": "구체적인 매도 타이밍 — 오늘 장 마감 전 / 다음 저항선 도달 시 / 실적 발표 전 등 구체 조건",
  "reason": "판단 근거 — 현재 수익률 상황, 차트 기술적 위치, 최신 뉴스·이슈, 수급 흐름을 종합 (마크다운 불릿 3~4줄)",
  "target_exit": "권장 매도 목표가 또는 청산 트리거 조건 (구체적 가격 또는 이벤트)",
  "stop_loss": "★ 손절가 — 이 가격이 깨지면 손실 확정·청산하라는 구체적 가격(직전 지지선/주요 이탈선 기준). 현재가 대비 손절폭(%)도 함께. 손익비 관점에서 반드시 제시",
  "risk": "보유 지속 시 주의해야 할 핵심 리스크 1~2문장",
  "add_buy_verdict": "추가매수 추천 | 조건부 추가매수 | 물타기 금지",
  "add_buy_price": "추가 매수 권장 가격 — 숫자만(단위·기호 없이). 지지선 부근의 구체 가격. 금지면 빈 문자열",
  "add_buy_reason": "추가매수(또는 금지) 판단 근거 — 지지선·펀더멘털·수급 근거 1~2문장",
  "target_avg_price": "추가 매수로 도달 권장하는 목표 평단가 (구체 가격). 금지면 빈 문자열",
  "post_avg_exit": "평단을 낮춘 뒤 권장 매도 타이밍·목표가 — 새 평단 기준 본전/수익 구간을 어디서 어떻게 청산할지 (구체 조건)"
}}"""

    try:
        # 검색 그라운딩이라 느림 + 한적한 종목은 더 오래 → 90초 타임아웃으로 무한 대기 방지.
        # 검색 그라운딩은 가끔 JSON 아닌 응답(서두 텍스트·인용)을 줘서 파싱 실패 → 1회 재시도(할당량 초과는 즉시 중단).
        res = None
        _last = None
        for _attempt in range(2):
            try:
                response = _call_llm(prompt, use_search=True, temperature=0.4, timeout_sec=90)
                res = _parse_json_response(response)
                break
            except Exception as _pe:
                _last = _pe
                if any(k in str(_pe) for k in ("QUOTA", "429", "RESOURCE_EXHAUSTED")):
                    raise
        if res is None:
            raise _last or ValueError("no_response")
        # 평단 계산은 AI에 맡기지 않고 Python으로 정확히: 추가매수 비율별 평단·손익분기 표 생성
        if isinstance(res, dict) and "error" not in res:
            if ml_probas:
                res["ml_win_proba"] = ml_probas   # {"d3": %, "d7": %, "d20": %} — UI 배지용
            import re as _re
            def _num(x):
                s = _re.sub(r"[^0-9.\-]", "", str(x or ""))
                try:
                    return float(s) if s not in ("", "-", ".", "-.") else None
                except Exception:
                    return None
            add_p = _num(res.get("add_buy_price"))
            allow = "금지" not in str(res.get("add_buy_verdict", ""))
            if add_p and add_p > 0 and avg_price > 0 and allow:
                table = []
                for label, r in [("현재 수량의 +50%", 0.5), ("현재 수량의 +100%(동일)", 1.0)]:
                    new_avg = (avg_price + add_p * r) / (1 + r)
                    be = (new_avg - current_price) / current_price * 100 if current_price > 0 else None
                    table.append({
                        "label": label,
                        "add_ratio": r,
                        "new_avg": int(round(new_avg)) if market == "KR" else round(new_avg, 2),
                        "breakeven_pct": round(be, 2) if be is not None else None,  # 현재가에서 본전까지 필요한 상승률
                    })
                res["avg_down_table"] = table
                res["avg_down_note"] = "추가매수 비율별 도달 평단가와, 그 평단 본전까지 현재가에서 필요한 상승률(%)"
        return res
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return {"error": "API 할당량 초과 — 잠시 후 다시 시도하세요."}
        return {"error": _friendly_error(e)}


def generate_stock_report(ticker, current_price, change_pct):
    """
    선택한 주식의 세력 수급 등급 및 타점을 분석하여 JSON 객체로 반환합니다.
    """
    # [v3.148.1] 현재가 방어 — 프론트가 시세 로딩 전에 호출하면 current_price가 0/빈값으로
    # 들어오고, 아래 Override가 그대로 곱해 타점이 전부 "$0.00"으로 나온다(실측: IONQ·DD).
    # KR 경로에는 이 가드가 있었는데 US에만 없었다. 먼저 서버에서 직접 조회해 복구하고,
    # 그래도 못 구하면 KR과 동일하게 분석을 중단한다 — $0 타점을 사용자에게 보여주는 것보다
    # "가격을 못 가져왔다"고 말하는 편이 정직하다.
    try:
        current_price = float(current_price or 0)
    except (TypeError, ValueError):
        current_price = 0.0
    if current_price <= 0:
        for _src in ("toss", "yf"):
            try:
                if _src == "toss":
                    import toss_api
                    current_price = float(toss_api.get_price(str(ticker).upper()) or 0)
                else:
                    from data import get_us_stock_detail
                    current_price = float((get_us_stock_detail(str(ticker).upper()) or {}).get("price") or 0)
            except Exception:
                current_price = 0.0
            if current_price > 0:
                print(f"[us report] {ticker} 현재가 미전달 → {_src}에서 복구: ${current_price}")
                break
    if current_price <= 0:
        return {
            "rating": "분석 오류",
            "buy_target": "-", "sell_target": "-", "stop_loss": "-",
            "analysis": "현재가를 가져오지 못했습니다. 시세가 표시된 뒤 다시 시도해주세요.",
        }
    # [RAG 영문 실시간 뉴스 피드 강제 주입]
    news_txt = _fetch_target_news_us(f"{ticker} stock", limit=5)
    if not news_txt or "No recent target" in news_txt:
        news_txt = f"Current Price of {ticker} is ${current_price} ({change_pct}%)."

    # [yfinance 재무 팩트시트 + 재무 국면] — AI가 재무를 추측하지 않고 실데이터로 판단하게 주입
    factsheet_section = ""
    try:
        from fundamental_phase import build_us_factsheet
        _fs = build_us_factsheet(ticker)
        if _fs:
            factsheet_section = "\n" + _fs + "\n"
    except Exception:
        pass

    # 자체 ML 상승확률 — rating·단기전망에 통계적 근거 주입 (v3.109.0)
    ml_line, ml_probas = _ml_win_context(ticker)
    ml_section = ("\n" + ml_line + "\n") if ml_line else ""

    # 정량 근거 팩 + 실측 변동폭 (v3.138.0). US는 use_search=False라 뉴스 5건 외에
    # 판단 재료가 사실상 없었다 — 실측 지표를 채워 '근거 없는 전망'을 구조적으로 막는다.
    evidence_block, anchor = _build_evidence_pack(ticker, "US")

    prompt = f"""
당신은 월스트리트 전문 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
현재 {ticker}의 주가는 ${current_price} ({change_pct}%)입니다.

[실시간 최신 영문 뉴스 팩트시트 (RAG)]
{news_txt}
{evidence_block}
{factsheet_section}{ml_section}
[재무 팩트시트 활용 지침] 위 팩트시트가 있으면 재무 수치(FCF·영업이익 추이·EV/EBITDA)를 지어내지 말고 그 값을 근거로 쓰고, '재무 국면' 분류를 long_term_analysis와 key_issues에 반드시 반영하세요(순환 바닥 vs 구조적 쇠퇴 구분).

[분석 원칙 — 양방향 균형과 근거 명시]
1. 결론을 먼저 정하지 마십시오. 상승 근거와 하락 근거를 각각 최소 2개씩 찾아 나열한 뒤, 어느 쪽이 더 무거운지 판정하고 그 이유를 밝히십시오.
2. 낙관 편향과 비관 편향은 둘 다 오류입니다. 근거 없는 장밋빛 전망도, 근거 없이 수치를 깎아내리는 것도 금지합니다. 하락을 제시하려면 그 하락을 지지하는 관측된 데이터를 반드시 함께 제시하십시오.
3. 위 [뉴스 팩트시트]·[정량 근거 팩]·[재무 팩트시트]에 실제로 주어진 수치만 사실로 인용하십시오. 주어지지 않은 수치(구체적 실적치·컨센서스·목표주가 등)를 지어내지 말고, 모르면 "확인 불가"라고 적으십시오.
4. 데이터가 판단에 불충분하면 rating을 '중간추천'으로 두고 무엇이 부족한지 밝히십시오. 재료가 없는 상태에서 억지로 방향을 정하지 마십시오.

⚠️ [최우선 검증 단계] 분석 전 반드시 구글 검색으로 티커 '{ticker}'가 실제 NYSE/NASDAQ/AMEX 상장 회사인지 확인하세요.
- 검색어: "{ticker} stock company name NYSE NASDAQ"
- 확인한 실제 회사명을 'verified_name'에 기재하세요.
- 확인한 회사가 분석 맥락과 다르거나 확인 불가 시 'ticker_mismatch': true 설정.

제공된 실시간 영문 뉴스 팩트 및 최신 정보를 바탕으로 분석하되 반드시 아래 JSON 형식으로만 응답하세요:
{{
  "verified_name": "확인한 티커 {ticker}의 실제 회사명",
  "ticker_mismatch": false,

  "rating": "단기 트레이딩 등급 (매우 강력 추천 / 추천 / 중간추천 / 비추천 / 매우 비추천)",

  "key_issues": "현재 이 종목에 영향을 주는 핵심 이슈·변수 2~3가지 (마크다운 불릿. 긍정·부정 모두 포함, 실적·수급·매크로 등 구체적 수치와 함께)",

  "expectation_cycle": "기대감(심리) 사이클 단계 — 뉴스·검색 기반. '초기 기대 / 확산 / 과열 / 소멸 / 무관심' 중 하나 + 한 줄 근거(어떤 내러티브·촉매가 기대를 만드는지)",
  "hold_verdict": "보유 관점 종합 판단 — 위 '재무 국면'(펀더)과 '기대감 사이클'을 교차해 1~2문장. 예: '확산 단계 + 순환 바닥 회복 → 중기 보유 매력' / '과열 + 구조적 쇠퇴 → 보유 부적합(단타 영역)'. ⚠️ 기대감 과열·소멸이면 보유보다 차익·회피로 냉정히 판단(높은 기대감≠매수).",

  "evidence": "이 리포트가 실제로 근거로 삼은 데이터를 불릿 3~6개로 나열. 각 줄은 '- 항목명 값 → 해석' 형식. 예: '- RSI 73.3 → 과매수권, 추격 진입 불리' / '- 볼린저 %b 102.7% → 상단밴드 이탈' / '- 뉴스: 4분기 가이던스 하향'. ⚠️ 위에 주어진 데이터에 없는 항목은 절대 적지 마세요. 근거가 3개도 안 되면 부족하다는 사실 자체를 적으세요.",

  "short_term_view_pct": "근 시일(1~4주) 예상 주가 변동률 — [실측 변동폭]의 4주 '통상' 범위가 기본, 확인된 촉매가 있을 때만 '큰 움직임'까지 (예: +5~+8% 또는 -6~-10%)",
  "short_term_view_price": "단기 예상 도달 가격대 (달러 단위)",
  "short_term_view_reason": "이 전망의 구체적 근거 — [정량 근거 팩]의 항목명과 수치를 반드시 1개 이상 그대로 인용하고, 뉴스·실적을 덧붙여 2~3문장",

  "buy_target": "매수 적정 구간 가이드라인 (rating이 추천/매우 강력 추천이면 시스템이 현재가 ±1%로 자동 교정, 그 외 등급이면 '관망'으로 대체됨)",
  "sell_target": "단기 목표가 가이드라인 (추천/매우 강력 추천이면 시스템이 +6%로 자동 교정)",
  "stop_loss": "손절가 가이드라인 (추천/매우 강력 추천이면 시스템이 -2%로 자동 교정)",

  "mid_term_view_pct": "중기(1~3개월) 예상 변동률 — % 기호 없이 순수 숫자만. [실측 변동폭]의 3개월 '통상' 범위가 기본값이며, 벗어나려면 mid_term_view_condition에 그 이유를 적을 것",
  "mid_term_view_price": "중기 예상 가격대 (달러 단위, 시스템이 mid_term_view_pct로 자동 계산)",
  "mid_term_view_condition": "이 중기 전망의 핵심 변수 또는 catalyst (상승·하락 모두 가능, 구체적인 이벤트·조건)",

  "analysis": "종합 단타 전략 (최신 뉴스, 차트 패턴, 진입 근거 등 마크다운 상세)",
  "historical_pattern_analysis": "유사 과거 패턴(프랙탈) 1~2개, 당시 결과 비교 (마크다운)",

  "long_term_rating": "중장기 등급 (적극 매수 / 분할 매수 / 관망 / 비중 축소 / 전량 매도)",
  "long_term_period": "권장 투자 기간",
  "long_term_target": "중장기 목표가 가이드라인 (달러 단위, 시스템이 long_term_target_pct로 자동 계산)",
  "long_term_target_pct": "중장기 예상 수익/손실률 — % 기호 없이 순수 숫자만. [실측 변동폭]의 1년 '통상' 범위가 기본값. 펀더멘털 근거 없이 그 범위를 넘기지 말 것",
  "long_term_analysis": "매크로 사이클·펀더멘털 중장기 분석 (마크다운 상세)",
  "upside_scenario_pct": "긍정 시나리오 작동 시 단기 최대 상승률 — [실측 변동폭] 4주 '큰 움직임' 수준이 상한선 (% 기호 없이 숫자만, 예: 8.5)",
  "upside_scenario_basis": "이 수치의 출처를 둘 중 하나로 명시. '기저' = 특정 촉매·악재 없이 이 종목의 통상 변동폭을 그대로 쓴 경우(=위 실측 변동폭 값). '촉매반영: <무엇>' = 확인된 재료·악재 때문에 기저에서 벗어난 경우, 그 근거를 함께. ⚠️ 실측 변동폭 값을 그대로 적었다면 반드시 '기저'라고 쓰세요 — 이걸 촉매반영이라고 하면 거짓입니다.",
  "upside_scenario_reason": "이 상승폭을 정당화하는 촉매를 먼저 명시하고, 그 다음 돌파 타점 대응 전략 (1~2문장)",
  "downside_scenario_pct": "부정 시나리오 작동 시 단기 최대 하락률 — [실측 변동폭] 4주 '큰 움직임' 수준이 하한선. 관측된 악재 없이 큰 음수를 쓰지 말 것 (음수 숫자만, 예: -4.5)",
  "downside_scenario_basis": "이 수치의 출처를 둘 중 하나로 명시. '기저' = 특정 촉매·악재 없이 이 종목의 통상 변동폭을 그대로 쓴 경우(=위 실측 변동폭 값). '촉매반영: <무엇>' = 확인된 재료·악재 때문에 기저에서 벗어난 경우, 그 근거를 함께. ⚠️ 실측 변동폭 값을 그대로 적었다면 반드시 '기저'라고 쓰세요 — 이걸 촉매반영이라고 하면 거짓입니다.",
  "downside_scenario_reason": "이 하락폭을 정당화하는 관측된 악재·지표를 먼저 명시하고(특정 악재가 없으면 '악재 없음, 변동성 기준'이라고 적을 것), 그 다음 지지선 대응법 (1~2문장)"
}}

!! [수치 산정 주의] 타점(buy/sell/stop) 및 중장기 목표가는 시스템이 실시간 현재가 기반으로 강제 덮어쓰기(Override) 하므로, AI는 논리적 근거 확보에 집중하세요.

!! [수치 산정 기준 — 실측 변동폭 앵커] 위 [실측 변동폭]이 이 종목이 과거에 실제로 움직인 범위입니다. 모든 전망 수치는 그 범위를 기준으로 잡으십시오.
 - 기본값은 '통상' 범위입니다. 확인된 촉매·악재가 있을 때만 '큰 움직임'까지 갑니다.
 - 관성적으로 +15%/+30%를 쓰는 것도, 근거 없이 극단값을 쓰는 것도 똑같이 오답입니다.
 - 범위를 크게 벗어난 수치는 시스템이 자동으로 잘라냅니다. 잘리지 않으려면 근거를 본문에 명시하십시오.

!! [딥링크] 종목 언급 시 반드시 '종목명(티커)' 형식: Apple(AAPL), NVIDIA(NVDA) 등
"""
    try:
        # use_search=True (v3.138.1) — 사전 주입 뉴스 5건만으로는 근거가 얇았다.
        # hybrid 라우팅에서 이 플래그가 엔진을 가르므로, False였을 때 US 리포트만 검색 없는
        # gpt-4o-mini로 새고 있었다(실측: 출력 813토큰, 팩트시트 오독, MA20 -0.8%에서
        # -6~-10% 하락을 도출하는 비약). True로 두면 Gemini + 구글 검색 그라운딩으로 간다.
        # 대가는 지연시간 약 9초 → 24초. 비용은 실측상 거의 동일(OpenAI web_search 도구 요금 때문).
        response = _call_llm(prompt, use_search=True, temperature=0.7, max_output_tokens=6000, thinking=True)
        res = _parse_json_response(response)

        # AI가 객체가 아닌 배열/문자열 등 비정상 형식으로 응답한 경우 오류 dict 반환 (이후 .get 크래시 방지)
        if not isinstance(res, dict):
            return {
                "rating": "분석 오류",
                "buy_target": "-", "sell_target": "-", "stop_loss": "-",
                "analysis": "AI 응답 형식 오류입니다 (예상과 다른 형식). 잠시 후 다시 시도해주세요.",
            }
        if ml_probas:
            res["ml_win_proba"] = ml_probas

        # 실측 변동폭을 넘는 전망 수치를 잘라낸다 (타점 계산이 이 값을 쓰므로 Override보다 먼저).
        res = _apply_volatility_anchor(res, anchor)   # 자체 ML 상승확률 — UI 배지용

        # [Python Override - Conditional & No-Fallback - 동적 하이브리드 타점 적용]
        try:
            cp = float(current_price)
            rating = str(res.get("rating", ""))

            # AI 예측 단기 목표 수익률 파싱 (short_term_view_pct)
            try:
                import re
                raw_pct = str(res.get("short_term_view_pct", "6.0"))
                # 숫자(소수점 포함) 모두 추출
                pct_nums = [float(n) for n in re.findall(r'[-+]?\d*\.\d+|\d+', raw_pct)]
                gain = sum(pct_nums) / len(pct_nums) if pct_nums else 6.0
                if gain <= 0: gain = 6.0 # 음수나 0이 오면 기본값 6.0% 적용
            except Exception:
                gain = 6.0
            
            # AI 예측 손절선 (기대 수익 비율의 1/3 수준으로 합리적 하방 리스크 조절)
            loss = -max(2.0, min(gain * 0.4, 8.0))

            # 조건부 단기 타점: 추천/매우 강력 추천일 때만 계산
            if rating in ("추천", "매우 강력 추천"):
                res["buy_target"] = f"${cp * 0.97:.2f} ~ ${cp:.2f} (1~3% 분할 눌림목 매수)"
                res["sell_target"] = f"${cp * (1 + gain / 100):.2f} (+{gain:.1f}%)"
                res["stop_loss"]   = f"${cp * (1 + loss / 100):.2f} ({loss:.1f}%)"
            else:
                res["buy_target"] = "관망 (진입 타점 없음)"
                res["sell_target"] = "단타 진입 불가"
                res["stop_loss"]   = "단타 진입 불가"

            # 노-폴백 중기 목표가: AI 수익률 숫자 → 실제 가격 환산
            try:
                mid_pct = float(str(res.get("mid_term_view_pct", "")).strip().replace("%", "").replace("+", ""))
                sign = "+" if mid_pct >= 0 else ""
                res["mid_term_view_price"] = f"${cp * (1 + mid_pct / 100):.2f} ({sign}{mid_pct:.1f}%)"
            except Exception:
                res["mid_term_view_price"] = "AI 수익률 산정 불가 (재분석 요망)"

            # 노-폴백 장기 목표가
            try:
                lt_pct = float(str(res.get("long_term_target_pct", "")).strip().replace("%", "").replace("+", ""))
                sign = "+" if lt_pct >= 0 else ""
                res["long_term_target"] = f"${cp * (1 + lt_pct / 100):.2f} ({sign}{lt_pct:.1f}%)"
            except Exception:
                res["long_term_target"] = "AI 수익률 산정 불가 (재분석 요망)"

            # ── [추가] 양방향 시나리오별 평행 우주 타점 및 가이드 자동 계산 (USD) ──
            try:
                import re
                raw_up = str(res.get("upside_scenario_pct", "15.0"))
                up_pct = float(re.findall(r'[-+]?\d*\.\d+|\d+', raw_up)[0]) if re.findall(r'[-+]?\d*\.\d+|\d+', raw_up) else 15.0
                if up_pct < 0: up_pct = -up_pct
                res["upside_scenario_price"] = f"${cp * (1 + up_pct / 100):.2f}"
                
                raw_down = str(res.get("downside_scenario_pct", "-10.0"))
                down_pct = float(re.findall(r'[-+]?\d*\.\d+|\d+', raw_down)[0]) if re.findall(r'[-+]?\d*\.\d+|\d+', raw_down) else -10.0
                if down_pct > 0: down_pct = -down_pct
                res["downside_scenario_price"] = f"${cp * (1 + down_pct / 100):.2f}"
            except Exception:
                res["upside_scenario_price"] = "AI 가격 산정 불가"
                res["downside_scenario_price"] = "AI 가격 산정 불가"

        except Exception:
            pass

        return res
    except Exception as e:
        msg = _friendly_error(e)
        return {
            "rating": "분석 오류",
            "buy_target": "-", "sell_target": "-", "stop_loss": "-",
            "analysis": msg
        }


def discover_hot_day_trading_stock(context=""):
    """
    Google Search Grounding으로 실시간 마켓을 검색해 오늘 가장 유망한 단타 종목 1개를 발굴합니다.
    """
    prompt = f"""
    당신은 가상의 주식 트레이딩 교육 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지. 본 분석은 실제 투자 권유가 아니라 교육적 목적으로만 사용합니다.
    지금 즉시 구글 검색 Top gainers, Unusual volume, premarket movers 등을 활용하여 오늘 미국 주식 시장에서 '가장 강한 세력 수급(거래량 급증)'이 들어온 가장 유망한 단타용 종목 딱 1개만 발굴하세요.

    [오늘의 주도 섹터(테마) 참고 자료]:
    {context}
    (위 참고 자료가 있다면 해당 주도 섹터에 해당 종목 중 세력이 진입한 종목을 찾고, 없다면 구글 검색으로 직접 찾으세요.)

    !! [유망 종목 선정 기준 - 반드시 지킬 것] !!
    1. **파동 초입(Breakout) 종목 타겟팅:** 이미 하루에 20~30% 올라서 고점인 종목에 늦게 들어가는 것은 위험 행위입니다.
       **실제 급등 뉴스 재료가 있고, 주요 이동평균선을 상향 돌파하며 '거래량이 급격히 늘기 시작한 초입'**에 있는 종목을 발굴하세요.
    2. **중소형주 우선 선택:** 시가총액이 작은 종목은 오늘 실질적인 재료와 수급으로 5% 이상의 변동성이 기대되면 추천해도 좋습니다.
    3. **이익 목표:** 하루에 최소 **5% ~ 10%의 변동성(이익 구간)**을 노릴 수 있는 잠재력을 갖추어야 합니다.
    4. **세력 수급 파악:** 해당 종목의 세력(기관/고래) 자금이 '지금 막 들어오기 시작하는지', 차트와 뉴스를 분석하세요.

    !! [타점 산정 기준] !!
    종목을 선정했다면 반드시 구글 검색을 통해 해당 종목의 **'오늘 현재 실시간 주가(Current Price)'**를 파악하세요.
    현재가를 기준으로 하루 5~10% 이익을 노릴 수 있는 실질적인 진입가(Buy Target)와 목표가(Sell Target), 그리고 칼같은 손절가(Stop Loss)를 산정하세요.

    ⚠️ [필수 검증] 발굴한 종목의 티커가 실제로 NYSE/NASDAQ에 상장되어 오늘 거래 중인지 구글 검색으로 반드시 확인하세요.
    - 검색어: "[티커] stock price today NYSE NASDAQ"
    - 확인된 실제 회사명을 'verified_name'에 기재하세요.
    - 오늘 실제로 거래 중임이 확인되면 'ticker_verified': true, 확인 불가 시 'ticker_verified': false.

    반드시 아래 JSON 형식으로만 응답하세요.
    {{
      "ticker": "티커 (예: SOUN, SMCI, PLTR 등 중소형 변동성 주식)",
      "verified_name": "구글 검색으로 확인한 실제 회사명",
      "ticker_verified": true,
      "name_kr": "종목명",
      "buy_target": "매수 적정 구간 가이드라인 (시스템이 현재가 기준 ±1% 자동 교정 예정)",
      "sell_target": "목표가 가이드라인 (시스템이 +6% 자동 교정 예정)",
      "stop_loss": "손절가 가이드라인 (시스템이 -2% 자동 교정 예정)",
      "reasoning": "선정 이유: 1) 세력 수급(거래량 급증) 근거, 2) 차트/모멘텀 분석, 3) 관련 재료 (마크다운 포맷으로 주요 포인트이 있게 상세하게 작성)"
    }}

    ⚠️ [수치 산정 주의] 최종 타점은 시스템이 실시간 현재가를 재조회하여 강제 덮어쓰기 하므로, AI는 최적의 종목 발굴 논리에만 집중하세요.
    """
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.8)
        res = _parse_json_response(response)

        # [Python Override - Hallucination Prevention]
        ticker = res.get("ticker")
        if ticker:
            try:
                is_kr = str(ticker).isdigit()
                cp = 0
                if is_kr:
                    from data_kr import get_kr_stock_price
                    kr_data = get_kr_stock_price(ticker)
                    if kr_data and kr_data.get("price", 0) > 0:
                        cp = float(kr_data["price"])
                else:
                    from data import get_us_stock_data
                    df_prices = get_us_stock_data([ticker])
                    if not df_prices.empty:
                        for _, row in df_prices.iterrows():
                            if row["심볼"] == ticker:
                                cp = float(row["현재가($)"])
                
                if cp > 0:
                    curr_sym = "₩" if is_kr else "$"
                    if is_kr:
                        res["buy_target"] = f"{curr_sym}{int(cp * 0.99):,} ~ {curr_sym}{int(cp * 1.01):,} 이하"
                        res["sell_target"] = f"{curr_sym}{int(cp * 1.06):,} (+6%)"
                        res["stop_loss"] = f"{curr_sym}{int(cp * 0.98):,} (-2%)"
                    else:
                        res["buy_target"] = f"{curr_sym}{cp * 0.99:.2f} ~ {curr_sym}{cp * 1.01:.2f} 이하"
                        res["sell_target"] = f"{curr_sym}{cp * 1.06:.2f} (+6%)"
                        res["stop_loss"] = f"{curr_sym}{cp * 0.98:.2f} (-2%)"
                else:
                    res["buy_target"] = "시세 조회 실패 (수동 확인 권장)"
                    res["sell_target"] = "시세 조회 실패"
                    res["stop_loss"] = "시세 조회 실패"
            except Exception:
                res["buy_target"] = "시세 조회 중 오류"

        return res
    except Exception as e:
        return {
            "ticker": "N/A",
            "name_kr": "오류",
            "reasoning": _friendly_error(e),
            "buy_target": "-", "sell_target": "-", "stop_loss": "-"
        }


def _compute_prebreakout_signals(volume_rank: list, change_rank: list) -> tuple:
    """
    거래량/등락률 랭킹 데이터에서 급등 직전 후보군을 추출하고,
    상위 후보에 대해 분봉 기반 기술적 시그널을 계산합니다.
    반환: (prebreakout_with_signals, already_done)
    """
    from data_kr import get_kr_prebreakout_signal

    prebreakout  = []
    already_done = []
    seen = set()

    def _chg(s):
        return float(s.get("등락률(%)", 0) or 0)

    for s in (volume_rank or []):
        code = str(s.get("종목코드", ""))
        if not code or code in seen:
            continue
        seen.add(code)
        if _chg(s) > 8:
            already_done.append(s)
        elif _chg(s) >= -2:
            prebreakout.append(s)

    for s in (change_rank or []):
        code = str(s.get("종목코드", ""))
        if not code or code in seen:
            continue
        seen.add(code)
        if _chg(s) > 8:
            already_done.append(s)
        elif 1 <= _chg(s) <= 8:
            prebreakout.append(s)

    # 상위 6종목에 분봉 시그널 계산 — 병렬 호출 (순차 최대 60초 → 병렬 최대 15초)
    from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as _FutTimeout
    enriched = []
    candidates = prebreakout[:6]
    _FALLBACK_SIG = {"signal_score": 0, "signal_label": "-", "vol_accel": 0}
    _pool = ThreadPoolExecutor(max_workers=6)
    try:
        fut_map = {
            _pool.submit(get_kr_prebreakout_signal, str(s.get("종목코드", ""))): s
            for s in candidates
        }
        try:
            for fut in as_completed(fut_map, timeout=15):
                s = fut_map[fut]
                try:
                    sig = fut.result()
                except Exception:
                    sig = _FALLBACK_SIG
                enriched.append({**s, "_signal": sig})
        except _FutTimeout:
            # 15초 내 완료된 것만 사용, 나머지는 fallback
            done_stocks = {id(fut_map[f]) for f in fut_map if f.done()}
            for s in candidates:
                if id(s) not in done_stocks:
                    enriched.append({**s, "_signal": _FALLBACK_SIG})
    finally:
        _pool.shutdown(wait=False)  # 미완료 스레드를 기다리지 않고 즉시 반환

    # 시그널 점수 높은 순 정렬
    enriched.sort(key=lambda x: x["_signal"].get("signal_score", 0), reverse=True)
    # 시그널 미계산 종목 뒤에 붙임
    enriched += prebreakout[6:]

    return enriched, already_done


def _attach_kr_intraday(res: dict) -> dict:
    """[v3.190.0] 최종 픽에 **당일 5분봉 상태**를 붙인다 — 이 보드는 당일~단타용이다.

    [왜] 분봉 시그널은 후보 상위 6종목에만 계산해 AI에게 참고로 보여줄 뿐이었고
    (_compute_prebreakout_signals의 prebreakout[:6]), AI가 고른 **최종 픽**은 그 점수를
    달고 나오지 않았다. 핫섹터·수급·구글검색으로 고른 종목은 계산조차 안 됐다 —
    2026-09-16 무림P&P가 정확히 그 경우다.
    그래서 어느 경로로 뽑혔든 최종 3종목에 대해 여기서 다시 계산한다(픽당 1콜).

    붙는 값: signal_score(0~5)·signal_label·vol_accel·vol_ratio·consol_break·
             above_ma·candle_seq·day_high·day_low·vwap
    장 시작 전/마감 후에는 당일 봉이 없어 조용히 건너뛴다(그때는 붙일 상태가 없다).
    """
    picks = res.get("picks") if isinstance(res, dict) else None
    if not isinstance(picks, list):
        return res
    try:
        from data_kr import get_kr_prebreakout_signal
    except Exception as e:
        print(f"[picks intraday] 모듈 로드 실패: {e}")
        return res

    for p in picks:
        code = str(p.get("code") or "").strip().zfill(6)
        if not code.isdigit() or code == "000000":
            continue
        try:
            sig = get_kr_prebreakout_signal(code) or {}
        except Exception as e:
            print(f"[picks intraday] {code} 시그널 실패: {e}")
            continue
        if not sig.get("day_high"):
            continue                      # 장중 데이터 없음 — 붙일 상태가 없다
        p["intraday"] = {
            "signal_score": sig.get("signal_score", 0),
            "signal_label": sig.get("signal_label", ""),
            "vol_accel":    sig.get("vol_accel", 0),
            "vol_ratio":    sig.get("vol_ratio", 0),
            "consol_break": bool(sig.get("consol_break")),
            "above_ma":     bool(sig.get("above_ma")),
            "candle_seq":   bool(sig.get("candle_seq")),
            "day_high":     sig.get("day_high"),
            "day_low":      sig.get("day_low"),
            "vwap":         sig.get("vwap"),
        }
    return res


def _recent_range_kr(code: str, period: str = "3mo") -> tuple[float, float] | None:
    """국내 종목의 최근 실거래 범위 (저가 최솟값, 고가 최댓값). 못 구하면 None.

    [왜 퍼센트가 아니라 범위인가] 진입가가 현재가보다 **낮은 건 정상이다** — 눌림목
    대기가 그렇다(1,000원 종목에 900원 대기). 대칭 ±N% 규칙은 그 정상적인 타점을
    오류로 몰면서, 정작 진짜 문제는 못 걸러낸다.
    실제로 틀린 타점의 공통점은 "최근에는 존재한 적 없는 가격"이었다:
      무림P&P  3개월 1,415~1,960 인데 진입 4,020 (1년 범위엔 있다 — 작년 가격)
      대한항공 3개월 23,950~30,900 인데 진입 21,900 (1년 범위엔 있다 — 작년 가격)
    반대로 눌림목 타점은 최근 저가 근처라 이 범위 안에 들어온다. 그래서 범위로 본다.
    """
    try:
        from data_kr import get_kr_daily_chart
        df = get_kr_daily_chart(str(code).strip().zfill(6), period=period)
        if df is None or getattr(df, "empty", True):
            return None
        cols = {str(c).lower(): c for c in df.columns}
        lo_col = cols.get("low") or cols.get("close")
        hi_col = cols.get("high") or cols.get("close")
        if not lo_col or not hi_col:
            return None
        lo, hi = float(df[lo_col].min()), float(df[hi_col].max())
        return (lo, hi) if lo > 0 and hi >= lo else None
    except Exception as e:
        print(f"[picks range] {code} 범위 조회 실패: {e}")
        return None


def _pick_num(v) -> float | None:
    """AI가 준 숫자 필드를 float으로. 못 읽으면 None — 0으로 대체하지 않는다.

    "4,020" · "4020원" · "$63.0" 같은 표기가 실제로 온다. 0/음수도 None으로 본다
    (가격·타점에 0은 값이 아니라 결측이다).
    """
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        return f if f > 0 else None
    try:
        import re as _re
        s = _re.sub(r"[^0-9.\-]", "", str(v))
        if not s or s in ("-", ".", "-."):
            return None
        f = float(s)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _resolve_kr_quote(code: str) -> dict:
    """국내 종목 하나의 현재가·등락률을 소스 체인으로 확정한다 — {price, change_pct} 또는 {}.

    [왜] 픽의 등락률이 비면 프론트가 0으로 대체해 '보합'처럼 보였다. 실제로는
    "값을 못 구했다"인데 화면에는 ▼0.00%(하락)로 찍혔다. 종전 보정은 FDR 단발
    호출이라 FDR이 실패하면(ETF 누락·네트워크) 거기서 끝났다.

    체인 순서:
      1. 네이버 실시간 폴링 — 초 단위. KIS가 코스닥에 보합(0%)을 주는 함정을 피한다.
      2. get_kr_stock_price — 내부적으로 KIS → 토스 → FDR → yfinance.
    둘 다 실패하면 빈 dict. 호출부는 **0으로 채우지 말고 필드를 비워둬야 한다** —
    0은 '보합'이라는 거짓 정보이고, 없음은 없음으로 보여야 한다.
    """
    code = str(code or "").strip().zfill(6)
    if not code.isdigit() or code == "000000":
        return {}

    try:                                   # 1차: 네이버 실시간
        from data_kr import get_kr_realtime_price
        rt = get_kr_realtime_price(code) or {}
        if rt.get("price"):
            return {"price": float(rt["price"]), "change_pct": float(rt.get("change_pct") or 0.0)}
    except Exception as e:
        print(f"[picks quote] 네이버 실시간 실패 {code}: {e}")

    try:                                   # 2차: KIS → 토스 → FDR → yfinance
        from data_kr import get_kr_stock_price
        d = get_kr_stock_price(code) or {}
        if d.get("price"):
            return {"price": float(d["price"]), "change_pct": float(d.get("change_pct") or 0.0)}
    except Exception as e:
        print(f"[picks quote] 현재가 체인 실패 {code}: {e}")

    return {}


def _resolve_us_quote(ticker: str) -> dict:
    """US 종목 하나의 현재가·등락률 — {price, change_pct} 또는 {}.

    get_us_stock_price_kis가 KIS→yfinance 폴백을 이미 갖고 있으므로 거래소만 순회한다.
    KR과 마찬가지로 실패 시 빈 dict — 0으로 메우지 않는다.
    """
    ticker = str(ticker or "").strip().upper()
    if not ticker:
        return {}
    try:
        from data_kr import get_us_stock_price_kis
    except Exception:
        return {}
    for exch in ("NASDAQ", "NYSE", "AMEX"):
        try:
            d = get_us_stock_price_kis(ticker, exch) or {}
            if d.get("price", 0) and float(d["price"]) > 0:
                return {"price": float(d["price"]), "change_pct": float(d.get("change_pct") or 0.0)}
        except Exception:
            continue
    return {}


def _sanity_check_picks(res: dict, price_map: dict | None = None) -> dict:
    """[v3.171.0] AI가 낸 타점을 실제 현재가와 대조해 검증·보정한다.

    [왜] 프롬프트가 "구글 검색으로 현재가 확인 후" 타점을 잡으라고 지시하던 탓에,
    오늘 크게 움직인 종목은 검색에 잡히는 며칠 전 가격으로 타점이 계산됐다.
    실측(2026-09-10): 흥구석유(024060)가 하루 +20.7% 급등해 14,590원인데,
    타점·목표가가 현재가와 크게 벌어져 있었다. 목표가가 현재가보다 낮은 경우도 생긴다.

    지시문은 고쳤지만 모델이 어길 수 있으므로 여기서 한 번 더 막는다.
    - current_price·change_pct는 실제 시세로 덮어쓴다(우리가 정확한 값을 갖고 있다).
    - entry가 현재가에서 ±15%를 벗어나면 신뢰할 수 없는 값이므로 flag를 세운다.
    - target이 현재가 이하면 목표가로서 의미가 없으므로 flag를 세운다.
    flag가 선 픽은 제거하지 않고 표시만 한다 — 조용히 지우면 왜 사라졌는지 알 수 없다.
    """
    picks = res.get("picks") if isinstance(res, dict) else None
    if not isinstance(picks, list):
        return res

    if price_map is None:
        price_map = {}
        for p in picks:
            code = str(p.get("code") or "").strip()
            if code and code.isdigit():
                q = _resolve_kr_quote(code)
                if q:
                    price_map[code.zfill(6)] = q

    def _quote(code: str) -> dict:
        """price_map 항목을 {price, change_pct}로 정규화.
        예전 호출부가 code→float(가격)만 담아 넘길 수 있어 두 형태를 모두 받는다."""
        v = price_map.get(code)
        if isinstance(v, dict):
            return v
        if v:
            return {"price": float(v)}
        return {}

    for p in picks:
        # [v3.188.1] 숫자 필드를 먼저 float으로 정규화한다.
        # AI는 "4,020"처럼 쉼표 낀 문자열을 돌려줄 때가 있고(db.save_realtime_picks가
        # 같은 이유로 _f()를 둔다), 종전 _f는 float("4,020")에서 ValueError로 None이 돼
        # **그 픽의 괴리 경고를 통째로 건너뛰었다**. 프론트도 문자열을 못 읽어 —로 비웠다.
        for _k in ("entry", "entry_limit", "target", "stop", "current_price", "change_pct"):
            if _k in p:
                _v = _pick_num(p.get(_k))
                if _v is None:
                    p.pop(_k, None)        # 못 읽는 값은 0으로 두지 말고 없앤다
                else:
                    p[_k] = _v

        code = str(p.get("code") or "").strip().zfill(6)
        q = _quote(code)
        real = float(q.get("price") or 0)
        if real <= 0:
            continue
        p["current_price"] = real          # 실제 시세로 확정
        # 등락률도 같은 소스에서 함께 확정한다 — 현재가만 덮어쓰고 등락률은 AI 값을
        # 남겨두면 둘이 다른 시점을 가리킨다(2026-09-08 상한가를 -23%로 읽은 사고의 형태).
        if q.get("change_pct") is not None:
            p["change_pct"] = q["change_pct"]
        warns = []

        def _f(key):
            v = _pick_num(p.get(key))
            return v if (v is not None and v > 0) else None

        entry, target, stop = _f("entry"), _f("target"), _f("stop")

        # 진입가 검증 — **당일 장중 범위**로 본다. 이 보드는 당일~단타용이고,
        # 며칠~몇 달짜리 잣대(일봉 지지선·3개월 범위)는 시간축이 어긋난다.
        # 당일 저가 -3% ~ 당일 고가 +3%를 정상으로 본다:
        #   · 아래 여유 3% = 아직 안 온 눌림목 대기 자리(정상적인 단타 타점)
        #   · 위   여유 3% = 박스권 상단 돌파 진입
        # 이 밖이면 오늘 이 종목의 이야기가 아니다(2026-09-16 무림P&P 진입 4,020원).
        intra = p.get("intraday") or {}
        d_lo, d_hi = intra.get("day_low"), intra.get("day_high")
        if entry is not None and d_lo and d_hi:
            if entry < d_lo * 0.97 or entry > d_hi * 1.03:
                warns.append(
                    f"매수타점 {entry:,.0f}원이 당일 장중 범위"
                    f"({d_lo:,.0f}~{d_hi:,.0f}원) 밖 — 당일 단타 타점이 아님"
                )
        elif entry is not None:
            # 장 시작 전/마감 후 — 당일 봉이 없어 당일 축으로 볼 수 없다.
            # 그때만 성긴 그물로 '작년 가격'만 거른다(눌림목 오탐 방지로 범위 ±5%).
            rng = _recent_range_kr(code)
            if rng:
                lo, hi = rng
                if entry < lo * 0.95 or entry > hi * 1.05:
                    warns.append(
                        f"매수타점 {entry:,.0f}원이 최근 3개월 거래범위"
                        f"({lo:,.0f}~{hi:,.0f}원) 밖 — 과거 주가일 가능성 (장외 시간 판정)"
                    )

        if target is not None and entry is not None and target <= entry:
            warns.append("목표가가 매수타점 이하")
        if stop is not None and entry is not None and stop >= entry:
            warns.append("손절가가 매수타점 이상")
        if warns:
            p["price_warning"] = " · ".join(warns)
    return res


def generate_realtime_picks(
    market_data: dict,
    volume_rank: list,
    change_rank: list,
    hot_sectors: list = None,
    investor_rank: list = None,
) -> dict:
    """
    테마·수급·기술적 시그널을 종합한 AI 종목 발굴.

    동작 방식:
    1. 거래량 랭킹 + 등락률 랭킹에서 이미 급등한 종목(>8%) 제거
    2. 남은 후보군의 5분봉 데이터로 기술적 시그널 계산
    3. 오늘의 핫 섹터·대장주 컨텍스트와 교차 분석
    4. AI가 구글 검색으로 재료·수급·테마 흐름 확인 후 최종 3종목 선정
       → 각 종목마다 테마 내 포지션, 섹터 단계, 대장주 정보 포함
    """
    kospi  = market_data.get("KOSPI",  {})
    kosdaq = market_data.get("KOSDAQ", {})

    prebreakout, already_done = _compute_prebreakout_signals(volume_rank, change_rank)

    def _chg(s):
        return float(s.get("등락률(%)", 0) or 0)

    def _fmt_candidate(s):
        chg   = _chg(s)
        vol   = s.get("거래량", "")
        price = s.get("현재가", "")
        vol   = f"{vol:,}주" if isinstance(vol, int) else str(vol)
        price = f"₩{price:,}" if isinstance(price, int) else str(price)
        mkt   = f"[{s['시장']}]" if "시장" in s else ""
        sig   = s.get("_signal", {})
        score = sig.get("signal_score", "-")
        label = sig.get("signal_label", "")
        accel = sig.get("vol_accel", 0)
        accel_str = f"거래량가속 {accel:.1f}x" if accel > 0 else ""
        signal_str = f"  ▶ 패턴점수:{score}/5 | {label}" if label and label != "-" else ""
        return (
            f"- {s.get('종목명','')} ({s.get('종목코드','')}) {mkt} "
            f"등락률 {chg:+.2f}%, 현재가 {price}, 거래량 {vol}"
            + (f"\n{signal_str}" if signal_str else "")
        )

    pb_lines  = [_fmt_candidate(s) for s in prebreakout[:8]] or ["- 데이터 없음"]
    # [v3.171.0] 6개로 자르던 것을 15개로. 급등 종목이 많은 날에는 목록이 잘려
    # +20% 종목이 '진입 불가'에 안 들어가고 후보처럼 취급되는 일이 생겼다(흥구석유 사례).
    sur_lines = [
        f"- {s.get('종목명','')} ({s.get('종목코드','')}): {_chg(s):+.1f}% (진입 금지)"
        for s in already_done[:15]
    ]

    # ── AI가 고를 수 있는 모든 종목의 현재가를 미리 확보 ──────────────────
    #
    # [왜] 종목을 고를 수 있는 경로가 넷인데(급등직전 후보군 / 핫섹터 핵심코드 /
    # 수급 상위 / 구글검색) 현재가가 붙는 건 첫 번째뿐이었다. 나머지는 코드와 이름만
    # 주면서 "우선 고려하세요"라고 권하기까지 했다. 가격 앵커가 없으니 모델은 기억
    # 속 과거 주가로 타점을 만들었다.
    #   실측(2026-09-16): 무림P&P(009580) 현재가 1,724원인데 진입 4,020원(+132%).
    #   실측(2026-09-14): 대한항공(003490) 현재가 29,850원인데 진입 21,900원(-26.6%).
    #   둘 다 from_search=0 — 구글검색이 아니라 가격 없는 후보 목록에서 고른 것이다.
    # FDR StockListing 벌크(0.6초, 전종목)라 KIS·토스 요청 한도를 쓰지 않는다.
    _anchor: dict[str, dict] = {}
    try:
        _codes = set()
        for _hs in (hot_sectors or [])[:6]:
            for _c in (_hs.get("hot_codes") or [])[:5]:
                _c = str(_c).strip().zfill(6)
                if _c.isdigit() and _c != "000000":
                    _codes.add(_c)
        for _iv in (investor_rank or [])[:8]:
            _c = str(_iv.get("종목코드", "")).strip().zfill(6)
            if _c.isdigit() and _c != "000000":
                _codes.add(_c)
        if _codes:
            from data_kr import get_kr_prices_bulk, get_kr_code_to_name_map
            _anchor = get_kr_prices_bulk(tuple((c, c + ".KS") for c in sorted(_codes))) or {}
            _c2n = get_kr_code_to_name_map() or {}
            for _c, _d in _anchor.items():
                if _d.get("name") in (None, "", _c):
                    _d["name"] = _c2n.get(_c, _c)
    except Exception as _ae:
        print(f"[picks anchor] 후보 현재가 확보 실패(무시): {_ae}")

    def _anchor_str(code: str) -> str:
        """후보 줄에 붙일 '현재가 ₩1,724 (+3.53%)'. 못 구하면 명시적으로 표시한다 —
        비워두면 모델이 그 빈칸을 또 기억으로 메운다."""
        d = _anchor.get(str(code).strip().zfill(6))
        if not d or not d.get("price"):
            return "현재가 확인불가(선정 금지)"
        return f"현재가 ₩{int(d['price']):,} ({float(d.get('change_pct') or 0):+.2f}%)"

    # ── 핫 섹터 컨텍스트 구성 ──────────────────────────────────────────────
    hot_sector_block = ""
    if hot_sectors:
        lines = []
        for hs in hot_sectors[:6]:
            kw    = hs.get("keyword", "")
            score = hs.get("hot_score", 0)
            reason= hs.get("reason", "")
            news  = hs.get("news_title", "")
            codes  = "\n      ".join(
                f"{_anchor.get(str(c).strip().zfill(6), {}).get('name', c)}({c})  {_anchor_str(c)}"
                for c in (hs.get("hot_codes") or [])[:5]
            )
            stage  = hs.get("sector_stage", "")
            leader = hs.get("leader_name", "")
            lines.append(
                f"  [{kw}] 점수:{score}/10  단계:{stage if stage else '?'}"
                + (f"  대장주:{leader}" if leader else "")
                + f"\n    이유: {reason}"
                + (f"\n    뉴스: {news}" if news else "")
                + (f"\n    핵심코드:\n      {codes}" if codes else "")
            )
        hot_sector_block = (
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🔥 [오늘의 핫 섹터 현황 — 테마 연동 기준으로 종목 선정]\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            + "\n".join(lines)
            + "\n\n"
            "→ 위 핫 섹터의 추종주 중 아직 덜 오른 종목도 우선 후보로 고려하세요.\n"
            "→ 대장주가 확인된 경우, 추종주의 테마 포지션(선도추종주/후발추종주)을 파악하세요.\n"
        )

    # ── 외국인·기관 순매수 상위 ──────────────────────────────────────────
    investor_block = ""
    if investor_rank:
        inv_lines = [
            f"  - {iv.get('종목명','')}({iv.get('종목코드','')})  {_anchor_str(iv.get('종목코드',''))}  "
            f"외국인:{iv.get('외국인순매수',0):+,}주  기관:{iv.get('기관순매수',0):+,}주"
            for iv in investor_rank[:8]
        ]
        if inv_lines:
            investor_block = (
                "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "💰 [오늘 외국인·기관 순매수 상위 종목]\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                + "\n".join(inv_lines)
                + "\n→ 수급이 강한 종목은 기술적 시그널이 약해도 우선 고려하세요.\n"
            )

    # ── 최신 찌라시/뉴스 컨텍스트 구성 (The Link Fetcher) ───────────────────
    news_block = ""
    try:
        from news_fetcher import get_latest_market_news
        kr_news = get_latest_market_news(market="KR", limit=3)
        if kr_news:
            n_lines = [f"- 헤드라인: {n['headline']}\n  본문 요약: {n['body']}" for n in kr_news]
            news_block = (
                "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📰 [실시간 텔레그램 뉴스 및 찌라시 (The Link Fetcher)]\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                + "\n\n".join(n_lines)
                + "\n→ 최신 재료 파악 시 위 뉴스를 우선적으로 참고하여 테마/급등 원인을 분석하세요.\n"
            )
    except Exception:
        pass

    prompt = f"""당신은 10년 경력의 한국 주식시장 스캘핑·단타 트레이더이자 테마·세력 추적 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색으로 오늘의 뉴스·공시·외국인/기관 수급 흐름, 테마 흐름을 파악하세요.

[현재 시장]
KOSPI : {kospi.get('index',0):,.2f}  ({kospi.get('change_pct',0):+.2f}%)
KOSDAQ: {kosdaq.get('index',0):,.2f}  ({kosdaq.get('change_pct',0):+.2f}%)
{hot_sector_block}{investor_block}{news_block}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📊 [실시간 측정된 급등 직전 시그널 후보군]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
(패턴점수 높을수록 급등 직전 상태. 등락률 8% 미만 = 아직 진입 가능)
{chr(10).join(pb_lines)}

{"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" if sur_lines else ""}
{"❌ [이미 급등 완료 — 진입 불가 목록]" if sur_lines else ""}
{chr(10).join(sur_lines)}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📚 [급등 직전 종목의 실증적 패턴 사전] ← 이 기준으로 판단하세요
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

▶ 당일 수분~수십분 내 급등 패턴:
  1. 거래량 가속 돌파 (Volume Acceleration Breakout)
     - 최근 15~30분 거래량이 직전 동일 시간 대비 3배 이상 갑자기 터짐
     - 주가는 아직 1~5% 상승에 그쳤지만 거래량이 먼저 급증 = 세력 진입 초기
     - 실제 패턴: 거래량 폭발 → 주가 가속 급등 (수분~10분 시차)

  2. 박스권 돌파 + 거래량 (Consolidation Breakout)
     - 수십분~수시간 좁은 박스권에서 횡보하다가 상단 저항선 돌파
     - 돌파 시 거래량이 박스권 내 평균의 2배 이상 = 세력이 저항을 뚫는 것
     - 돌파 직후 1봉이 핵심 진입 타이밍 (추격 금지)

  3. 눌림목 반등 + 거래량 확인 (Pullback with Volume Confirmation)
     - 급등 후 자연스런 눌림목(2~5% 조정) → 지지선에서 반등
     - 반등 시 거래량이 눌림목 구간보다 많으면 재진입 기회
     - 스캘핑: 지지선 +0.3~0.5% 위에서 매수

  4. 5분봉 연속 양봉 + 거래량 증가 (Consecutive Bullish Candles)
     - 3봉 이상 연속 양봉이면서 각 봉의 거래량이 이전 봉보다 증가
     - 매도 압력 없이 매수세 지속 = 추가 상승 가능성 높음
     - 4번째 봉 시작 시 진입하면 리스크/리워드 유리

  5. VWAP 돌파 + 재테스트 성공 (VWAP Breakout & Retest)
     - 장중 VWAP(당일 평균 가중치 가격) 위로 돌파 후 눌려서 VWAP 재테스트
     - VWAP이 지지로 작동하면서 반등 = 기관 매수 우위
     - 매수: VWAP 재테스트 성공 확인 후

▶ 1~2일 후 급등 패턴:
  1. 장 마감 전 거래량 폭발 (End-of-Day Volume Spike)
     - 오후 2:30~3:20 사이 거래량이 전일 같은 시간대의 3배 이상
     - 세력이 내일 상승을 위한 물량 매집 중 = 다음날 갭상승 또는 장 초반 급등
     - 이 패턴은 당일보다 다음날 오전 9:00~9:30 사이 진입이 유리

  2. 거래량 점진적 증가 + 주가 횡보 (Accumulation Pattern)
     - 3~5일간 거래량이 조금씩 늘면서 주가가 좁은 범위에서 횡보
     - "바닥 다지기" = 세력 매집 완료 단계, 곧 급등 가능
     - 횡보 범위 상단 돌파 시 진입

  3. 뉴스/공시 발생 + 초기 반응 미흡 (Catalyst Lag Effect)
     - 긍정적 뉴스나 공시가 나왔는데 주가가 5% 미만 상승에 그침
     - 시장이 아직 뉴스를 소화하지 못한 상태 = 다음날 추가 상승 가능
     - 조건: 뉴스의 임팩트가 실질적(실적 개선, 수주, M&A 등)이어야 함

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[선정 기준 — 반드시 준수]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
❌ 절대 금지: 현재 등락률 10% 이상 종목 (이미 급등 완료, 진입 불가)
✅ 필수 조건:
   · 위 패턴 사전 중 최소 1개 이상 해당, 또는 수급·테마 흐름이 강력한 종목
   · 구글 검색으로 오늘 실제 재료(뉴스/공시/테마/수급) 확인 필수
   · 현재 등락률 0%~8% 사이 종목 우선
   · 후보 목록에 없어도 구글 검색에서 패턴 일치 종목 발굴 가능
   · 핫 섹터가 있으면 해당 섹터의 추종주 중 아직 덜 움직인 종목도 우선 고려

🔍 테마 연동 분석 (각 픽에 대해 반드시 수행):
   · 이 종목이 속한 섹터/테마에서 오늘 대장주가 누구인지 확인
   · 대장주 대비 이 종목의 위치 파악 (이미 같이 올랐나, 아직 후행하나)
   · 섹터 단계 판단 (초기 형성/확산/과열/냉각)
   · 세력(외국인·기관)의 현재 유입/이탈 방향 확인
   · 역사적으로 이 패턴에서 이 종목 또는 유사 종목이 어떻게 움직였는지 참조

🎯 타점 산정 (⚠️ 현재가는 **위 목록에 적힌 값**을 그대로 쓰세요. 검색으로 다시 확인하지 마세요 —
   검색에는 며칠 전 기사 가격이 잡혀 오늘 급등한 종목의 타점이 통째로 어긋납니다.
   검색은 재료·테마 파악에만 쓰세요.
   ⛔ 기억에 있는 주가를 쓰지 마세요. 후보군·핫섹터 핵심코드·수급 상위 **모든 목록의
      모든 종목에 현재가가 적혀 있습니다**. 적힌 값 외의 가격대로 타점을 만들면 안 됩니다.
   ⛔ '현재가 확인불가(선정 금지)'라고 적힌 종목은 선정하지 마세요.
   ✅ 진입가가 현재가보다 **낮은 것은 정상입니다** — 눌림목 대기가 그렇습니다
      (현재가 1,000원에 진입 900원). 억지로 현재가에 붙이지 마세요.
   ⛔ 다만 그 가격은 **최근 몇 달 안에 실제로 거래된 가격대**여야 합니다. 현재가의 2배나
      절반 같은 값은 눌림목이 아니라 당신이 떠올린 작년 주가입니다.
      (실제 사고: 현재가 1,733원인 종목에 진입 4,020원 — 그건 작년 가격이었습니다.)
   ⛔ 진입가가 현재가보다 **높다면 +5% 이내**로만 잡으세요. 그 이상은 추격매수입니다):
   · 매수 타점: 패턴별 최적 진입가 (위 패턴 기준 + 테마 연동 고려)
   · 목표가: 매수가 대비 +3%~+8% (테마 확산 중이면 +10%까지 설정 가능)
   · 손절가: 매수가 대비 -2% (칼손절)

반드시 아래 JSON만 반환 (백틱·설명 없이):
{{
  "market_condition": "상승장 또는 하락장 또는 혼조세",
  "market_comment": "오늘 시장 한 문장 요약",
  "picks": [
    {{
      "rank": 1,
      "code": "종목코드 6자리",
      "name": "종목명",
      "from_search": false,
      "theme": "핵심 테마 1~2개 (섹터명 기준)",
      "pattern": "해당하는 급등 직전 패턴명 (예: 거래량가속돌파, 박스권돌파, 눌림목반등, 테마추종 등)",
      "reason": "패턴 근거 + 오늘 재료 + 테마 연동 이유 + 진입 근거 (3~4줄)",
      "current_price": 현재가_숫자,
      "change_pct": 현재_등락률_숫자,
      "entry": 매수타점_숫자,
      "entry_limit": 추격매수_금지선_숫자_이_가격_이상_진입_불가,
      "target": 목표가_숫자,
      "stop": 손절가_숫자,
      "urgency": "즉시진입 또는 눌림목대기 또는 내일장초반",
      "horizon": "당일스캘핑 또는 1~2일스윙",
      "position": "대장주 또는 선도추종주 또는 후발추종주",
      "theme_stage": "초기 형성 또는 확산 또는 과열 또는 냉각",
      "leader_name": "이 테마의 오늘 대장주 종목명",
      "supply_signal": "세력 강하게 유입 또는 기관 매집 또는 외국인 매집 또는 관망 또는 이탈",
      "theme_linkage": "대장주와의 연동 설명 + 이 종목이 왜 다음 타자인지 1~2문장"
    }}
  ]
}}

⚠️ 자가검증 (반드시 수행):
① change_pct ≥ 10%인 종목이 있으면 교체하세요.
② 위 '급등 직전 시그널 후보군' 목록에 없는 종목을 선택했다면 해당 픽의 'from_search': true로 설정하고 reason에 구글 검색 근거를 명시하세요.
③ code가 실제 KRX 6자리 코드인지 확인하세요 (숫자 6자리 형식).
④ 각 픽의 entry가 그 종목의 최근 몇 달 주가 흐름 안에 있는 값인지 확인하세요.
   현재가보다 낮은 눌림목 타점은 정상입니다. 하지만 현재가의 1.5배를 넘거나 0.6배 미만이면
   최근 가격대가 아니라 과거 주가입니다 — 위 목록의 현재가를 다시 읽고 전부 재계산하거나,
   목록에 없는 종목이면 그 픽을 버리세요.
⑤ stop < entry < target 순서인지 확인하세요. 목표가·손절가는 **현재가가 아니라 매수타점**
   기준입니다 — 눌림목 대기 픽은 목표가가 현재가보다 낮을 수도 있고, 그건 정상입니다."""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.35)
        result = _parse_json_response(response)

        # 종목명-코드 정합성 교정 — AI가 name/code를 잘못 짝짓는 경우(예: '한국정보공학'에
        # 다른 코드)가 있어, KRX 코드→이름 맵으로 name을 코드 기준 강제 일치시키고
        # 실재하지 않는 코드(AI 허구)는 드롭한다. (시나리오의 _fix_kr_stock_names와 동일 정책)
        try:
            from data_kr import get_kr_code_to_name_map
            _code_map = get_kr_code_to_name_map()
            if isinstance(result, dict) and _code_map:
                _kept = []
                for p in result.get("picks", []) or []:
                    code = str(p.get("code", "")).strip().zfill(6)
                    if code.isdigit() and len(code) == 6:
                        real = _code_map.get(code)
                        if real:
                            p["code"] = code
                            p["name"] = real          # 코드 기준 이름 교정
                            _kept.append(p)
                        # KRX에 없는 코드면 허구 → 드롭
                    else:
                        _kept.append(p)               # 비정상 형식은 보존(후속 로직 처리)
                result["picks"] = _kept
        except Exception:
            pass

        # 현재가/등락률을 실시간 랭킹 데이터로 덮어쓰기 — AI가 구글검색으로 채우는 값이
        # 누락/부정확해 PicksBoard에 현재가·등락률이 안 뜨던 문제 보정.
        # 여기서 확정한 시세는 _resolved에 모아 _sanity_check_picks로 넘긴다 —
        # 같은 종목을 두 번 조회하면 토스/KIS 요청 한도(429)만 축낸다.
        _resolved: dict[str, dict] = {}
        try:
            price_map: dict[str, dict] = {}
            for s in (list(volume_rank or []) + list(change_rank or []) +
                      list(prebreakout or []) + list(already_done or [])):
                code = str(s.get("종목코드", "")).strip().zfill(6)
                if not code or code == "000000":
                    continue
                pm = price_map.setdefault(code, {})
                pr = s.get("현재가")
                cg = s.get("등락률(%)")
                if pr not in (None, "", 0) and "price" not in pm:
                    pm["price"] = pr
                if cg not in (None, "") and "chg" not in pm:
                    pm["chg"] = cg

            if isinstance(result, dict):
                for p in result.get("picks", []) or []:
                    code = str(p.get("code", "")).strip().zfill(6)
                    pm = price_map.get(code)
                    if pm and "price" in pm and "chg" in pm:
                        p["current_price"] = pm["price"]
                        p["change_pct"]    = pm["chg"]
                        _resolved[code] = {"price": float(pm["price"]),
                                           "change_pct": float(pm["chg"] or 0)}
                        continue
                    # 랭킹에 없거나(검색으로 고른 종목) 등락률이 빈 경우 → 소스 체인으로 재조회.
                    # [v3.188.0] 종전에는 FDR 단발이라 FDR이 실패하면 등락률이 없는 채로 나갔고,
                    # 프론트가 그걸 0으로 대체해 ▼0.00%(거짓 보합)로 표시됐다.
                    q = _resolve_kr_quote(code)
                    if q:
                        p["current_price"] = q["price"]
                        p["change_pct"]    = q["change_pct"]
                        _resolved[code]    = q
                    elif pm and "price" in pm:
                        p["current_price"] = pm["price"]   # 가격만이라도 살린다(등락률은 비운 채)
        except Exception:
            pass

        # [v3.190.0] 당일 5분봉 상태를 최종 픽에 먼저 붙인다 — 아래 검증이 이 값을 쓴다.
        try:
            result = _attach_kr_intraday(result)
        except Exception as _ie:
            print(f'[picks intraday] 부착 실패(무시): {_ie}')

        # [v3.171.0] 산출된 타점을 실제 시세와 대조해 검증·보정 (흥구석유 사례)
        try:
            result = _sanity_check_picks(result, _resolved or None)
        except Exception as _se:
            print(f'[picks sanity] 검증 실패(무시): {_se}')

        return result
    except Exception as e:
        return {"error": _friendly_error(e), "picks": []}


def generate_kr_stock_report(stock_code: str, name: str, price_data: dict, investor_data: list, pattern_context: str | None = None):
    """국내 주식 AI 수급 분석 및 단타 타점 리포트"""
    # 호출부(프론트)가 investor_data를 비워 보내와도 여기서 직접 채운다.
    # 이게 없으면 프롬프트의 '세력분석' 필드를 수급 데이터 0인 채로 쓰게 되어 창작이 된다.
    if not investor_data:
        try:
            from data_kr import get_kr_investor_trend
            investor_data = get_kr_investor_trend(str(stock_code).strip().zfill(6)) or []
        except Exception as e:
            print(f"[kr report] {stock_code} 수급 조회 실패: {e}")
            investor_data = []

    if investor_data:
        rows = investor_data[:5]                      # 최신 5영업일
        est = any(r.get("_estimated") for r in rows)   # 네이버 폴백(추정치) 여부
        lines = [f"  {r.get('날짜', '?')}  종가 {int(r.get('종가') or 0):,}원({float(r.get('등락률') or 0):+.2f}%)"
                 f"  외국인 {int(r.get('외국인') or 0):+,}주 / 기관 {int(r.get('기관') or 0):+,}주"
                 f" / 개인 {int(r.get('개인') or 0):+,}주" for r in rows]
        cum_f = sum(int(r.get("외국인") or 0) for r in rows)
        cum_i = sum(int(r.get("기관") or 0) for r in rows)
        investor_summary = ("\n[💰 수급 — 최근 " + str(len(rows)) + "영업일 투자자별 순매수]\n"
                            + "\n".join(lines)
                            + f"\n  → {len(rows)}일 누적: 외국인 {cum_f:+,}주 / 기관 {cum_i:+,}주"
                            + f" (합산 {cum_f + cum_i:+,}주)"
                            + ("\n  ⚠️ 기관·개인 수치는 조회 불가로 0이고 외국인은 보유율 변화 기반 추정치입니다. "
                               "이 경우 수급을 단정하지 말고 '수급 데이터 제한적'이라고 명시하세요." if est else ""))
    else:
        investor_summary = ("\n[💰 수급] 조회 실패 — 수급 데이터가 없습니다. 세력분석에서 외국인·기관 "
                            "흐름을 추측해 서술하지 말고 '수급 데이터 확인 불가'라고 적으세요.")

    cp = price_data.get('price', 0)
    if not cp:
        return {
            "rating": "분석 오류",
            "buy_target": "-", "sell_target": "-", "stop_loss": "-",
            "세력분석": "-",
            "analysis": "가격 데이터를 가져오지 못했습니다. 종목 코드와 네트워크 상태를 확인해주세요."
        }

    pattern_section = ""
    try:
        from db import load_pattern_profile
        profile = load_pattern_profile()
        win_rate    = profile.get("win_rate_pct", 0) if profile else 0
        trade_count = profile.get("total_trades", 0) if profile else 0
        if profile and not pattern_context and win_rate >= 50 and trade_count >= 15:
            ind = _get_trade_indicators(stock_code, "")
            match_score = _score_stock_against_profile(ind, profile)
            rsi_val = ind["daily"].get("rsi")
            vol_r = ind["daily"].get("volume_ratio")
            ma_align = ind["daily"].get("ma_aligned")
            win_rsi = (profile.get("win") or {}).get("rsi") or {}
            pattern_context = (
                f"패턴 매칭 점수: {match_score}점"
                + (f" / RSI: {rsi_val}" if rsi_val is not None else "")
                + (f" / 거래량 비율: {vol_r}배" if vol_r is not None else "")
                + (" / MA 정배열" if ma_align else "")
                + f" | 내 과거 승률: {profile.get('win_rate_pct')}% / 평균수익: {profile.get('avg_profit_pct')}%"
                + (f" / 내 승리 RSI 구간: {win_rsi.get('p25','?')}~{win_rsi.get('p75','?')}" if win_rsi else "")
            )
    except Exception:
        pass

    if pattern_context:
        pattern_section = f"""
[📊 내 매매 패턴 데이터 — 단기 분석에만 반영 (중장기 분석에는 적용하지 마세요)]
{pattern_context}
단기 진입 타당성 판단 시 매칭 점수와 내 승리 패턴 조건 일치 여부를 언급하세요.
중장기 분석(long_term_analysis)에는 이 데이터를 사용하지 마세요.
"""

    # [DART·KIS 재무 팩트시트 + 재무 국면] — AI가 재무를 추측하지 않고 실데이터로 판단하게 주입
    factsheet_section = ""
    try:
        from fundamental_phase import build_kr_factsheet
        _fs = build_kr_factsheet(stock_code)
        if _fs:
            factsheet_section = "\n" + _fs + "\n"
    except Exception:
        pass

    # 자체 ML 상승확률 — rating·단기전망에 통계적 근거 주입 (v3.109.0)
    ml_line, ml_probas = _ml_win_context(stock_code)
    ml_section = ("\n" + ml_line + "\n") if ml_line else ""

    # 정량 근거 팩 + 실측 변동폭 (v3.138.0) — 추측 대신 계산된 수치를 판단 재료로 준다
    evidence_block, anchor = _build_evidence_pack(stock_code, "KR")

    prompt = f"""
당신은 한국 주식시장 전문 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
{pattern_section}{ml_section}
[분석 원칙 — 양방향 균형과 근거 명시]
1. 결론을 먼저 정하지 마십시오. 상승 근거와 하락 근거를 각각 최소 2개씩 찾아 나열한 뒤, 어느 쪽이 더 무거운지 판정하고 그 이유를 밝히십시오.
2. 낙관 편향과 비관 편향은 둘 다 오류입니다. 근거 없는 장밋빛 전망도, 근거 없이 수치를 깎아내리는 것도 금지합니다. 하락을 제시하려면 그 하락을 지지하는 관측된 데이터를 반드시 함께 제시하십시오.
3. 아래 [수급]·[정량 근거 팩]·[재무 팩트시트]에 실제로 주어진 수치만 사실로 인용하십시오. 주어지지 않은 수치(구체적 실적치·컨센서스·목표주가 등)는 구글 검색으로 확인한 것만 쓰고, 확인하지 못하면 "확인 불가"라고 적으십시오. 추정을 사실처럼 서술하면 안 됩니다.
4. 데이터가 판단에 불충분하면 rating을 '중간추천'으로 두고 무엇이 부족한지 밝히십시오. 재료가 없는 상태에서 억지로 방향을 정하지 마십시오.

[종목 정보]
종목명: {name} ({stock_code})
현재가: {cp:,}원 ({price_data.get('change_pct', 0):+.2f}%)
시가총액: {price_data.get('market_cap', '-')}
거래량: {price_data.get('volume', 0):,}주 / 거래대금: {price_data.get('amount', 0) // 100000000:,}억원
시가: {price_data.get('open', 0):,}원 | 고가: {price_data.get('high', 0):,}원 | 저가: {price_data.get('low', 0):,}원
52주 최고: {price_data.get('w52_high', 0):,}원 | 52주 최저: {price_data.get('w52_low', 0):,}원
PER: {price_data.get('per', '-')} | PBR: {price_data.get('pbr', '-')}
{investor_summary}
{evidence_block}
{factsheet_section}
[재무 팩트시트 활용 지침] 위 팩트시트가 있으면 재무 수치(FCF·부채·ROE·영업이익 추이)를 지어내지 말고 그 값을 근거로 쓰고, '재무 국면' 분류를 long_term_analysis와 key_issues에 반드시 반영하세요(순환 바닥 vs 구조적 쇠퇴 구분).

⚠️ [최우선 검증 단계] 분석 시작 전 반드시 구글 검색으로 KRX 종목코드 '{stock_code}'의 실제 종목명을 확인하세요.
- 검색어: "KRX {stock_code} 종목명" 또는 "{stock_code} 주식 종목"
- 검색 결과에서 확인한 실제 종목명을 'verified_name' 필드에 기재하세요.
- 확인된 실제 종목명이 '{name}'과 다를 경우: 'ticker_mismatch'를 true로 설정하고, 실제 종목명({stock_code}) 기준으로만 분석하세요. '{name}' 정보를 혼용하지 마세요.
- 일치할 경우: 'ticker_mismatch'를 false로 설정하고 정상 분석을 진행하세요.

구글 검색으로 최신 뉴스·실적·공시·섹터 동향을 파악한 뒤 반드시 아래 JSON으로만 응답하세요.
{{
  "verified_name": "구글 검색으로 확인한 종목코드 {stock_code}의 실제 종목명",
  "ticker_mismatch": false,

  "rating": "단기 트레이딩 등급 (매우 강력 추천 / 추천 / 중간추천 / 비추천 / 매우 비추천)",

  "key_issues": "현재 이 종목에 영향을 주는 핵심 이슈·변수 2~3가지 (마크다운 불릿. 긍정·부정 모두 포함, 실적·수급·섹터·매크로 등 구체적 수치와 함께)",

  "expectation_cycle": "기대감(심리) 사이클 단계 — 뉴스·텔레그램·검색 기반. '초기 기대 / 확산 / 과열 / 소멸 / 무관심' 중 하나 + 한 줄 근거(어떤 내러티브·촉매가 기대를 만드는지)",
  "hold_verdict": "보유 관점 종합 판단 — 위 '재무 국면'(펀더)과 '기대감 사이클'을 교차해 1~2문장. 예: '확산 단계 + 순환 바닥 회복 → 중기 보유 매력' / '과열 + 구조적 쇠퇴 → 보유 부적합(단타 영역)'. ⚠️ 기대감 과열·소멸이면 보유보다 차익·회피로 냉정히 판단(높은 기대감≠매수).",

  "evidence": "이 리포트가 실제로 근거로 삼은 데이터를 불릿 3~6개로 나열. 각 줄은 '- 항목명 값 → 해석' 형식. 예: '- RSI 42.2 → 중립권, 과매도 반등 논리 성립 안 함' / '- 외국인 5일 누적 -12만주 → 수급 이탈 진행' / '- 구글검색: 3분기 영업익 컨센 하향'. ⚠️ 위에 주어진 데이터에 없고 검색으로도 확인 못 한 항목은 절대 적지 마세요. 근거가 3개도 안 되면 부족하다는 사실 자체를 적으세요.",

  "short_term_view_pct": "근 시일(1~4주) 예상 주가 변동률 — [실측 변동폭]의 4주 '통상' 범위가 기본, 확인된 촉매가 있을 때만 '큰 움직임'까지 (예: +5~+8% 또는 -6~-10%)",
  "short_term_view_price": "단기 예상 도달 가격대 (원 단위)",
  "short_term_view_reason": "이 전망의 구체적 근거 — [정량 근거 팩]의 항목명과 수치를 반드시 1개 이상 그대로 인용하고, 수급·이슈를 덧붙여 2~3문장",

  "buy_target": "매수 적정 구간 가이드라인 (rating이 추천/매우 강력 추천이면 시스템이 현재가 ±1%로 자동 교정, 그 외 등급이면 '관망'으로 대체됨)",
  "sell_target": "단기 목표가 가이드라인 (추천/매우 강력 추천이면 시스템이 +6%로 자동 교정)",
  "stop_loss": "손절가 가이드라인 (추천/매우 강력 추천이면 시스템이 -2%로 자동 교정)",

  "mid_term_view_pct": "중기(1~3개월) 예상 변동률 — % 기호 없이 순수 숫자만. [실측 변동폭]의 3개월 '통상' 범위가 기본값이며, 벗어나려면 mid_term_view_condition에 그 이유를 적을 것",
  "mid_term_view_price": "중기 예상 가격대 (원 단위, 시스템이 mid_term_view_pct로 자동 계산)",
  "mid_term_view_condition": "이 중기 전망의 핵심 변수 또는 catalyst (상승·하락 모두 가능, 구체적인 이벤트·조건)",

  "세력분석": "외국인/기관 수급 흐름과 그 의미를 2~3문장으로 분석",
  "analysis": "종합 단타 전략 (최신 뉴스, 차트 패턴, 진입 근거 등 마크다운 상세)",
  "historical_pattern_analysis": "현재 주가 흐름·수급·섹터와 유사했던 과거 패턴(프랙탈) 1~2개, 당시 결과 비교 (마크다운)",

  "long_term_rating": "중장기 등급 (적극 매수 / 분할 매수 / 관망 / 비중 축소 / 전량 매도)",
  "long_term_period": "권장 투자 기간",
  "long_term_target": "중장기 목표가 가이드라인 (원 단위, 시스템이 long_term_target_pct로 자동 계산)",
  "long_term_target_pct": "중장기 예상 수익/손실률 — % 기호 없이 순수 숫자만. [실측 변동폭]의 1년 '통상' 범위가 기본값. 펀더멘털 근거 없이 그 범위를 넘기지 말 것",
  "long_term_analysis": "거시경제 사이클·펀더멘털 기반 중장기 분석 (마크다운 상세)",
  "upside_scenario_pct": "긍정 시나리오 작동 시 단기 최대 상승률 — [실측 변동폭] 4주 '큰 움직임' 수준이 상한선 (% 기호 없이 숫자만, 예: 8.5)",
  "upside_scenario_basis": "이 수치의 출처를 둘 중 하나로 명시. '기저' = 특정 촉매·악재 없이 이 종목의 통상 변동폭을 그대로 쓴 경우(=위 실측 변동폭 값). '촉매반영: <무엇>' = 확인된 재료·악재 때문에 기저에서 벗어난 경우, 그 근거를 함께. ⚠️ 실측 변동폭 값을 그대로 적었다면 반드시 '기저'라고 쓰세요 — 이걸 촉매반영이라고 하면 거짓입니다.",
  "upside_scenario_reason": "이 상승폭을 정당화하는 촉매를 먼저 명시하고, 그 다음 돌파 타점 대응 전략 (1~2문장)",
  "downside_scenario_pct": "부정 시나리오 작동 시 단기 최대 하락률 — [실측 변동폭] 4주 '큰 움직임' 수준이 하한선. 관측된 악재 없이 큰 음수를 쓰지 말 것 (음수 숫자만, 예: -4.5)",
  "downside_scenario_basis": "이 수치의 출처를 둘 중 하나로 명시. '기저' = 특정 촉매·악재 없이 이 종목의 통상 변동폭을 그대로 쓴 경우(=위 실측 변동폭 값). '촉매반영: <무엇>' = 확인된 재료·악재 때문에 기저에서 벗어난 경우, 그 근거를 함께. ⚠️ 실측 변동폭 값을 그대로 적었다면 반드시 '기저'라고 쓰세요 — 이걸 촉매반영이라고 하면 거짓입니다.",
  "downside_scenario_reason": "이 하락폭을 정당화하는 관측된 악재·지표를 먼저 명시하고(특정 악재가 없으면 '악재 없음, 변동성 기준'이라고 적을 것), 그 다음 지지선 대응법 (1~2문장)"
}}

!! [수치 산정 주의] 모든 가격 타점은 시스템이 실시간 현재가 기반으로 강제 덮어쓰기 하므로, AI는 수치 계산보다 분석 논리에 집중하세요.

!! [수치 산정 기준 — 실측 변동폭 앵커] 위 [실측 변동폭]이 이 종목이 과거에 실제로 움직인 범위입니다. 모든 전망 수치는 그 범위를 기준으로 잡으십시오.
 - 기본값은 '통상' 범위입니다. 확인된 촉매·악재가 있을 때만 '큰 움직임'까지 갑니다.
 - 관성적으로 +15%/+30%를 쓰는 것도, 근거 없이 극단값을 쓰는 것도 똑같이 오답입니다.
 - 범위를 크게 벗어난 수치는 시스템이 자동으로 잘라냅니다. 잘리지 않으려면 근거를 본문에 명시하십시오.

!! [딥링크] 종목 언급 시 반드시 '종목명(6자리코드)' 형식: 삼성전자(005930), SK하이닉스(000660) 등
"""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.7, max_output_tokens=6000, thinking=True)
        res = _parse_json_response(response)

        # AI가 객체가 아닌 배열/문자열 등 비정상 형식으로 응답한 경우 오류 dict 반환 (이후 .get 크래시 방지)
        if not isinstance(res, dict):
            return {
                "rating": "분석 오류",
                "buy_target": "-", "sell_target": "-", "stop_loss": "-",
                "analysis": "AI 응답 형식 오류입니다 (예상과 다른 형식). 잠시 후 다시 시도해주세요.",
            }
        if ml_probas:
            res["ml_win_proba"] = ml_probas   # 자체 ML 상승확률 — UI 배지용

        # 실측 변동폭을 넘는 전망 수치는 여기서 잘라낸다. 아래 타점 계산이 이 값을
        # 그대로 쓰므로 반드시 Override보다 먼저 적용해야 한다.
        res = _apply_volatility_anchor(res, anchor)

        # [Python Override - Conditional & No-Fallback - 동적 하이브리드 타점 적용]
        try:
            cp = float(price_data['price'])
            rating = str(res.get("rating", ""))
            
            # AI 예측 단기 목표 수익률 파싱 (short_term_view_pct)
            try:
                import re
                raw_pct = str(res.get("short_term_view_pct", "6.0"))
                # 숫자(소수점 포함) 모두 추출
                pct_nums = [float(n) for n in re.findall(r'[-+]?\d*\.\d+|\d+', raw_pct)]
                gain = sum(pct_nums) / len(pct_nums) if pct_nums else 6.0
                if gain <= 0: gain = 6.0 # 음수나 0이 오면 기본값 6.0% 적용
            except Exception:
                gain = 6.0
            
            # AI 예측 손절선 (기대 수익 비율의 1/3 수준으로 합리적 하방 리스크 조절)
            loss = -max(2.0, min(gain * 0.4, 8.0))

            if rating in ("추천", "매우 강력 추천"):
                res["buy_target"] = f"{int(cp * 0.97):,}원 ~ {int(cp * 1.00):,}원 (현재가 대비 1~3% 분할 눌림목 매수)"
                res["sell_target"] = f"{int(cp * (1 + gain / 100)):,}원 (+{gain:.1f}%)"
                res["stop_loss"] = f"{int(cp * (1 + loss / 100)):,}원 ({loss:.1f}%)"
            else:
                res["buy_target"] = "관망 (진입 타점 없음)"
                res["sell_target"] = "단타 진입 불가"
                res["stop_loss"] = "단타 진입 불가"
            try:
                mid_pct = float(str(res.get("mid_term_view_pct", "")).strip().replace("%", "").replace("+", ""))
                sign = "+" if mid_pct >= 0 else ""
                res["mid_term_view_price"] = f"{int(cp * (1 + mid_pct / 100)):,}원 ({sign}{mid_pct:.1f}%)"
            except Exception:
                res["mid_term_view_price"] = "AI 수익률 산정 불가 (재분석 요망)"
            try:
                lt_pct = float(str(res.get("long_term_target_pct", "")).strip().replace("%", "").replace("+", ""))
                sign = "+" if lt_pct >= 0 else ""
                res["long_term_target"] = f"{int(cp * (1 + lt_pct / 100)):,}원 ({sign}{lt_pct:.1f}%)"
            except Exception:
                res["long_term_target"] = "AI 수익률 산정 불가 (재분석 요망)"
                
            # ── [추가] 양방향 시나리오별 평행 우주 타점 및 가이드 자동 계산 ──
            try:
                import re
                raw_up = str(res.get("upside_scenario_pct", "15.0"))
                up_pct = float(re.findall(r'[-+]?\d*\.\d+|\d+', raw_up)[0]) if re.findall(r'[-+]?\d*\.\d+|\d+', raw_up) else 15.0
                if up_pct < 0: up_pct = -up_pct
                res["upside_scenario_price"] = f"{int(cp * (1 + up_pct / 100)):,}원"
                
                raw_down = str(res.get("downside_scenario_pct", "-10.0"))
                down_pct = float(re.findall(r'[-+]?\d*\.\d+|\d+', raw_down)[0]) if re.findall(r'[-+]?\d*\.\d+|\d+', raw_down) else -10.0
                if down_pct > 0: down_pct = -down_pct
                res["downside_scenario_price"] = f"{int(cp * (1 + down_pct / 100)):,}원"
            except Exception:
                res["upside_scenario_price"] = "AI 가격 산정 불가"
                res["downside_scenario_price"] = "AI 가격 산정 불가"
        except Exception:
            pass

        return res
    except Exception as e:
        msg = _friendly_error(e)
        return {
            "rating": "분석 오류",
            "buy_target": "-", "sell_target": "-", "stop_loss": "-",
            "세력분석": "-",
            "analysis": msg
        }


def analyze_box_pattern(ticker: str, name: str, price_data: dict, market: str = "KR"):
    """
    퀀트+AI 하이브리드: Python이 실제 차트 데이터로 지지/저항선을 계산하고,
    AI는 그 수치를 근거로 돌파 가능성과 수급 동향만 뉴스 기반으로 분석합니다.
    """
    cp = float(price_data.get("price", 0))
    currency = "원" if market == "KR" else "달러"

    # ── Step 1: Python 정량 계산 (최근 20거래일 고가/저가) ─────────────────
    support_price = cp * 0.95   # 데이터 조회 실패 시 폴백
    resistance_price = cp * 1.05
    _data_source = "폴백(±5%)"
    try:
        from data_kr import get_kr_daily_chart, get_us_daily_chart
        df_chart = get_kr_daily_chart(ticker, period="3mo") if market == "KR" \
                   else get_us_daily_chart(ticker, period="3mo")
        if not df_chart.empty and len(df_chart) >= 5:
            recent = df_chart.tail(20)
            support_price = float(recent["low"].min())
            resistance_price = float(recent["high"].max())
            _data_source = f"실제 차트 {len(recent)}거래일"
    except Exception:
        pass

    # ── Step 2: 포맷 문자열 생성 ──────────────────────────────────────────
    if market == "KR":
        sup_str = f"{int(support_price):,}원"
        res_str = f"{int(resistance_price):,}원"
        cp_str  = f"{int(cp):,}원"
    else:
        sup_str = f"${support_price:.2f}"
        res_str = f"${resistance_price:.2f}"
        cp_str  = f"${cp:.2f}"

    # ── Step 3: AI 프롬프트에 정량값 주입 ─────────────────────────────────
    prompt = f"""당신은 15년 경력의 기술적 분석 및 세력 수급 추적 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.

[퀀트 알고리즘 계산 결과 — 최근 20거래일 실제 OHLC 데이터 기반]
종목: {name} ({ticker})
현재가: {cp_str}
1차 지지선 (20일 최저가): {sup_str}  ← 이 수치를 그대로 사용할 것
1차 저항선 (20일 최고가): {res_str}  ← 이 수치를 그대로 사용할 것
데이터 출처: {_data_source}

⚠️ [중요] support_line과 resistance_line은 위 계산값을 그대로 답하세요. 임의로 변경하거나 다른 수치를 추측하지 마세요.

구글 검색으로 최신 뉴스·수급·공시를 파악해 아래 분석을 완성하세요.
반드시 아래 JSON 형식으로만 응답하세요 (마크다운 백틱 없이):
{{
  "support_line": "{sup_str}",
  "resistance_line": "{res_str}",
  "breakout_probability": "저항선 돌파 확률 (예: 65%) — 뉴스·수급 근거 기반",
  "box_analysis": "현재 박스권 형성 배경과 돌파/이탈 가능성 기술적 분석 (3~4문장, 뉴스 및 수급 데이터 포함)",
  "supply_demand_analysis": "외국인·기관·세력 수급 동향 및 매집/분산 여부 (3~4문장)",
  "action_plan": "현재 자리 대응 전략 — 매수 타이밍, 저항 돌파 후 전략, 손절 기준 포함"
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.5)
        res = _parse_json_response(response)
        # [Python Override - 정량 계산값으로 강제 덮어쓰기]
        res["support_line"] = sup_str
        res["resistance_line"] = res_str
        return res
    except Exception as e:
        return {
            "support_line": sup_str,
            "resistance_line": res_str,
            "breakout_probability": "-",
            "box_analysis": _friendly_error(e),
            "supply_demand_analysis": "-",
            "action_plan": "-",
        }


def generate_dynamic_themes():
    """
    미국 주식 시장 전체를 스캔하여 현재 가장 핫한 테마 5개를 분류하고
    각 테마의 대장주, 관련주, 상관관계 설명을 JSON 형태로 반환합니다.
    [비용방어] DB 캐시 우선 (30분) — 검색 호출 과금 차단.
    """
    from db import load_ai_cache, save_ai_cache
    _DT_KEY = "dynamic_themes_latest"
    _c = load_ai_cache(_DT_KEY)
    if _c and "error" not in _c:
        return _c
    prompt = """
    당신은 월스트리트의 저명한 섹터 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
    지금 바로 구글 검색을 통해 오늘 미국 주식 시장을 이끌고 있는 '가장 주목받고 뜨거운 테마(섹터)' 5가지를 완벽하게 분류해주세요.
    단순히 '반도체', '바이오' 같은 1차원적인 분류가 아니라, 'AI 데이터센터 전력 수급', 'GLP-1 비만치료제', '전력 인프라 및 그리드' 처럼
    지금 돈이 쏠리는 날카롭고 뾰족한 테마명이어야 합니다.

    각 테마에 반드시 아래를 포함하세요.
    1. 대장주 (Leader Stock): 해당 테마를 가장 강력하게 이끌고 있는 1개 종목 딱 1개
    2. 밸류체인 설명 (Correlation): 왜 이 테마가 뜨고, 아래 관련주들이 대장주와 구체적으로 어떤 밸류체인/산업 연관성을 가지는지 2~3문장으로 요약
    3. 관련주 (Related Stocks): 대장주를 따라가는 2번, 3번 주식이나 밸류체인에 해당하는 중소형주 3~5개
    4. 분석 시 종목 언급은 반드시 '종목명(티커)' 형식을 사용하세요.
    5. 답변은 반드시 한국어로 작성하세요.

    ⚠️ [종목 신뢰성 원칙] leader_stock과 related_stocks의 모든 티커가 NYSE/NASDAQ에 실제 상장된 심볼인지 구글 검색으로 반드시 확인하세요.
    존재하지 않거나 확인되지 않는 심볼은 절대 사용하지 마세요.

    반드시 아래 JSON 배열 형식으로만 응답하세요. (마크다운 백틱 제외)
    {
      "themes": [
        {
          "theme_name": "날카로운 테마명 (예: AI 데이터센터 전력소비)",
          "leader_stock": {"name_kr": "버티브 홀딩스", "ticker": "VRT"},
          "correlation": "AI 데이터센터 전력 충격으로 전력 수요가 폭발적으로 늘어남에 따라, 냉각 및 전력 인프라를 전문 공급하는 VRT가 대장주로 상승 중이며 변압기 및 변전기 관련주들이 강한 동조화 커플링을 보이고 있습니다.",
          "related_stocks": [
            {"name_kr": "이튼", "ticker": "ETN"},
            {"name_kr": "퀀타 서비스", "ticker": "PWR"},
            {"name_kr": "슈나이더 일렉트릭", "ticker": "SBGSY"}
          ]
        }
      ]
    }
    """
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.7)
        result = _parse_json_response(response)
        if result and "error" not in result:
            save_ai_cache(_DT_KEY, result, ttl_hours=0.5)  # DB 캐시 30분
        return result
    except Exception as e:
        return {"error": _friendly_error(e), "themes": []}


def analyze_kr_hot_sectors() -> dict:
    """
    Gemini + Google Search로 오늘 증권사 리포트·금융 뉴스를 분석하여
    핫 섹터를 선별하고 sectors_kr.py DB와 매핑합니다.
    실시간 급등 종목(KIS API)을 프롬프트에 주입하여 정확도를 높입니다.
    [비용방어] DB 캐시 우선 — 1시간 내 재요청은 검색 호출 없이 즉시 반환.
    """
    # ── DB 캐시 게이트 (st.cache_data는 FastAPI에서 불안정 → SQLite 캐시로 검색 호출 차단) ──
    from db import load_ai_cache, save_ai_cache
    _CACHE_KEY = "kr_hot_sectors_latest"
    _cached = load_ai_cache(_CACHE_KEY)
    if _cached and "error" not in _cached:
        _update_hs_cache(_cached)  # DB 적중 시에도 모듈 캐시 동기화 (스크리너가 즉시 활용)
        return _cached

    from sectors_kr import KR_SECTOR_MAP
    from data_kr import get_kr_change_ranking

    # sectors_kr.py 전체 섹터명을 AI 키워드 기준으로 사용
    known_sectors = list(KR_SECTOR_MAP.keys())
    sectors_str   = "\n".join(f"- {s}" for s in known_sectors)

    # 실시간 급등 종목 수집 (KOSPI + KOSDAQ 상위 10개씩)
    gainers_str = ""
    try:
        kospi_gainers  = get_kr_change_ranking("J")[:10]
        kosdaq_gainers = get_kr_change_ranking("Q")[:10]
        all_gainers    = kospi_gainers + kosdaq_gainers
        if all_gainers:
            lines = [f"- {g['종목명']}({g['종목코드']}) {g['등락률(%)']:+.1f}% [{g['시장']}]"
                     for g in all_gainers]
            gainers_str = "\n[오늘 실시간 급등 종목 (KIS API 현재 데이터)]:\n" + "\n".join(lines) + "\n"
    except Exception:
        pass

    prompt = f"""당신은 한국 주식시장 전문 섹터 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색으로 오늘(한국 기준) 증권사 리포트, 금융 뉴스, 공시에서 주목받는 테마를 분석하세요.

[등록된 섹터 DB (keyword는 아래 이름과 정확히 일치시킬 것)]:
{sectors_str}
{gainers_str}
[지시사항]:
1. 위 DB에서 오늘 가장 뜨거운 섹터 5~7개를 선택하세요. keyword는 위 섹터명과 정확히 일치해야 합니다.
2. DB에 없어도 오늘 뉴스에서 새롭게 부각되는 테마가 있으면 신규 keyword로 추가하세요 (예: 양자컴퓨터·암호, 우주·항공우주).
3. 실시간 급등 종목 데이터가 있으면 해당 종목이 속한 섹터의 hot_codes에 반영하세요.
4. hot_codes: 이 섹터에서 오늘 가장 주목받는 종목코드 최대 10개 (KR 6자리). ⚠️ 반드시 구글 검색으로 각 코드가 실제 KRX 상장 종목 코드인지 확인하고, 확인되지 않은 코드는 제외하세요.
5. new_stocks: DB에 없지만 오늘 뉴스로 주목받는 신규 종목 (신규 섹터일 때 특히 중요). ⚠️ code와 name이 실제로 일치하는지 구글 검색으로 확인 후 기재하세요.
6. dynamic_subsectors: 이 섹터 안에서 오늘 뉴스·수급으로 새롭게 부각되는 세부 테마 최대 2개.
   예) '통신' 섹터에서 '광통신'이 급부상, 'AI·로봇' 섹터에서 '온디바이스AI'가 급부상하는 경우.
   세부테마가 없으면 빈 배열 []로 두세요.

반드시 아래 JSON으로만 응답하세요. 주석 없이:
{{
  "market": "KR",
  "sectors": [
    {{
      "keyword": "섹터명 (DB에 있으면 그대로, 없으면 신규명)",
      "hot_score": 1~10,
      "reason": "오늘 이 섹터가 주목받는 이유 (뉴스 기반, 2문장)",
      "news_title": "관련 오늘 뉴스 제목",
      "hot_codes": ["005930", "000660"],
      "new_stocks": [
        {{"name": "종목명", "code": "6자리코드", "suffix": ".KS또는.KQ", "reason": "편입 이유"}}
      ],
      "dynamic_subsectors": [
        {{
          "name": "세부테마명 (예: 광통신, 온디바이스AI)",
          "reason": "오늘 이 세부테마가 새롭게 부각되는 이유 1문장",
          "hot_codes": ["종목코드1", "종목코드2"],
          "new_stocks": [
            {{"name": "종목명", "code": "6자리코드", "suffix": ".KS또는.KQ", "reason": "편입 이유"}}
          ]
        }}
      ]
    }}
  ]
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.5)
        result = _parse_json_response(response)
        _update_hs_cache(result)  # 모듈 레벨 캐시도 갱신
        if result and "error" not in result:
            save_ai_cache(_CACHE_KEY, result, ttl_hours=1)  # DB 캐시 1시간 저장
        return result
    except Exception as e:
        err_str = str(e)
        if "QUOTA" in err_str or "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            return _quota_error_result("analyze_kr_hot_sectors")
        return {"error": _friendly_error(e)}


def _quota_error_result(fn_name: str) -> dict:
    """할당량 초과 시 통일된 에러 딕셔너리 반환."""
    return {
        "error": "QUOTA",
        "message": "오늘의 Gemini API 무료 할당량이 소진되었습니다.\n내일 자정(KST) 자동 초기화되며, Google AI Studio에서 유료 전환 시 즉시 해제됩니다.",
    }


@st.cache_data(ttl=1800)  # 30분 캐싱 (할당량 절약)
def analyze_today_market() -> dict:
    """
    오늘 급등 종목들을 AI + Google Search로 분석하여
    종목별 급등 이유와 오늘의 주도 테마를 반환합니다.
    """
    from data_kr import get_kr_change_ranking

    try:
        kospi_g  = get_kr_change_ranking("J")[:10]
        kosdaq_g = get_kr_change_ranking("Q")[:10]
        all_g    = kospi_g + kosdaq_g
    except Exception:
        all_g = []

    if not all_g:
        return {"error": "급등 종목 데이터 없음 (장 마감 또는 API 오류)"}

    gainers_text = "\n".join(
        f"- {g['종목명']}({g['종목코드']}) {g.get('등락률(%)', 0):+.1f}% [{g.get('시장', '')}]"
        for g in all_g
    )

    prompt = f"""당신은 한국 주식시장 전문 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색을 통해 아래 오늘의 급등 종목들의 상승 이유를 분석하세요.

[오늘 급등 종목]:
{gainers_text}

[요청 사항]:
1. 각 종목이 오늘 왜 급등하는지 뉴스·공시·테마 기반으로 1~2문장 설명
2. 오늘 시장 전체의 주도 테마 3가지
3. 가장 강한 테마 1개와 그 이유

반드시 아래 JSON으로만 응답하세요. 주석 없이:
{{
  "market_summary": "오늘 시장 전체 흐름 2~3문장 핵심 요약",
  "leading_themes": ["테마1", "테마2", "테마3"],
  "top_theme": "오늘 가장 강한 테마명",
  "top_theme_reason": "이 테마가 오늘 주도하는 이유 2문장",
  "stocks": [
    {{
      "code": "종목코드6자리",
      "name": "종목명",
      "change_pct": 등락률숫자,
      "market": "KOSPI 또는 KOSDAQ",
      "theme": "속한 테마 (예: 방산, 광통신, AI반도체)",
      "reason": "급등 이유 1~2문장 (뉴스·공시 기반 구체적으로)"
    }}
  ]
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.4)
        return _parse_json_response(response)
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return _quota_error_result("analyze_today_market")
        return {"error": _friendly_error(e)}


@st.cache_data(ttl=3600)
def analyze_market_pattern(keyword: str) -> dict:
    """특정 섹터/테마의 역사적 경제 패턴을 분석하고 미래를 예측합니다. (1시간 캐싱)"""
    prompt = f"""당신은 한국 주식시장 전문 섹터 애널리스트이자 역사적 패턴 분석 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색으로 '{keyword}' 섹터/테마에 대한 역사적 주가 패턴과 현재 상황을 분석하세요.

[분석 항목]:
1. 과거에 유사한 이슈/사건이 발생했을 때 이 섹터가 어떻게 움직였는지 (최대 3건의 역사적 사례)
2. 현재 상황과 과거 패턴의 유사점/차이점
3. 과거 패턴 기반 향후 3~6개월 전망

반드시 아래 JSON으로만 응답하세요. 주석 없이:
{{
  "keyword": "{keyword}",
  "historical_patterns": [
    {{
      "period": "시기 (예: 2020년 코로나 이후)",
      "trigger": "촉발 요인 (1문장)",
      "what_happened": "해당 섹터 주가 반응 및 주요 종목 움직임 (1~2문장)",
      "duration": "지속 기간 (예: 약 6개월)",
      "outcome": "최종 결과 (1문장)"
    }}
  ],
  "current_similarity": "현재 상황과 과거 패턴의 유사도 분석 (2~3문장)",
  "prediction": "과거 패턴 기반 향후 3~6개월 전망 (2~3문장, 가능하면 수치 포함)",
  "risk_factors": "주요 리스크 요인 (1~2문장)",
  "key_stocks_to_watch": ["주목할 국내 종목명1", "종목명2", "종목명3"]
}}"""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.5)
        return _parse_json_response(response)
    except Exception as e:
        return {"keyword": keyword, "error": _friendly_error(e)}


@st.cache_data(ttl=300)
def generate_related_stocks(ticker: str, sector: str = "") -> list:
    """특정 종목의 동조화 관련주를 AI가 발굴합니다."""
    sector_str = f" ({sector} 섹터)" if sector else ""
    prompt = f"""미국 주식 {ticker}{sector_str}의 동조화 관련주 4개를 발굴해주세요.
구글 검색을 통해 현재 {ticker}와 가장 강한 상관관계를 가진 종목을 찾아주세요.
아래 JSON 배열만 반환하세요. (설명 없이, 마크다운 백틱 제외)
[
  {{"ticker": "티커심볼", "name": "한국어 종목명", "reason": "연관 이유 한 줄"}},
  ...
]"""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.5)
        result = _parse_json_response(response)
        return result if isinstance(result, list) else []
    except Exception:
        return []


# ══════════════════════════════════════════════════════════════════════════════
# US STOCK — AI 타점 보드 / 시장분석 / 핫섹터 (국내 버전의 US 미러)
# ══════════════════════════════════════════════════════════════════════════════

def _compute_us_prebreakout_signals(volume_rank: list, change_rank: list) -> tuple:
    """US 거래량/등락률 랭킹에서 급등 직전 후보를 추출하고 분봉 신호를 계산합니다."""
    from data_kr import get_us_prebreakout_signal

    prebreakout, already_done, seen = [], [], set()

    def _chg(s):
        return float(s.get("등락률(%)", 0) or 0)

    for s in (volume_rank or []):
        t = str(s.get("티커", ""))
        if not t or t in seen:
            continue
        seen.add(t)
        if _chg(s) > 12:
            already_done.append(s)
        elif _chg(s) >= -2:
            prebreakout.append(s)

    for s in (change_rank or []):
        t = str(s.get("티커", ""))
        if not t or t in seen:
            continue
        seen.add(t)
        if _chg(s) > 12:
            already_done.append(s)
        elif 1 <= _chg(s) <= 12:
            prebreakout.append(s)

    enriched = []
    for s in prebreakout[:6]:
        t = str(s.get("티커", ""))
        try:
            sig = get_us_prebreakout_signal(t)
        except Exception:
            sig = {"signal_score": 0, "signal_label": "-", "vol_accel": 0}
        enriched.append({**s, "_signal": sig})

    enriched.sort(key=lambda x: x["_signal"].get("signal_score", 0), reverse=True)
    enriched += prebreakout[6:]
    return enriched, already_done


def generate_us_realtime_picks(market_data: dict, volume_rank: list, change_rank: list) -> dict:
    """
    US 스캘핑 종목 발굴 — 급등 직전 패턴 기준으로 진입 가능 종목 3개 추천.
    generate_realtime_picks()의 US 버전.
    """
    sp500  = market_data.get("S&P500",  {})
    nasdaq = market_data.get("NASDAQ",  {})
    dow    = market_data.get("DOW",     {})

    prebreakout, already_done = _compute_us_prebreakout_signals(volume_rank, change_rank)

    def _chg(s):
        return float(s.get("등락률(%)", 0) or 0)

    def _fmt(s):
        chg   = _chg(s)
        vol   = s.get("거래량", 0)
        price = s.get("현재가($)", 0)
        sig   = s.get("_signal", {})
        score = sig.get("signal_score", "-")
        label = sig.get("signal_label", "")
        accel = sig.get("vol_accel", 0)
        signal_str = f"  ▶ 패턴점수:{score}/5 | {label}" if label and label != "-" else ""
        return (
            f"- {s.get('티커','')}  등락률 {chg:+.2f}%,  현재가 ${price:,.2f},  "
            f"거래량 {vol:,}"
            + (f"\n{signal_str}" if signal_str else "")
        )

    pb_lines  = [_fmt(s) for s in prebreakout[:8]]  or ["- 데이터 없음"]
    sur_lines = [
        f"- {s.get('티커','')}: {_chg(s):+.1f}% (급등 완료, 진입 불가)"
        for s in already_done[:5]
    ]

    # ── 최신 찌라시/뉴스 컨텍스트 구성 (The Link Fetcher) ───────────────────
    news_block = ""
    try:
        from news_fetcher import get_latest_market_news
        us_news = get_latest_market_news(market="US", limit=3)
        if us_news:
            n_lines = [f"- Headline: {n['headline']}\n  Body: {n['body']}" for n in us_news]
            news_block = (
                "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📰 [Real-time Telegram News & Rumors (The Link Fetcher)]\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                + "\n\n".join(n_lines)
                + "\n→ 최신 재료 파악 시 위 뉴스를 우선적으로 참고하여 상승/급락 원인을 분석하세요.\n"
            )
    except Exception:
        pass

    prompt = f"""당신은 10년 경력의 미국 주식시장 스캘핑·단타 트레이더입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색으로 오늘의 뉴스·실적·SEC 공시·옵션 플로우를 파악하세요.

[현재 시장]
S&P500 : {sp500.get('price',0):,.2f}  ({sp500.get('change_pct',0):+.2f}%)
NASDAQ : {nasdaq.get('price',0):,.2f}  ({nasdaq.get('change_pct',0):+.2f}%)
DOW    : {dow.get('price',0):,.2f}  ({dow.get('change_pct',0):+.2f}%)
{news_block}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📊 [실시간 측정된 급등 직전 시그널 후보군]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
(패턴점수 높을수록 급등 직전. 등락률 12% 미만 = 아직 진입 가능)
{chr(10).join(pb_lines)}

{"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" if sur_lines else ""}
{"❌ [이미 급등 완료 — 진입 불가]" if sur_lines else ""}
{chr(10).join(sur_lines)}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📚 [급등 직전 패턴 사전 — US 버전]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
▶ 당일 스캘핑 패턴:
  1. 거래량 가속 돌파 — 평균 대비 3x 거래량 + 주가 아직 3%↓
  2. 박스권 돌파 + 거래량 확인 — 하루 내 박스 상단 돌파 후 리테스트
  3. VWAP 돌파 & 재테스트 — VWAP 위로 넘은 후 지지 확인
  4. 연속 양봉 + 거래량 증가 — 3봉↑ 연속 양봉, 각 봉 거래량 증가
  5. 프리마켓 갭업 + 첫 5분봉 확인 — 갭업 후 첫 5분봉 종가 > 시가

▶ 1~2일 스윙 패턴:
  1. 실적 서프라이즈 + 초기 반응 미흡 — EPS 비트 but 2% 미만 반응
  2. 섹터 로테이션 선행 종목 — 지수 약세에도 버티다가 급등 예고
  3. 옵션 대량 콜매수 확인 — 비정상적인 콜 옵션 플로우 감지

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[선정 기준]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
❌ 절대 금지: 등락률 12% 이상 종목 (추격 불가)
✅ 필수 조건:
   · 위 패턴 최소 1개 이상 해당
   · 구글 검색으로 오늘 실제 재료(뉴스/실적/SEC공시/옵션플로우) 확인
   · 후보 목록 외 종목도 검색으로 발굴 가능
🎯 타점 산정 ($달러 단위):
   · 매수 타점: 패턴별 최적 진입가
   · 목표가: 매수가 대비 +4%~+10%
   · 손절가: 매수가 대비 -2%

반드시 아래 JSON만 반환 (백틱·설명 없이):
{{
  "market_condition": "상승장 또는 하락장 또는 혼조세",
  "market_comment": "오늘 US 시장 한 문장 요약",
  "picks": [
    {{
      "rank": 1,
      "ticker": "티커심볼",
      "name": "영문 종목명",
      "from_search": false,
      "theme": "핵심 테마 1~2개",
      "pattern": "해당 급등 직전 패턴명",
      "reason": "패턴 근거 + 오늘 재료 + 진입 가능한 이유 (3줄 이내)",
      "current_price": 현재가_달러_숫자,
      "change_pct": 현재_등락률_숫자,
      "entry": 매수타점_달러_숫자,
      "entry_limit": 추격매수_금지선_달러_숫자_이_가격_이상_진입_불가,
      "target": 목표가_달러_숫자,
      "stop": 손절가_달러_숫자,
      "urgency": "즉시진입 또는 눌림목대기 또는 내일장초반",
      "horizon": "당일스캘핑 또는 1~2일스윙"
    }}
  ]
}}

⚠️ 자가검증 (반드시 수행):
① change_pct ≥ 12%인 종목은 교체하세요.
② 위 '급등 직전 시그널 후보군' 목록에 없는 종목을 선택했다면 해당 픽의 'from_search': true로 설정하고 reason에 구글 검색 근거를 명시하세요.
③ ticker가 실제 NYSE/NASDAQ 상장 심볼인지 확인하세요."""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.35)
        result   = _parse_json_response(response)
    except Exception as e:
        return {"error": _friendly_error(e), "picks": []}

    # [v3.188.0] 현재가·등락률 보정 — KR 픽에는 있던 보정이 US에는 아예 없어서
    # AI가 채운 값(또는 빈 값)이 그대로 화면까지 갔다. 등락률이 비면 프론트가 0으로
    # 대체해 ▼0.00%로 보였다. 랭킹 → KIS/yfinance 순으로 채운다.
    try:
        rank_map: dict[str, dict] = {}
        for s in (list(volume_rank or []) + list(change_rank or [])):
            tk = str(s.get("티커", "")).strip().upper()
            if not tk:
                continue
            rm = rank_map.setdefault(tk, {})
            pr, cg = s.get("현재가($)"), s.get("등락률(%)")
            if pr not in (None, "", 0) and "price" not in rm:
                rm["price"] = float(pr)
            if cg not in (None, "") and "chg" not in rm:
                rm["chg"] = float(cg)

        for p in (result.get("picks") or []) if isinstance(result, dict) else []:
            tk = str(p.get("ticker", "")).strip().upper()
            rm = rank_map.get(tk)
            if rm and "price" in rm and "chg" in rm:
                p["current_price"], p["change_pct"] = rm["price"], rm["chg"]
                continue
            q = _resolve_us_quote(tk)
            if q:
                p["current_price"], p["change_pct"] = q["price"], q["change_pct"]
            elif rm and "price" in rm:
                p["current_price"] = rm["price"]   # 가격만이라도 (등락률은 비운 채)
    except Exception as _ue:
        print(f"[us picks] 시세 보정 실패(무시): {_ue}")

    return result


@st.cache_data(ttl=1800)
def analyze_us_today_market() -> dict:
    """오늘 US 급등 종목 + 주도 테마 AI 분석 (analyze_today_market의 US 버전)"""
    from data_kr import get_us_change_ranking
    try:
        gainers = [s for s in (get_us_change_ranking() or []) if s.get("등락률(%)", 0) > 0][:15]
    except Exception:
        gainers = []

    if not gainers:
        return {"error": "급등 종목 데이터 없음 (장 마감 또는 API 오류)"}

    gainers_text = "\n".join(
        f"- {g['티커']}  {g.get('등락률(%)', 0):+.1f}%  ${g.get('현재가($)', 0):,.2f}"
        for g in gainers
    )

    prompt = f"""당신은 미국 주식시장 전문 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색으로 아래 오늘의 US 급등 종목들의 상승 이유를 분석하세요.

[오늘 급등 종목]:
{gainers_text}

반드시 아래 JSON으로만 응답하세요. 주석 없이:
{{
  "market_summary": "오늘 US 시장 전체 흐름 2~3문장 핵심 요약",
  "leading_themes": ["테마1", "테마2", "테마3"],
  "top_theme": "오늘 가장 강한 테마명",
  "top_theme_reason": "이 테마가 오늘 주도하는 이유 2문장",
  "stocks": [
    {{
      "ticker": "티커심볼",
      "name": "종목명",
      "change_pct": 등락률숫자,
      "theme": "속한 테마",
      "reason": "급등 이유 1~2문장 (뉴스·실적·SEC공시 기반)"
    }}
  ]
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.4)
        return _parse_json_response(response)
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return _quota_error_result("analyze_us_today_market")
        return {"error": _friendly_error(e)}


@st.cache_data(ttl=3600)
def analyze_us_hot_sectors() -> dict:
    """오늘 US 핫 섹터 AI 분석 (analyze_kr_hot_sectors의 US 버전)"""
    from sectors_us import US_SECTOR_MAP
    from data_kr import get_us_change_ranking

    known_sectors = list(US_SECTOR_MAP.keys())
    sectors_str   = "\n".join(f"- {s}" for s in known_sectors)

    gainers_str = ""
    try:
        gainers = [s for s in (get_us_change_ranking() or []) if s.get("등락률(%)", 0) > 0][:10]
        if gainers:
            lines = [f"- {g['티커']} {g.get('등락률(%)', 0):+.1f}%" for g in gainers]
            gainers_str = "\n[오늘 US 실시간 급등 종목]:\n" + "\n".join(lines) + "\n"
    except Exception:
        pass

    prompt = f"""당신은 미국 주식시장 전문 섹터 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
지금 즉시 구글 검색으로 오늘 US 증권가에서 주목받는 테마를 분석하세요.

[등록된 US 섹터 DB]:
{sectors_str}
{gainers_str}
[지시사항]:
1. 위 DB에서 오늘 가장 뜨거운 섹터 5~7개를 선택하세요. keyword는 위 섹터명과 정확히 일치.
2. DB에 없는 신규 테마도 추가 가능 (예: 핵에너지, 국방AI, 자율주행).
3. hot_tickers: 이 섹터에서 오늘 가장 주목받는 티커 최대 10개.
4. dynamic_subsectors: 오늘 뉴스로 새롭게 부각되는 세부테마 최대 2개.

반드시 아래 JSON으로만 응답하세요:
{{
  "market": "US",
  "sectors": [
    {{
      "keyword": "섹터명",
      "hot_score": 1~10,
      "reason": "오늘 이 섹터가 주목받는 이유 2문장",
      "news_title": "관련 뉴스 제목",
      "hot_tickers": ["NVDA", "AMD"],
      "dynamic_subsectors": [
        {{
          "name": "세부테마명",
          "reason": "부각 이유 1문장",
          "hot_tickers": ["티커1", "티커2"]
        }}
      ]
    }}
  ]
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.5)
        return _parse_json_response(response)
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return _quota_error_result("analyze_us_hot_sectors")
        return {"error": _friendly_error(e)}


def analyze_sector_theme_linkage(sector_name: str, stocks_with_data: list) -> dict:
    """섹터 테마 연동 종합 분석.

    대장주 식별 → 추종주 순서 → 수급/세력 동향 → 현재 단계 → 역사적 패턴 → 매매 전략

    Args:
        sector_name: 섹터명 (예: "반도체", "방산")
        stocks_with_data: [{name, code, price, change_pct, volume}]

    Returns: dict with keys:
        leader_name, leader_code, leader_reason,
        chain_explanation, supply_signal, supply_detail,
        sector_stage, stage_reason,
        followers:[{name, code, reason, timing}],
        historical_pattern, leader_strategy, follower_strategy, risk_factors
    """
    if not stocks_with_data:
        return {"error": "종목 데이터 없음"}

    sorted_stk = sorted(stocks_with_data, key=lambda x: x.get("change_pct", 0), reverse=True)
    stock_lines = "\n".join([
        f"- {s['name']} (코드:{s.get('code','?')})  등락률:{s.get('change_pct',0):+.2f}%  "
        f"현재가:{s.get('price',0):,}원  거래량:{s.get('volume',0):,}주"
        for s in sorted_stk[:20]
    ])

    prompt = f"""당신은 한국 주식시장 세력·테마 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
오늘 [{sector_name}] 섹터의 테마 연동 흐름을 완전 분석해주세요.

[오늘 [{sector_name}] 섹터 종목 현황 — 등락률 내림차순]
{stock_lines}

구글 검색으로 오늘 이 섹터와 관련된 뉴스·공시·수급·외국인/기관 동향을 반드시 확인하고 아래를 분석하세요.

⚠️ [코드 신뢰성 원칙] leader_code와 followers의 code는 위에 제공된 [오늘 섹터 종목 현황] 목록에 있는 코드만 사용하세요.
목록에 없는 코드를 임의로 생성하거나 추측하지 마세요.

1. 대장주: 오늘 이 테마를 이끄는 종목 1개, 이유 (시가총액·모멘텀·뉴스 종합)
2. 밸류체인: 대장주와 추종주들이 왜 같이 오르는지 산업 연결고리 설명
3. 수급·세력: 외국인/기관/큰손의 현재 유입 또는 이탈 신호와 의미
4. 섹터 단계: 지금 이 테마가 [초기 형성 / 확산 / 과열 / 냉각] 중 어느 단계이고 이유
5. 추종주 순서: 대장주 다음에 오를 가능성 높은 종목들을 순위별로 이유와 예상 타이밍 포함
6. 역사적 패턴: 과거 이 섹터 또는 유사 테마가 같은 단계에서 어떻게 전개됐는지
7. 매매 전략: 대장주 접근법 vs 추종주 접근법 각각
8. 리스크: 이 테마가 꺾일 수 있는 핵심 요인

아래 JSON으로만 응답 (설명 없이):
{{
  "leader_name": "대장주 종목명",
  "leader_code": "종목코드 6자리",
  "leader_reason": "대장주인 이유 2~3문장",
  "chain_explanation": "밸류체인·연동 설명 3~4문장",
  "supply_signal": "세력 강하게 유입 | 기관 매집 | 외국인 매집 | 세력 이탈 | 관망",
  "supply_detail": "수급 세부 설명 2~3문장",
  "sector_stage": "초기 형성 | 확산 | 과열 | 냉각",
  "stage_reason": "단계 판단 이유 1~2문장",
  "followers": [
    {{"name": "종목명", "code": "6자리코드", "reason": "추종 이유", "timing": "즉시/1~3일/3일이후"}}
  ],
  "historical_pattern": "역사적 유사 패턴 2~3문장",
  "leader_strategy": "대장주 매매 전략 2문장",
  "follower_strategy": "추종주 매매 전략 2문장",
  "risk_factors": "리스크 요인 1~2문장"
}}"""

    try:
        resp = _call_llm(prompt, use_search=True, temperature=0.3)
        return _parse_json_response(resp)
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return _quota_error_result("analyze_sector_theme_linkage")
        return {"error": _friendly_error(e)}


def analyze_stock_theme_position(
    code: str,
    name: str,
    price_data: dict,
    investor_data: list,
    sector_name: str,
    sector_stocks: list,
) -> dict:
    """개별 종목의 테마 내 포지션 + 수급·세력·차트·역사 종합 분석.

    Args:
        code, name: 종목 코드·이름
        price_data: {price, change_pct, volume, open, high, low, w52_high, w52_low, per, pbr, amount}
        investor_data: [{날짜, 외국인, 기관, 개인}] 최신순
        sector_name: 속한 섹터명
        sector_stocks: [{name, code, price, change_pct}] 섹터 전체 종목

    Returns: dict with position, leader_name, supply_analysis, chart_pattern, etc.
    """
    chg    = price_data.get("change_pct", 0)
    price  = price_data.get("price", 0)
    volume = price_data.get("volume", 0)

    # 섹터 내 순위
    srt = sorted(sector_stocks, key=lambda x: x.get("change_pct", 0), reverse=True)
    rank = next((i + 1 for i, s in enumerate(srt) if s.get("code") == code), "?")
    sector_top = "\n".join([
        f"  {i+1}위. {s['name']} ({s.get('code','')})  {s.get('change_pct',0):+.2f}%"
        for i, s in enumerate(srt[:8])
    ])

    # 수급 요약
    inv_lines = ""
    if investor_data:
        for row in investor_data[:5]:
            inv_lines += (
                f"  {row.get('날짜','')}: "
                f"외국인 {row.get('외국인',0):+,}주  기관 {row.get('기관',0):+,}주  "
                f"개인 {row.get('개인',0):+,}주\n"
            )

    prompt = f"""당신은 한국 주식시장 세력 추적·테마 분석 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
[{name} ({code})]를 [{sector_name}] 테마 관점에서 완전 분석해주세요.

[종목 현황]
현재가: {price:,}원  등락률: {chg:+.2f}%  거래량: {volume:,}주
시가: {price_data.get('open',0):,}  고가: {price_data.get('high',0):,}  저가: {price_data.get('low',0):,}
52주 최고: {price_data.get('w52_high',0):,}  52주 최저: {price_data.get('w52_low',0):,}
PER: {price_data.get('per','-')}  PBR: {price_data.get('pbr','-')}

[{sector_name} 섹터 내 순위 (오늘 등락률 기준)]
이 종목 현재 {rank}위
{sector_top}

[최근 수급 (기관/외국인/개인 순매수량)]
{inv_lines if inv_lines else "  데이터 없음"}

구글 검색으로 오늘 이 종목·섹터 관련 뉴스·공시·수급 흐름을 반드시 확인하고 분석하세요.

분석 항목:
1. 테마 내 포지션: 대장주/선도추종주/후발추종주/소외주 판별 및 이유
2. 세력 분석: 외국인·기관·큰손의 매매 패턴, 의도, 누적 방향
3. 차트 패턴: 현재 기술적 패턴 (돌파/눌림목/과매수/축적/매집 등)
4. 모멘텀 단계: 상승 초기/중반/과열/하락 전환 등 현재 위치
5. 대장주와의 연동: 이 섹터 대장주와 이 종목의 연동성, 후행 여부
6. 역사적 패턴: 이 종목 또는 이 테마 과거 유사 상황에서의 전개 방식
7. 매매 전략: 지금 들어가야 하는가, 최적 타이밍, 목표·손절

아래 JSON으로만 응답:
{{
  "position": "대장주 | 선도추종주 | 후발추종주 | 소외주",
  "position_reason": "포지션 판단 이유 2문장",
  "leader_name": "이 섹터 오늘의 대장주 이름",
  "leader_correlation": "대장주와 연동 관계·후행 여부 설명 2문장",
  "supply_analysis": "수급·세력 분석 3~4문장 (기관/외국인 동향 포함)",
  "force_direction": "강하게 유입 | 분산 매집 | 관망 | 이탈 | 혼조",
  "chart_pattern": "현재 차트 패턴 명칭과 설명",
  "momentum_stage": "돌파 직전 | 상승 초기 | 상승 중반 | 과열 구간 | 조정 중 | 하락 전환 | 바닥 다지기",
  "historical_pattern": "역사적 유사 흐름과 결과 2~3문장",
  "entry_timing": "즉시 진입 | 눌림목 대기 | 돌파 확인 후 | 관망 권고",
  "entry_reason": "진입 타이밍 판단 이유 2문장",
  "buy_target": "매수 타점 (예: 72,500원)",
  "sell_target": "목표가 (예: 78,000원)",
  "stop_loss": "손절가 (예: 70,000원)",
  "risk_factors": "주의사항 1~2문장"
}}"""

    try:
        resp = _call_llm(prompt, use_search=True, temperature=0.3)
        res = _parse_json_response(resp)
        # [Python Override - 진입 타이밍 조건부]
        try:
            cp = float(price_data.get("price", 0))
            entry_timing = str(res.get("entry_timing", ""))
            _positive = ("즉시 진입", "눌림목 대기", "돌파 확인 후")
            if cp > 0 and any(t in entry_timing for t in _positive):
                res["buy_target"] = f"{int(cp * 0.99):,}원 ~ {int(cp * 1.01):,}원"
                res["sell_target"] = f"{int(cp * 1.06):,}원 (+6%)"
                res["stop_loss"] = f"{int(cp * 0.98):,}원 (-2%)"
            else:
                res["buy_target"] = "관망 (진입 타점 없음)"
                res["sell_target"] = "단타 진입 불가"
                res["stop_loss"] = "단타 진입 불가"
        except Exception:
            pass
        return res
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return _quota_error_result("analyze_stock_theme_position")
        return {"error": _friendly_error(e)}


def fetch_rss_news(max_items_per_feed=5):
    """
    주요 언론사 RSS 피드를 통해 최신 경제/매크로 뉴스를 수집합니다.
    """
    try:
        import feedparser
    except ImportError:
        return "feedparser 라이브러리가 설치되지 않았습니다."

    rss_urls = [
        "https://feeds.a.dj.com/rss/WSJcomUSBusiness.xml", # WSJ Business
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664", # CNBC Finance
        "https://www.mk.co.kr/rss/30100041/", # 매일경제 증권
        "https://www.hankyung.com/feed/finance" # 한국경제 증권
    ]
    
    all_news = []
    for url in rss_urls:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:max_items_per_feed]:
                title = entry.get("title", "")
                summary = entry.get("summary", "")
                # HTML 태그 제거
                summary = re.sub('<[^<]+>', '', summary)
                all_news.append(f"Title: {title}\nSummary: {summary[:200]}")
        except Exception:
            continue
            
    if not all_news:
        return "최신 뉴스를 가져오지 못했습니다."
        
    return "\n\n".join(all_news)


def generate_macro_phase_analysis():
    """
    최신 글로벌/국내 매크로 뉴스를 RAG 방식으로 분석하여
    현재 시장의 Phase와 수혜 섹터를 JSON 형태로 반환합니다.
    """
    news_text = fetch_rss_news()
    
    prompt = f"""
    당신은 월스트리트의 수석 매크로 전략가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
    다음은 방금 RSS 피드를 통해 수집된 전 세계 및 국내 최신 경제/금융 뉴스입니다.
    
    [최신 경제 뉴스 (RAG Context)]
    {news_text}
    
    위 최신 뉴스를 바탕으로 중장기적인 매크로 투자 사이클과 전 섹터의 자금 이동을 분석해주세요.
    반드시 아래 JSON 형식으로만 응답해야 하며, 어떠한 부가 설명도 하지 마세요.
    
    {{
      "macro_phase": "현재 시장 매크로 사이클 진단 (예: AI 인프라 설비투자 급증기)",
      "key_insight": "최신 수집 데이터 기반 핵심 시사점 3줄 요약",
      "bullish_sectors": ["현재 자금이 쏠리는 수혜 섹터1", "섹터2"],
      "action_point": "구체적인 투자 스탠스 (예: Capex 꺾이기 전까지 전력망/장비주 보유 유지)"
    }}
    """
    try:
        response = _call_llm(prompt, use_search=False, temperature=0.5)
        return _parse_json_response(response)
    except Exception as e:
        if "QUOTA" in str(e) or "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            return _quota_error_result("generate_macro_phase_analysis")
        return {"error": _friendly_error(e)}


def analyze_sector_rotation(market_type, raw_market_data):
    """
    실시간 시장 데이터(랭킹, 지수 등)를 바탕으로 현재 상황 진단부터 
    다음 섹터 예측, 추천주(단타/중장기 구분), 진입 타이밍까지 종합 분석합니다.
    """
    prompt = f"""
    당신은 세계 최고의 글로벌 퀀트 전략가이자 실전 트레이딩 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
    제공된 실시간 {market_type} 시장 데이터를 바탕으로 '종합 섹터 순환매 로드맵'을 작성하세요.

    [실시간 시장 데이터]
    {raw_market_data}

    [필수 포함 내용 및 작성 규칙]
    1. 🚀 현재 시장 에너지 진단 및 근거
       - 현재 주도 섹터의 상승 동력과 수급 상태를 분석하세요.
    
    2. 🧭 다음 순환매 이동 경로 예측 (바통 터치)
       - 자금이 다음에 어느 섹터로 이동할지 논리적 근거(매크로, 역사적 패턴)와 함께 예측하세요.

    3. 💎 투자 성향별 TOP 추천 종목 (필수 구분)
       - 예측한 섹터 내 유망 종목을 아래 두 가지 카테고리로 나누어 제시하세요.
       
       A. [⚡ 극단타/단기 전략]
          * 초단기 모멘텀이 강한 종목 (당일 ~ 3일 보유)
          * 현재 주가 및 수급 상태 진단
          * **정확한 진입 타점** (예: 현재가 즉시, OO원 눌림목 대기 등)
          * 기대 수익 및 손절가
       
       B. [📈 중장기 투자 전략]
          * 섹터 순환매의 중심이 될 우량주/주도주 (1개월 ~ 6개월 이상)
          * 산업 내 포지션 및 성장 근거
          * **분할 매수 전략** 및 목표가

    4. 📝 수치 표기 규칙 (중요!)
       - 수익률이나 가격 범위 표기 시 반드시 `20% ~ 30%`와 같이 **물결표(~) 양옆에 공백**을 두세요.
       - 절대 `~~20%~~` 처럼 물결표를 붙여 쓰지 마세요 (취소선 방지).
       - 기대 수익률이 1,000%가 넘는 등의 비현실적인 수치는 지양하고 실전적인 목표치를 제시하세요.

    5. 🔗 딥링크 활성화 규칙 (매우 중요!)
       - 추천 종목이나 관련 종목을 언급할 때는 반드시 '종목명(코드)' 형식을 사용하세요.
       - 국내 주식: 삼성전자(005930), 미국 주식: Apple(AAPL)

    제목: '🚀 [종합] {market_type} 시장 자금 흐름 & 차기 주도주 로드맵'
    형식: 마크다운을 활용하여 가독성 있게 작성하세요.
    """
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.7)
        if hasattr(response, 'text'):
            return _strip_hanja(response.text)
        return str(response)
    except Exception as e:
        return f"분석 중 오류 발생: {e}"


def analyze_trade_history(trades: list, past_lessons: list = None) -> dict:
    """매도 완료된 거래 내역을 AI로 분석하여 성공/실패 패턴과 교훈을 추출합니다."""
    if not trades:
        return {"error": "분석할 거래 내역이 없습니다."}

    trade_lines = []
    for t in trades:
        sym = "₩" if (len(str(t.get("ticker", ""))) == 6 and str(t.get("ticker", "")).isdigit()) else "$"
        trade_lines.append(
            f"- {t.get('sell_date','?')} | {t.get('name','?')}({t.get('ticker','?')}) | "
            f"매수 {sym}{float(t.get('buy_price',0)):,.2f} → 매도 {sym}{float(t.get('sell_price',0)):,.2f} | "
            f"수익률 {float(t.get('profit_pct',0)):+.2f}% | 결과: {t.get('result','?')}"
        )
    trades_text = "\n".join(trade_lines)

    past_context = ""
    if past_lessons:
        lessons_text = "\n".join(f"- {l}" for l in past_lessons[-8:] if l)
        past_context = f"\n\n## 이 트레이더의 과거 누적 교훈 (참고하여 반복 패턴 지적)\n{lessons_text}"

    prompt = f"""당신은 20년 경력의 국내외 단타 트레이딩 전문가이자 퀀트 애널리스트입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
아래는 실제 매매 완료된 거래 내역입니다. 각 종목에 대해 심층 분석하여 성공/실패 이유와 패턴을 도출하세요.
과거 교훈이 있다면 반복 실수 여부를 반드시 교훈(lesson)에 포함하세요.

## 거래 내역
{trades_text}{past_context}

구글 검색을 활용하여 각 종목의 매도 시점 전후 뉴스, 섹터 흐름, 세력 수급 동향을 파악하고,
반드시 아래 JSON 형식으로만 응답하세요 (마크다운 백틱, 주석 절대 금지):

{{
  "summary": {{
    "total": {len(trades)},
    "win_count": 승리 건수(정수),
    "loss_count": 패배 건수(정수),
    "win_pattern": "공통적인 성공 패턴 요약 (섹터·타이밍·뉴스·수급 등 2~3문장)",
    "loss_pattern": "공통적인 실패 패턴 요약 (섹터·타이밍·뉴스·수급 등 2~3문장)",
    "key_insights": ["핵심 인사이트1", "핵심 인사이트2", "핵심 인사이트3"],
    "future_strategy": "이 분석을 바탕으로 향후 단타 전략에서 반드시 지켜야 할 원칙 3가지"
  }},
  "trades": [
    {{
      "ticker": "종목코드",
      "name": "종목명",
      "result": "승 또는 패",
      "profit_pct": 수익률(숫자),
      "sector": "섹터/테마 (예: 반도체, AI, 바이오, 2차전지 등)",
      "sector_characteristic": "해당 섹터의 당시 시장 특성 및 트렌드",
      "social_factor": "매매 시점 전후 사회적·뉴스·정치·정책 요인",
      "institutional_factor": "세력·외국인·기관 수급 동향",
      "technical_factor": "기술적 분석 관점 (차트패턴, 거래량, 변동성)",
      "success_reason": "성공 이유 (승인 경우, 패면 빈 문자열)",
      "failure_reason": "실패 이유 (패인 경우, 승이면 빈 문자열)",
      "lesson": "이 종목 매매에서 얻어야 할 핵심 교훈 (1~2문장)"
    }}
  ]
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.4)
        return _parse_json_response(response)
    except Exception as e:
        return {"error": _friendly_error(e), "summary": {}, "trades": []}


def analyze_trading_patterns(records: list) -> dict:
    """누적된 거래분석DB 기록을 바탕으로 트레이딩 패턴을 종합 분석합니다."""
    if not records:
        return {"error": "분석할 누적 거래 데이터가 없습니다."}

    wins = [r for r in records if str(r.get("결과", "")) == "승"]
    losses = [r for r in records if str(r.get("결과", "")) == "패"]
    total = len(records)
    win_rate = round(len(wins) / total * 100, 1) if total > 0 else 0

    record_lines = []
    for r in records:
        pct = r.get("수익률(%)", 0)
        try:
            pct = float(pct)
        except (ValueError, TypeError):
            pct = 0.0
        record_lines.append(
            f"- {r.get('매도일','')} | {r.get('종목명','')}({r.get('티커','')}) | "
            f"수익률 {pct:+.2f}% | {r.get('결과','')} | "
            f"섹터: {r.get('섹터','')} | 교훈: {r.get('교훈','')}"
        )
    records_text = "\n".join(record_lines)

    json_template = (
        "{\n"
        f'  "total": {total},\n'
        f'  "win_count": {len(wins)},\n'
        f'  "loss_count": {len(losses)},\n'
        f'  "win_rate": {win_rate},\n'
        '  "strong_sectors": ["강한 섹터/테마 1", "섹터2"],\n'
        '  "weak_sectors": ["약한 섹터/테마 1", "섹터2"],\n'
        '  "repeated_mistakes": ["반복 실수 패턴 1", "패턴 2", "패턴 3"],\n'
        '  "success_habits": ["성공 시 공통 습관 1", "습관 2"],\n'
        '  "personality_analysis": "이 트레이더의 매매 심리·성향 분석 (3~4문장)",\n'
        '  "improvement_points": ["개선할 점 1", "개선할 점 2", "개선할 점 3"],\n'
        '  "recommended_strategy": "이 데이터 기반으로 이 트레이더에게 최적화된 단타 전략 (3~5문장)"\n'
        "}"
    )

    prompt = (
        f"당신은 20년 경력의 퀀트 트레이더이자 트레이딩 심리 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.\n"
        f"아래는 한 트레이더의 누적 매매 분석 데이터입니다 (총 {total}건, 승 {len(wins)}건, "
        f"패 {len(losses)}건, 승률 {win_rate}%).\n\n"
        f"## 누적 거래 분석 기록\n{records_text}\n\n"
        "이 트레이더의 매매 패턴, 반복 실수, 강점을 종합 분석하여 "
        "반드시 아래 JSON 형식으로만 응답하세요 (마크다운 백틱, 주석 절대 금지):\n\n"
        + json_template
    )

    try:
        response = _call_llm(prompt, use_search=False, temperature=0.4)
        return _parse_json_response(response)
    except Exception as e:
        return {"error": _friendly_error(e)}


def recommend_entry_price(ticker: str, name: str, market: str, current_price: float, w52_high: float = None, w52_low: float = None) -> dict:
    """미매수 관심종목에 대한 AI 매수가(타점) 추천"""
    currency = "KRW" if market == "국내" else "USD"
    price_info = f"- 현재가: {current_price} {currency}\n"
    if w52_high and w52_low:
        price_info += f"- 52주 최고/최저: {w52_high} / {w52_low} {currency}\n"
        
    prompt = f"""
당신은 최고의 트레이딩 타점 분석가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
사용자가 아직 매수하지 않고 관심종목으로만 지켜보고 있는 종목에 대해 가장 이상적인 **신규 매수 진입가(Buy Target)**를 추천해주세요.

종목: {name} ({ticker}, {market})
{price_info}

지시사항:
1. 현재가와 52주 변동폭(제공된 경우)을 참고하여, **단기~스윙 관점**에서 가장 리스크 대비 보상 비율(손익비)이 좋은 매수 타점을 제시하세요.
2. 현재가가 이미 충분히 저점이라 당장 매수해도 좋다면 현재가 주변을 제시해도 됩니다.
3. 상승 추세라면 약간의 눌림목(Pullback) 가격을 제시하세요.
4. 반드시 JSON 형식으로만 응답해야 합니다.
5. 응답 JSON 구조:
{{
  "recommended_price": 120.5,
  "reason": "현재가 대비 -3% 수준의 주요 지지선. 단기 과매도를 노리는 눌림목 타점입니다."
}}

오직 JSON만 출력하세요. 마크다운 백틱(```json)도 사용하지 마세요.
"""
    try:
        # _call_llm 경유: AI_PROVIDER (openai / gemini / benchmark) 자동 라우팅 + 비용 로깅
        response = _call_llm(prompt, use_search=False, temperature=0.3, response_mime_type="application/json")
        res_text = str(response).strip()
        if res_text.startswith("```json"):
            res_text = res_text[7:-3].strip()
        elif res_text.startswith("```"):
            res_text = res_text[3:-3].strip()
        return json.loads(res_text)
    except Exception as e:
        return {"error": str(e), "recommended_price": current_price, "reason": "AI 타점 추천에 실패했습니다. 현재가를 기준으로 분석을 보완합니다."}


def analyze_trade_postmortem(ticker: str, name: str, market: str, buy_price: float, sell_price: float, buy_date: str, sell_date: str, profit_pct: float, owner: str = "USER", buy_reason: str = "") -> dict:
    """거래 결과(Postmortem) 분석 리포트 생성. 최초 매수 사유가 있으면 '사유 적중 여부'도 평가."""
    curr = "₩" if market == "국내" else "$"
    result_label = "수익" if profit_pct >= 0 else "손실"
    _reason_line = (f"- 최초 매수 선정이유(본인 작성): {str(buy_reason).strip()}\n"
                    if str(buy_reason).strip() else "- 최초 매수 선정이유: (작성 안 됨)\n")
    _reason_task = ("- 위 '최초 매수 선정이유'가 실제 결과로 맞았는지/빗나갔는지 reason_hit에 평가하세요. "
                    "(예: '돌파 노렸는데 돌파 실패로 손실' / '실적 기대가 적중해 수익') 사유가 없으면 reason_hit은 빈 문자열.\n"
                    if str(buy_reason).strip() else "")
    prompt = (
        f"당신은 월스트리트 출신 탑티어 트레이딩 코치이자 퀀트 분석가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.\n"
        f"다음 거래에 대한 냉철한 사후 분석(Postmortem)을 수행하세요.\n\n"
        f"- 종목: {name} ({ticker})\n"
        f"- 시장: {market}\n"
        f"- 매수가: {curr}{buy_price:,}  매수일: {buy_date}\n"
        f"- 매도가: {curr}{sell_price:,}  매도일: {sell_date}\n"
        f"- 손익률: {profit_pct:.2f}% ({result_label})\n"
        f"- 거래 주체: {'AI 에이전트' if owner == 'AI' else '사용자'}\n"
        f"{_reason_line}\n"
        "위 데이터를 바탕으로 매수/매도 타이밍, 수익/손실 원인, 교훈을 분석하세요.\n"
        f"{_reason_task}"
        "반드시 아래 JSON 형식으로만 응답하세요 (추가 텍스트 없이):\n"
        "{\n"
        '  "evaluation": "종합 평가 (3~4문장. 매수/매도 타이밍의 적절성 평가)",\n'
        '  "reason_hit": "최초 매수 사유의 적중 여부 평가 (1~2문장). 사유가 없으면 빈 문자열",\n'
        '  "cause": "수익 또는 손실의 핵심 원인 (2~3문장. 가격 움직임, 보유 기간, 시장 환경 등)",\n'
        '  "learning_point": "이 거래에서 얻을 수 있는 핵심 교훈 (1~2문장. 향후 거래의 가이드라인)"\n'
        "}"
    )
    try:
        response = _call_llm(prompt, use_search=False, temperature=0.7, timeout_sec=45)
        res = _parse_json_response(response)
        return res
    except Exception as e:
        return {"evaluation": f"분석 오류: {e}", "cause": "-", "learning_point": "-"}


def analyze_shadow_sector_catalyst(ticker: str, name: str, market: str) -> dict:
    """AI 실시간 쉐도우 섹터 & 찌라시 팩트 체커 엔진 코어.
    구글 실시간 검색(use_search=True)을 가동하여 7일간의 신규 공급계약, 신사업, 루머 진위 및 숨겨진 지분 관계를 교차 체크합니다.
    """
    ticker_str = str(ticker).upper()
    prompt = f"""당신은 기업의 공급계약, 신사업 진출, 대기업 수급 밸류체인, 그리고 **'숨겨진 지분 보유/자회사 투자 관계'**를 초정밀 분석하는 'AI 쉐도우 섹터 판독가'입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
최근 7일 및 과거 뉴스 히스토리를 종합하여 [{name} ({ticker_str})] 종목에 대한 실시간 뉴스, 공급계약 체결 공시, 대형사 거래 개시 소식, 혹은 **'비상장사/글로벌 벤처 지분 투자 현황 및 자회사 연동 테마'**를 구글 검색을 통해 철저하게 수집하고 분석하세요.

[분석 및 검증 지침]
1. **지분 관계 및 간접 투자 동조화 (Hidden Equity Connection) 분석**:
   - 이 종목의 공식 업종(예: 창업투자, 증권, 화학 등)과 완전히 무관하더라도, **특정 비상장사나 글로벌 혁신 기업의 지분/투자금 보유(예: 우리기술투자의 두나무/업비트 지분보유 ➔ 비트코인 가상자산 테마, 미래에셋증권의 스페이스X 지분보유 ➔ 우주항공 테마, 창해에탄올의 자회사 지분보유 등)**로 인해 다른 기초자산이나 글로벌 메가 이슈에 100% 동조되어 요동치는 독특한 "지분연동형 쉐도우 섹터"인지를 철저히 파악하여 도출해 내세요.
2. **팩트 신뢰도 등급 (credibility)**을 아래 기준에 따라 냉철하게 부여하세요:
   - '상' (공식 팩트): 금융감독원 DART 공식 공시(분기보고서 지분 명세서 등) 및 계약 공시 확인 완료, 대기업 공식 발표 보도자료, 메이저 경제 3사(연합, 머니투데이 등)의 지분 인수 및 계약 확정보도 확인 완료.
   - '미확인' (찌라시 주의): 공식 공시나 팩트 체크 보도가 전혀 없는 단순 블로그 속보, 카더라 통신, 지라시성 낚시 기사 및 근거 없는 투자 루머.
3. **동적 쉐도우 섹터명 (shadow_sector)**을 도출하세요:
   - 신규 계약뿐 아니라 지분 보유로 인해 주가가 강력하게 동조화되는 '실시간 쉐도우 섹터'를 한 줄로 간결히 나타내세요.
   - 예: "⛓️ 두나무 지분연동 (비트코인 테마)" 또는 "🚀 스페이스X 지분연동 (우주항공 테마)", "⚡ 2차전지 배터리 팩 케이스 (삼성SDI향 납품)" 등.
   - 만약 유의미한 지분 얽힘이나 신사업/공급 계약 팩트가 없다면, 기존의 업종 대분류명을 그대로 표시하세요.
4. **루머 리스크 및 지분 리스크 가이드라인 (rumor_warning_guide)**을 작성하세요:
   - 지분 연동 종목인 경우: 단순히 지분만 가지고 테마로 엮여 요동치므로, 실제 본업의 실적과 괴리가 클 수 있음을 경고하는 지분투자 특화형 리스크 가이드라인을 적어주세요 (1~2줄).
   - 일반 미확인 찌라시인 경우: 뇌동매매 추격 매수를 경고하는 리스크 가이드 (1~2줄).
   - 공식 팩트가 확실한 경우: "금융감독원 공식 보고서 지분 소유 명세 및 계약서가 정식 확인된 공인된 팩트 구조입니다." 로 기재하세요.

반드시 아래 JSON 형식으로만 응답하세요 (설명 없이 JSON 객체만 반환):
{{
  "shadow_sector": "도출된 쉐도우 섹터명 (15자 내외)",
  "credibility": "상 또는 미확인",
  "catalyst_summary": "최근 발생한 핵심 계약/신사업/지분보유 구조 팩트 요약 (1~2줄)",
  "rumor_warning_guide": "투자자 경고용 리스크 가이드라인 (1~2줄)",
  "partner_company": "연계된 대형 고객사 또는 지분 보유사 이름 (예: 두나무 / 스페이스X / 현대차 등, 없으면 '-')"
}}"""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.3, timeout_sec=60)
        return _parse_json_response(response)
    except Exception as e:
        print(f"analyze_shadow_sector_catalyst error: {e}")
        return {
            "shadow_sector": "데이터 로드 실패",
            "credibility": "미확인",
            "catalyst_summary": f"RAG 검색 오류: {str(e)[:50]}",
            "rumor_warning_guide": "서버 통신 오류로 인해 팩트 체크가 중단되었습니다. 신중한 접근이 필요합니다.",
            "partner_company": "-"
        }


def discover_shadow_stocks(keyword: str) -> dict:
    """사용자가 입력한 임의의 테마/앵커 키워드(예: 트럼프, 케이뱅크, 컬리 등)에 대해
    실시간 구글 검색을 가동하여 숨겨진 지분 보유사나 간접 수혜주(쉐도우 종목)들을 발굴해냅니다.
    """
    keyword_clean = str(keyword).strip()
    prompt = f"""당신은 기업의 숨겨진 지분 관계, 자회사 지분율, 공급계약 및 비상장사 투자 인프라를 추적하는 '초지능형 쉐도우 섹터 발굴 엔진'입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
최근 7일 및 과거 뉴스 히스토리, 기업 공시를 분석하여 입력 키워드 [{keyword_clean}]와 직간접적으로 연결된 국내(KR) 및 미국(US) 상장 주식들 중 **'보유 지분이나 자회사 투자, 혹은 독점 밸류체인 관계'**로 인해 강력한 주가 동조화를 보이는 대표적인 쉐도우 종목들을 구글 실시간 검색을 통해 최소 2개, 최대 5개 발굴해내세요.

[분석 및 반환 필수 요소]
1. **지분 얽힘 및 투자 관계 (Equity Connection)**: 단순한 테마 엮임이 아닌, 구체적으로 몇 %의 지분을 가지고 있는지, 펀드를 통해 투자했는지, 또는 핵심 자회사인지 등의 구체적 지분 팩트를 제시하세요.
2. **신뢰 등급 (credibility)**: '상' (공식 지분/공시 확인) 또는 '미확인' (시장 루머/찌라시)
3. **종목명 및 티커**: 한/미 종목 모두 가능하며 정확한 종목명과 티커(코드는 6자리 숫자 또는 US 알파벳)를 제시해야 합니다.
4. **리스크 가이드라인**: 지분 희석이나 본업 실적 무관 상승에 대한 뇌동매매 방어 경고 (1줄).

반드시 아래 JSON 형식으로만 응답하세요 (설명 없이 JSON 객체만 반환):
{{
  "anchor_keyword": "{keyword_clean}",
  "discovery_summary": "키워드와 관련된 쉐도우 섹터 구조 총평 (1~2줄)",
  "stocks": [
    {{
      "name": "종목명",
      "ticker": "티커/코드",
      "market": "KR 또는 US",
      "relationship": "지분 보유율 및 구체적 관계 설명 (예: 두나무 지분 7.2% 보유)",
      "credibility": "상 또는 미확인",
      "risk_guide": "뇌동매매 방지 경고 가이드라인 (1줄)"
    }}
  ]
}}"""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.3, timeout_sec=60)
        return _parse_json_response(response)
    except Exception as e:
        print(f"discover_shadow_stocks error: {e}")
        return {
            "anchor_keyword": keyword_clean,
            "discovery_summary": f"RAG 검색 중 오류가 발생했습니다: {str(e)[:50]}",
            "stocks": []
        }


def _extract_md_fields(text: str) -> dict:
    """검색 그라운딩 응답이 JSON 대신 '**key**: value' 마크다운으로 올 때 필드를 추출한다.
    (use_search=True면 response_mime_type을 못 걸어 모델이 종종 마크다운으로 답함)"""
    import re
    out: dict = {}
    if not text:
        return out
    for line in text.splitlines():
        m = re.match(r'\s*[\*\-#> ]*\*{0,2}([A-Za-z_]+)\*{0,2}\s*[:：]\s*(.+?)\s*$', line)
        if m:
            k = m.group(1).strip().lower()
            v = m.group(2).strip().strip('*').strip().strip('"').strip()
            if k and v and k not in out:
                out[k] = v
    return out


def analyze_overnight_gap_risk(ticker: str, name: str, market: str) -> dict:
    """시간외 거래 및 밤사이 돌발 공시/뉴스를 AI RAG로 긴급 수집하여,
    익일 시초가 갭상승/갭하락 방향 및 예상 등락률 범위를 판독하고 실전 대응 수칙을 제안합니다.
    """
    ticker_str = str(ticker).upper()
    is_kr = str(ticker).strip().isdigit()
    unit = "원" if is_kr else "달러"

    # 절대 매수가/손절가 산출을 위해 현재가(직전 종가/시간외 단일가) 확보
    cur_price = 0.0
    try:
        if is_kr:
            from data_kr import get_kr_stock_price
            _d = get_kr_stock_price(str(ticker).strip().zfill(6))
            cur_price = float((_d or {}).get("price", 0) or 0)
        else:
            from data import get_us_stock_detail
            _d = get_us_stock_detail(str(ticker).strip().upper())
            cur_price = float((_d or {}).get("price", 0) or 0)
    except Exception:
        pass
    price_ctx = (
        f"이 종목의 현재가(직전 종가 또는 시간외 단일가)는 약 {cur_price:,} {unit} 입니다. 이 가격을 기준으로 매수가/손절가를 산출하세요."
        if cur_price > 0 else
        "현재가 데이터가 없으니 구글 검색으로 최신 가격을 추정해 매수가/손절가를 산출하세요."
    )

    prompt = f"""당신은 장 마감(정규장 종료) 후 발생하는 공시, 실적 발표, 밤사이 글로벌 메가 뉴스 보도 및 찌라시 촉매제를 정밀 수집하고 분석하는 'AI 시간외 긴급 갭 스캐너'입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
최근 24시간(특히 정규장 종료 직후부터 현재 시각까지) 구글 실시간 검색을 가동하여 [{name} ({ticker_str})] 종목에 유입된 돌발 공시(3자배정 유상증자, 무상증자, CB 발행, 공급 계약 등), 분기/연간 실적 발표, 대기업 연계 뉴스, 혹은 글로벌 기초자산(비트코인, 유가 등) 시세 급변동 요인을 수집하세요.
{price_ctx}

[분석 및 검증 지침]
1. **익일 시초가 영향 진단 (gap_direction)**:
   - 밤사이 발생한 재료의 임팩트를 냉정히 연산하여 아래 3가지 중 하나로 결정하세요:
     - '갭상승 가능성 높음' (호재 공시, 어닝 서프라이즈, 메가 테마 엮임 등)
     - '갭하락 가능성 높음' (악재 CB 공시, 횡령, 어닝 쇼크, 테마 버블 붕괴 등)
     - '영향 없음 (보합 중립)' (유의미한 신규 호재/악재 공시나 기사가 감지되지 않음)
2. **예상 갭 강도 및 등락 범위 (gap_strength)**:
   - 만약 '갭상승 가능성 높음'인 경우: 예상 상승 폭 범위 제시 (예: "+3.5% ~ +7.0%")
   - 만약 '갭하락 가능성 높음'인 경우: 예상 하락 폭 범위 제시 (예: "-3.0% ~ -6.5%")
   - 영향 없음인 경우: "0.0% ~ +0.5%" 또는 "보합권"으로 표시하세요.
3. **긴급 시간외 이슈 요약 (overnight_issue_summary)**:
   - 최근 24시간 동안 발생하여 내일 아침 갭에 영향을 미치는 핵심 돌발 재료를 1줄로 요약하세요 (예: "3자배정 유상증자 500억 납입 공시 유입", "장 마감 후 어닝 쇼크 실적 공시로 애프터마켓 폭락 중" 등).
   - 아무 이슈가 없다면 "최근 24시간 이내 감지된 돌발 시간외 이슈가 없습니다." 로 기재하세요.
4. **시간외 단일가 및 익일 시초가 대처 행동 강령 (trading_action_guide)**:
   - 투자자가 지금 시간외 단일가 거래(16:00~18:00)나 익일 장 시작 시 뇌동매매를 피하고 손실을 최소화할 수 있는 **구체적인 행동 수칙**을 1~2줄로 지능적으로 제안하세요.
   - 예: "시간외 3자배정 호재이므로 매수를 고려하되, 내일 아침 시초가 +8% 초과 갭상 시 추격 매수를 금지하고 눌림목을 대기하세요."
   - 예: "악재 CB 발행 공시이므로 시간외 단일가에서 즉시 비중 축소(손절매)를 실행하여 리스크를 방어하세요."
5. **익일 매수 적정가 (buy_target)** 및 **손절가 (stop_loss)** — 위 현재가 기준 절대 가격({unit})으로 산출:
   - buy_target: 갭 방향과 이슈를 반영한 익일 매수 적정가. 갭상승이면 추격 자제 후 눌림목 매수가, 갭하락이면 진입 보류 또는 더 낮은 지지가, 보합이면 현재가 부근 지지가.
   - stop_loss: 진입 시 손절 가격. 통상 buy_target 대비 -3% ~ -7% 또는 직전 핵심 지지선 이탈가.
   - 통화기호 없이 숫자만 제시하고(예: 12500), 판단 불가 시 "N/A"로 표기하세요.

반드시 아래 JSON 형식으로만 응답하세요 (설명 없이 JSON 객체만 반환):
{{
  "gap_direction": "갭상승 가능성 높음 또는 갭하락 가능성 높음 또는 영향 없음 (보합 중립)",
  "gap_strength": "예상 갭 등락 폭 (예: +4.0% ~ +8.0%, 없으면 '보합권')",
  "overnight_issue_summary": "최근 24시간 핵심 시간외 이슈 요약 (1줄)",
  "trading_action_guide": "시간외 단일가 및 시초가 대응 행동 수칙 (1~2줄)",
  "buy_target": "익일 매수 적정가 (숫자만, 예: 12500, 불가 시 N/A)",
  "stop_loss": "손절가 (숫자만, 예: 11800, 불가 시 N/A)"
}}"""
    try:
        response = _call_llm(prompt, use_search=True, temperature=0.3, timeout_sec=60)
    except Exception as e:
        print(f"analyze_overnight_gap_risk call error: {e}")
        return {
            "gap_direction": "영향 없음 (보합 중립)",
            "gap_strength": "보합권",
            "overnight_issue_summary": f"RAG 갭 스캔 오류: {str(e)[:50]}",
            "trading_action_guide": "장 마감 후 돌발 공시나 뉴스가 감지되지 않았습니다. 차분한 상시 모니터링을 유지하세요.",
            "buy_target": "N/A",
            "stop_loss": "N/A"
        }

    try:
        return _parse_json_response(response)
    except Exception:
        # 그라운딩이 JSON 대신 마크다운(**key**: value)으로 답한 경우 → 필드 추출 폴백
        md = _extract_md_fields(getattr(response, "text", "") or "")
        if md.get("gap_direction") or md.get("overnight_issue_summary"):
            return {
                "gap_direction":          md.get("gap_direction", "영향 없음 (보합 중립)"),
                "gap_strength":           md.get("gap_strength", "보합권"),
                "overnight_issue_summary": md.get("overnight_issue_summary", "최근 24시간 이내 감지된 돌발 시간외 이슈가 없습니다."),
                "trading_action_guide":   md.get("trading_action_guide", "차분한 상시 모니터링을 유지하세요."),
                "buy_target":             md.get("buy_target", "N/A"),
                "stop_loss":              md.get("stop_loss", "N/A"),
            }
        print("analyze_overnight_gap_risk error: no_json_found (마크다운 추출도 실패)")
        return {
            "gap_direction": "영향 없음 (보합 중립)",
            "gap_strength": "보합권",
            "overnight_issue_summary": "최근 24시간 이내 감지된 돌발 시간외 이슈가 없습니다.",
            "trading_action_guide": "장 마감 후 돌발 공시나 뉴스가 감지되지 않았습니다. 차분한 상시 모니터링을 유지하세요.",
            "buy_target": "N/A",
            "stop_loss": "N/A"
        }


# ── 리딩방 패턴 분석 ──────────────────────────────────────────────────────────

def compute_haseunghoon_signals(opens, highs, lows, closes, volumes, is_kr: bool) -> dict:
    """하승훈式 결정론 기술신호 — 일봉 OHLCV(과거→현재 순 배열)만으로 계산.
    추가 다운로드 없이 _get_trade_indicators의 일봉 데이터로 산출해 패턴 스크리너 점수·AI 컨텍스트에 사용.

    반환:
      amount_ok       - 당일 거래대금 게이트(국내 ≥500억 / 미국 ≥5천만$) 통과 여부
      turnover        - 당일 거래대금 추정(close*volume)
      bollinger_break - 볼린저(20,2) 상단 상향 돌파(오늘 돌파, 어제는 밴드 내)
      macd_hist_cross - MACD(12,26,9) 히스토그램 0 상향 돌파
      dolpa_pullback  - ① 신고가 돌파 후 첫 눌림목(거래량 수축+지지+캔들 전환)
      hsh_score       - 0~5 종합 점수, hsh_label - 요약 라벨
    """
    out = {"amount_ok": False, "turnover": 0.0, "bollinger_break": False,
           "macd_hist_cross": False, "dolpa_pullback": False, "hsh_score": 0, "hsh_label": ""}
    try:
        o = [float(x) for x in opens]; h = [float(x) for x in highs]
        l = [float(x) for x in lows];  c = [float(x) for x in closes]
        v = [float(x) for x in volumes]
        n = len(c)
        if n < 35:
            return out

        # ── ① 거래대금 게이트 ──
        turnover = c[-1] * v[-1]
        thr = 5e10 if is_kr else 5e7
        out["turnover"] = round(turnover, 0)
        out["amount_ok"] = turnover >= thr

        # ── ④ 볼린저(20,2) 상단 상향 돌파 ──
        def _mean(a): return sum(a) / len(a)
        def _std(a):
            m = _mean(a); return (sum((x - m) ** 2 for x in a) / len(a)) ** 0.5
        m20_now,  s20_now  = _mean(c[-20:]),   _std(c[-20:])
        m20_prev, s20_prev = _mean(c[-21:-1]), _std(c[-21:-1])
        up_now, up_prev = m20_now + 2 * s20_now, m20_prev + 2 * s20_prev
        out["bollinger_break"] = c[-1] > up_now and c[-2] <= up_prev

        # ── ④ MACD(12,26,9) 히스토그램 0 상향 돌파 ──
        def _ema_series(a, span):
            k = 2 / (span + 1); e = a[0]; res = [e]
            for x in a[1:]:
                e = x * k + e * (1 - k); res.append(e)
            return res
        ema12 = _ema_series(c, 12); ema26 = _ema_series(c, 26)
        macd = [a - b for a, b in zip(ema12, ema26)]
        sig  = _ema_series(macd, 9)
        hist = [a - b for a, b in zip(macd, sig)]
        out["macd_hist_cross"] = len(hist) >= 2 and hist[-2] <= 0 < hist[-1]

        # ── ① 신고가 돌파 후 첫 눌림목 ──
        ma5 = _mean(c[-5:])
        for j in range(n - 4, n - 1):            # 1~3일 전 봉을 돌파봉 후보로
            if j - 60 < 0:
                continue
            is_60d_high = h[j] >= max(h[j - 60:j + 1])
            big_body    = o[j] > 0 and (c[j] - o[j]) / o[j] >= 0.05
            vol_spike   = v[j] >= 5 * (_mean(v[j - 20:j]) or 1)
            if not (is_60d_high and big_body and vol_spike):
                continue
            after_v = v[j + 1:]; after_l = l[j + 1:]
            if not (1 <= len(after_v) <= 3):
                continue
            vol_contract = min(after_v) <= 0.2 * v[j]          # 거래량 20%↓ 급감
            support_hold = min(after_l) >= o[j]                # 돌파봉 시가 지지(세력 이탈 X)
            near_ma5     = ma5 > 0 and abs(c[-1] - ma5) / ma5 <= 0.02
            rng = h[-1] - l[-1]
            lower_shadow = rng > 0 and (min(o[-1], c[-1]) - l[-1]) / rng >= 0.4
            doji         = rng > 0 and abs(c[-1] - o[-1]) / rng <= 0.1
            if vol_contract and support_hold and near_ma5 and (lower_shadow or doji):
                out["dolpa_pullback"] = True
                break

        # ── 종합 점수·라벨 ──
        score = 0; notes = []
        if out["dolpa_pullback"]:
            score += 3; notes.append("돌파눌림목")
        if out["bollinger_break"]:
            score += 1; notes.append("볼린저상단돌파")
        if out["macd_hist_cross"]:
            score += 1; notes.append("MACD히스토전환")
        if notes and not out["amount_ok"]:
            notes.append("저유동성주의")
        out["hsh_score"] = score
        out["hsh_label"] = " · ".join(notes)
    except Exception:
        pass
    return out


@st.cache_data(ttl=300)   # 5분 — 아래 [왜] 참조
def _get_trade_indicators(ticker: str, buy_date_str: str) -> dict:
    """단일 종목의 기술적 지표를 일봉에서 계산한다 (토스 → FDR/yfinance).

    [왜 캐시하나] 이 함수는 호출될 때마다 일봉 400봉을 새로 받는다. 부르는 곳이 많아서
    (에이전트 스캔·섀도우 리그·종목분석·비교·패턴 스크리너·종목검색 지표 API) 같은 종목을
    몇 분 사이에 여러 번 다시 받았고, 토스가 429(rate-limit-exceeded)로 막기 시작했다
    — 2026-09-15 실측 28건, 27건이 일봉 조회였고 스캔 주기와 정확히 겹쳤다.

    막히면 폴백(FDR/yfinance)이 받아주므로 화면은 정상이다. 문제는 **그 종목만 소스가
    갈린다**는 것이다. v3.170.0에서 "차트와 지표는 같은 소스를 본다"로 통일한 이유가
    2026-09-08 사고였다(현재가가 하루 밀려 상한가 종목이 -23%로 계산되고 손절 5건 발동).
    429가 잦아지면 그 조건이 다시 만들어진다.

    ⚠️ TTL 5분 = 현재가가 최대 5분 묵을 수 있다. 확인하고 받아들인 것이다 —
       이 함수의 current_price는 **표시·점수 계산용**이고(추천 매수구간, 섀도우 후보 지표),
       실제 체결가는 별도 시세 조회를 쓴다. 에이전트 스캔 주기도 30분이다.
       매매 체결에 쓰는 가격을 여기서 가져다 쓰지 말 것 — 그 순간 이 TTL이 사고가 된다.
    """
    import yfinance as yf
    from datetime import datetime

    is_kr = str(ticker).strip().isdigit()
    yf_ticker = f"{ticker}.KS" if is_kr else ticker.upper()

    result: dict = {"ticker": ticker, "buy_date": buy_date_str, "daily": {}, "minute": {}}

    # buy_date 파싱
    buy_dt = None
    if buy_date_str and str(buy_date_str).strip():
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"]:
            try:
                buy_dt = datetime.strptime(str(buy_date_str).strip(), fmt)
                break
            except ValueError:
                continue

    # ── 일봉 지표 ──────────────────────────────────────────────────────────
    # [v3.170.0] 일봉 소스 순서: 토스 → (국내)FDR / (미국)yfinance → FDR
    #
    # 토스를 1차로 둔 이유는 **차트와 소스를 맞추기 위해서**다. 차트(get_kr_daily_chart /
    # us_chart)는 이미 토스를 1차로 쓰는데 지표만 다른 소스를 쓰면, 화면의 차트와 판단에
    # 쓰는 숫자가 어긋난다. 실제로 그 어긋남이 사고를 냈다 — 2026-09-08에 현재가만 하루
    # 밀린 값이 나와 상한가 종목이 -23%로 계산되고 재난 손절이 발동했다(v3.159.0).
    # 토스는 국내·미국 모두 일봉 200봉을 준다(실측: 005930 100봉, NVDA·SMR 각 200봉).
    #
    # ⚠️ 토스는 IP 화이트리스트 방식이라 VPN을 켜거나 회선이 바뀌면 403으로 통째로 막힌다.
    #    그래서 폴백을 반드시 남겨둔다. 200봉이라 52주(252거래일) 범위는 FDR보다 짧지만,
    #    RSI·MA20/60·볼린저는 충분하고 pos_52w는 있는 범위 안에서 계산된다.
    try:
        import FinanceDataReader as fdr
        from datetime import timedelta as _td
        _start = (datetime.now() - _td(days=400)).strftime("%Y-%m-%d")
        hist = None

        # 1차: 토스 (차트와 동일 소스)
        try:
            from data_kr import _toss_daily_df
            _t = _toss_daily_df(str(ticker).strip().zfill(6) if is_kr else yf_ticker, 400)
            if _t is not None and not _t.empty and len(_t) >= 20:
                _t = _t.rename(columns={"open": "Open", "high": "High", "low": "Low",
                                        "close": "Close", "volume": "Volume"})
                if {"Open", "High", "Low", "Close", "Volume"} <= set(_t.columns):
                    hist = _t
        except Exception:
            hist = None

        # 2차: 국내=FDR / 미국=yfinance
        if hist is None or getattr(hist, "empty", True) or len(hist) < 20:
            if is_kr:
                try:
                    hist = fdr.DataReader(str(ticker).strip().zfill(6), _start)
                except Exception:
                    hist = None
            else:
                try:
                    stock = yf.Ticker(yf_ticker)
                    hist = stock.history(period="1y", interval="1d")
                except Exception:
                    hist = None

        # 3차: FDR (미국 최후 폴백)
        if (hist is None or getattr(hist, "empty", True) or len(hist) < 20) and not is_kr:
            try:
                hist = fdr.DataReader(yf_ticker, _start)
            except Exception:
                pass

        # [v3.220.0] 미국: 정규장이 끝나지 않은 봉은 뺀다. 토스는 한국 낮(미국 주간거래)에 그날 봉을
        # 미리 만든다 — 10-29 실측 DELL 오늘 봉 거래량 6,391주(평소 500만+)라 거래량 비율이 0.0이 되고
        # 현재가·RSI도 몇 시간짜리 거래로 계산됐다. 날짜만으로 판정(미국 동부 날짜·16시 마감).
        if hist is not None and not is_kr and not hist.empty:
            try:
                from zoneinfo import ZoneInfo
                from datetime import timedelta
                import pandas as pd
                _et = datetime.now(ZoneInfo("America/New_York"))
                _last_done = _et.date() if _et.hour >= 16 else _et.date() - timedelta(days=1)
                if "datetime" in hist.columns:
                    _dates = pd.to_datetime(hist["datetime"]).dt.date
                else:
                    _dates = pd.Series([getattr(d, "date", lambda: d)() for d in hist.index], index=hist.index)
                _keep = (_dates <= _last_done).values
                if not _keep.all():
                    hist = hist[_keep]
                hist = hist[hist["Close"].notna()]
            except Exception as _pe:
                print(f"[indicators] {ticker} 미완성 봉 정리 실패(무시): {_pe}")

        if hist is not None and not hist.empty and len(hist) >= 20:
            closes  = hist["Close"].values
            volumes = hist["Volume"].values
            opens   = hist["Open"].values

            # RSI(14) — 단순 Wilder 방식
            deltas = [float(closes[i]) - float(closes[i - 1]) for i in range(1, len(closes))]
            gains  = [d if d > 0 else 0.0 for d in deltas]
            losses = [-d if d < 0 else 0.0 for d in deltas]
            avg_g  = sum(gains[-14:]) / 14
            avg_l  = sum(losses[-14:]) / 14
            rsi    = 100 - (100 / (1 + avg_g / avg_l)) if avg_l > 0 else 100.0

            vol_20_avg = sum(float(v) for v in volumes[-20:]) / 20
            vol_ratio  = float(volumes[-1]) / vol_20_avg if vol_20_avg > 0 else 1.0

            n52 = min(len(hist), 252)
            high_52w = float(max(hist["High"].values[-n52:]))
            low_52w  = float(min(hist["Low"].values[-n52:]))
            current  = float(closes[-1])
            pos_52w  = (current - low_52w) / (high_52w - low_52w) * 100 if high_52w > low_52w else 50.0

            ma5  = sum(float(c) for c in closes[-5:]) / 5
            ma20 = sum(float(c) for c in closes[-20:]) / 20
            ma60 = sum(float(c) for c in closes[-60:]) / 60 if len(closes) >= 60 else ma20
            ma_aligned = bool(current > ma5 > ma20 > ma60)

            prev_close = float(closes[-2]) if len(closes) >= 2 else current
            gap_pct    = (float(opens[-1]) - prev_close) / prev_close * 100

            today_change_pct = (current - prev_close) / prev_close * 100 if prev_close > 0 else 0.0

            result["daily"] = {
                "rsi":          round(rsi, 1),
                "volume_ratio": round(vol_ratio, 2),
                "pos_52w_pct":  round(pos_52w, 1),
                "ma_aligned":   ma_aligned,
                "gap_pct":      round(gap_pct, 2),
                "current_price":   round(current, 2),
                "today_change_pct": round(today_change_pct, 2),
                "ma20":            round(ma20, 2),
                "ma60":            round(ma60, 2),
            }
            # 하승훈式 결정론 신호 병합 (추가 다운로드 없이 동일 hist 사용)
            try:
                result["daily"]["hsh"] = compute_haseunghoon_signals(
                    opens, hist["High"].values, hist["Low"].values, closes, volumes, is_kr)
            except Exception:
                pass
            # 자체 ML 확장 피처(모멘텀·MACD·볼린저%b·ATR) — 동일 hist 재사용, ML 승률 예측용
            try:
                from ml_model import _extra_feats
                result["daily"]["ml_extra"] = _extra_feats(
                    [float(x) for x in closes],
                    [float(x) for x in hist["High"].values],
                    [float(x) for x in hist["Low"].values])
            except Exception:
                pass
    except Exception as e:
        result["daily"]["error"] = str(e)[:80]

    # ── 5분봉 지표 (매수일이 60일 이내일 때만) ─────────────────────────────
    try:
        if buy_dt and (datetime.now() - buy_dt).days <= 58:
            stock5 = yf.Ticker(yf_ticker)
            hist5  = stock5.history(period="60d", interval="5m")
            if not hist5.empty:
                buy_date_only = buy_dt.strftime("%Y-%m-%d")
                day_bars = hist5[hist5.index.strftime("%Y-%m-%d") == buy_date_only]
                if not day_bars.empty:
                    h = buy_dt.hour
                    time_class = (
                        "장초반(~10시)"      if h < 10 else
                        "오전(10~12시)"      if h < 12 else
                        "오후초반(12~14시)"  if h < 14 else
                        "오후후반(14시~)"
                    )

                    day_avg_vol = float(day_bars["Volume"].mean()) or 1.0
                    vol_at_buy  = 1.0
                    if buy_dt.hour > 0:
                        best_idx, min_diff = None, float("inf")
                        for idx in day_bars.index:
                            idt = idx.to_pydatetime().replace(tzinfo=None)
                            diff = abs((idt - buy_dt).total_seconds())
                            if diff < min_diff:
                                min_diff, best_idx = diff, idx
                        if best_idx is not None:
                            vol_at_buy = round(float(day_bars.loc[best_idx, "Volume"]) / day_avg_vol, 2)

                    bars_up_to = hist5[hist5.index.strftime("%Y-%m-%d") <= buy_date_only]
                    prev3_bullish = False
                    if len(bars_up_to) >= 3:
                        last3 = bars_up_to.iloc[-3:]
                        prev3_bullish = bool(all(
                            float(last3.iloc[i]["Close"]) > float(last3.iloc[i]["Open"])
                            for i in range(3)
                        ))

                    result["minute"] = {
                        "time_class":      time_class,
                        "vol_at_buy_ratio": vol_at_buy,
                        "prev3_bullish":   prev3_bullish,
                    }
    except Exception as e:
        result["minute"]["error"] = str(e)[:80]

    return result


def analyze_leading_room_patterns() -> dict:
    """리딩방 출처 거래 전체의 기술적 패턴을 집계하고 Gemini로 해석합니다."""
    from db import get_db_conn

    # 리딩방 거래 로드
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT ticker, name, buy_price, sell_price, profit, profit_pct,
                      result, buy_date, sell_date, trade_type, buy_reason
               FROM trade_history
               WHERE LOWER(COALESCE(trade_source,'')) LIKE '%리딩방%'
               ORDER BY sell_date DESC"""
        )
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
    except Exception as e:
        return {"error": f"DB 오류: {e}"}

    if not rows:
        return {"error": "리딩방 출처 거래 내역이 없습니다."}

    total     = len(rows)
    wins      = sum(1 for r in rows if float(r.get("profit", 0) or 0) > 0)
    win_rate  = wins / total * 100
    avg_pct   = sum(float(r.get("profit_pct", 0) or 0) for r in rows) / total

    # 지표 수집
    indicators = []
    for r in rows:
        ind = _get_trade_indicators(
            str(r.get("ticker", "")).strip(),
            str(r.get("buy_date", "")).strip(),
        )
        ind["name"]       = r.get("name", "")
        ind["profit_pct"] = float(r.get("profit_pct", 0) or 0)
        ind["result"]     = r.get("result", "")
        ind["buy_reason"] = str(r.get("buy_reason", "") or "").strip()
        indicators.append(ind)

    def _avg(lst):
        return round(sum(lst) / len(lst), 1) if lst else None

    rsi_vals  = [ind["daily"]["rsi"]          for ind in indicators if "rsi"          in ind["daily"]]
    vol_vals  = [ind["daily"]["volume_ratio"]  for ind in indicators if "volume_ratio" in ind["daily"]]
    pos_vals  = [ind["daily"]["pos_52w_pct"]   for ind in indicators if "pos_52w_pct"  in ind["daily"]]
    gap_vals  = [ind["daily"]["gap_pct"]       for ind in indicators if "gap_pct"      in ind["daily"]]
    ma_cnt    = sum(1 for ind in indicators if ind["daily"].get("ma_aligned"))
    time_dist: dict = {}
    for ind in indicators:
        tc = ind["minute"].get("time_class")
        if tc:
            time_dist[tc] = time_dist.get(tc, 0) + 1
    minute_cnt    = sum(1 for ind in indicators if ind["minute"].get("time_class"))
    prev3_cnt     = sum(1 for ind in indicators if ind["minute"].get("prev3_bullish"))

    agg = {
        "total_trades":          total,
        "win_rate_pct":          round(win_rate, 1),
        "avg_profit_pct":        round(avg_pct, 2),
        "avg_rsi_at_entry":      _avg(rsi_vals),
        "avg_volume_ratio":      _avg(vol_vals),
        "avg_52w_position_pct":  _avg(pos_vals),
        "ma_aligned_rate_pct":   round(ma_cnt / total * 100, 1),
        "avg_gap_pct":           _avg(gap_vals),
        "time_distribution":     time_dist,
        "minute_data_count":     minute_cnt,
        "prev3_bullish_rate_pct": round(prev3_cnt / minute_cnt * 100, 1) if minute_cnt > 0 else None,
    }

    # 리딩방 추천 근거(매수근거) 보유 거래 수
    reason_cnt = sum(1 for ind in indicators if ind.get("buy_reason"))
    agg["buy_reason_count"] = reason_cnt

    # Gemini 분석 프롬프트
    detail_lines = "\n".join(
        f"- {ind.get('name','')}({ind['ticker']}): "
        f"RSI={ind['daily'].get('rsi','N/A')}, "
        f"거래량비율={ind['daily'].get('volume_ratio','N/A')}, "
        f"52주위치={ind['daily'].get('pos_52w_pct','N/A')}%, "
        f"MA정배열={'O' if ind['daily'].get('ma_aligned') else 'X'}, "
        f"갭={ind['daily'].get('gap_pct','N/A')}%, "
        f"매수시간대={ind['minute'].get('time_class','N/A')}, "
        f"이전3봉양봉={'O' if ind['minute'].get('prev3_bullish') else 'X'}, "
        f"수익률={ind['profit_pct']}%"
        + (f", 리딩방추천근거=\"{ind['buy_reason'][:80]}\"" if ind.get("buy_reason") else "")
        for ind in indicators
    )

    prompt = f"""당신은 주식 매매 패턴 분석 전문가입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
아래는 한 투자자의 '리딩방' 출처 실매매 내역과 각 거래 시점의 기술적 지표입니다.

=== 집계 통계 ===
- 총 거래: {total}건 (분봉 데이터 활용 가능: {minute_cnt}건, 리딩방 추천근거 기록: {reason_cnt}건)
- 승률: {win_rate:.1f}%
- 평균 수익률: {avg_pct:.2f}%
- 평균 RSI(14) 매수 시점: {agg['avg_rsi_at_entry']}
- 평균 거래량비율 (20일 평균 대비): {agg['avg_volume_ratio']}배
- 평균 52주 위치: {agg['avg_52w_position_pct']}%
- MA 정배열(5>20>60) 비율: {agg['ma_aligned_rate_pct']}%
- 평균 당일 갭(%): {agg['avg_gap_pct']}%
- 매수 시간대 분포: {time_dist}
- 이전 3봉 양봉 비율: {agg['prev3_bullish_rate_pct']}%

=== 개별 거래 ===
{detail_lines}

위 데이터를 분석해 다음을 작성해주세요:

1. **매수 패턴 특징**: RSI 구간·거래량·시간대·MA 배열 등 반복 패턴
2. **승패 가르는 핵심 요인**: 수익/손실 거래의 구체적 차이
3. **종목 선정 특징**: 52주 위치·거래량·섹터 경향
4. **리딩방 추천 근거 분석** (매수근거가 있는 거래 {reason_cnt}건 기준): 리딩방이 제시한 추천 근거를 테마·논리 유형(예: 실적/수주, 정책수혜, 차트 돌파, 테마 순환, 세력 수급 등)으로 분류하고, **어떤 유형의 근거가 실제 수익/손실로 이어졌는지(근거↔결과 상관)**를 정리하세요. 근거가 비어있는 거래는 이 항목에서 제외. (근거 데이터가 부족하면 '데이터 부족'으로 표기)
5. **개선 권고사항**: 더 높은 승률을 위해 조정할 매수 조건 + 신뢰할 만한/피해야 할 추천 근거 유형
6. **리스크 경고**: 현재 패턴의 주요 위험 요소

투자자가 실제로 활용할 수 있는 구체적 인사이트로 작성해주세요."""

    try:
        response = _call_llm(prompt, use_search=False, temperature=0.5, timeout_sec=90)
        narrative = _strip_hanja(response.text if hasattr(response, "text") else str(response))
    except Exception as e:
        narrative = f"AI 분석 오류: {str(e)}"

    return {
        "agg_stats": agg,
        "ai_narrative": narrative,
        "trades_summary": [
            {
                "ticker":     ind["ticker"],
                "name":       ind.get("name", ""),
                "profit_pct": ind["profit_pct"],
                "rsi":        ind["daily"].get("rsi"),
                "time_class": ind["minute"].get("time_class"),
                "buy_reason": ind.get("buy_reason", ""),
            }
            for ind in indicators
        ],
    }


# ── 패턴 프로파일 빌드 & 저장 ────────────────────────────────────────────────

# 패턴 학습에 포함할 섀도우 전략 (v3.144.0).
# [배경] 'personal' 필터가 `trade_source NOT LIKE '%리딩방%'`인데, 이건 trade_source에
# 개인/리딩방밖에 없던 v2.4.0 시절 조건이다. 섀도우 리그(v3.118.0)가 같은 trade_history를
# 재사용하면서 봇 172건이 통째로 "내 매매 패턴"에 섞였다 — 학습 풀의 76%.
# 그 안에는 **일부러 지도록 만든 대조군**까지 들어 있었다:
#   SHADOW_E(랜덤) 40건 -2.82% 승률 32.5% / SHADOW_F(모멘텀 추격) 32건 -6.57% 승률 34.4%
# "내 것보다 나은 패턴이 있으면 그것도 배운다"는 의도는 맞지만, 눈금자까지 배우면 안 된다.
#
# 포함 기준은 **사전에 정의된 전략 중 랜덤 대조군 대비 우위가 실측된 것**으로 한정한다
# (2026-09-04 측정, 실현 172건):
#   SHADOW_C 이슈×지지구간 승률 61.0%(n=41) z=+2.57 p=0.010 — 국내 70.8% p=0.0024
#   SHADOW_A 눌림목        승률 52.5%(n=40) z=+1.81 p=0.070 — 기준 미달이나 대조군 대비 우위 방향
# ⚠️ "이번 달에 잘한 애를 넣는다"로 확장하지 말 것 — 그 순간부터 생존 편향이다.
#    새 전략을 넣으려면 대조군 대비 유의성을 먼저 재고 이 주석에 근거를 남길 것.
_PROFILE_SHADOW_WHITELIST = ("SHADOW_A", "SHADOW_C")


def _shadow_filter_sql() -> str:
    """섀도우 거래 중 검증된 전략만 통과시키는 SQL 조건."""
    ok = ",".join(f"'{s}'" for s in _PROFILE_SHADOW_WHITELIST)
    return f"(COALESCE(trade_source,'') <> '섀도우' OR UPPER(COALESCE(owner,'')) IN ({ok}))"


def build_pattern_profile(source: str = 'all') -> dict:
    """패턴 프로파일 빌드 및 DB 저장. (멀티유저: 전 유저 거래 통합 학습)
    source:
      'all'      — 개인 + 리딩방 + 검증된 섀도우(A·C) (v1 + v2 저장)
      'personal' — 리딩방 제외 + 검증된 섀도우(A·C)만 (전 유저, v2 저장)
      'leading'  — 리딩방 거래만 (전 유저, v2 저장)
    어느 경우든 미검증 섀도우(B·D·E·F)는 제외된다 — _PROFILE_SHADOW_WHITELIST 주석 참조.
    가중치: 기본 1배, 최근 30일 2배, 리딩방+screener_matched 추가 2배
    """
    from db import get_db_conn, save_pattern_profile, save_pattern_profile_v2
    from datetime import datetime, timedelta

    # owner 제한 없음 — 모든 사용자의 거래를 학습 풀에 통합 (Phase 6)
    _shadow = _shadow_filter_sql()
    if source == 'personal':
        where = f"WHERE LOWER(COALESCE(trade_source,'')) NOT LIKE '%리딩방%' AND {_shadow}"
    elif source == 'leading':
        where = "WHERE LOWER(COALESCE(trade_source,'')) LIKE '%리딩방%'"
    else:
        where = f"WHERE {_shadow}"

    conn = get_db_conn()
    cursor = conn.cursor()
    cursor.execute(
        f"""SELECT ticker, name, buy_price, sell_price, profit, profit_pct,
                  result, buy_date, sell_date, trade_source, owner,
                  COALESCE(screener_matched, 0) AS screener_matched
           FROM trade_history
           {where}
           ORDER BY sell_date DESC"""
    )
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()

    if not rows:
        return {"error": "거래 기록 없음"}

    now = datetime.now()
    cutoff_recent = now - timedelta(days=30)

    # 각 거래에 지표 수집 (수익 거래 위주로 패턴 추출)
    win_indicators = []
    loss_indicators = []

    for r in rows:
        profit = float(r.get("profit", 0) or 0)
        ticker = str(r.get("ticker", "")).strip()
        buy_date = str(r.get("buy_date", "")).strip()
        if not ticker:
            continue

        ind = _get_trade_indicators(ticker, buy_date)

        sell_date_str = str(r.get("sell_date", ""))[:10]
        try:
            sell_dt = datetime.strptime(sell_date_str, "%Y-%m-%d")
            recency_bonus = 1 if sell_dt >= cutoff_recent else 0
        except Exception:
            recency_bonus = 0

        # 리딩방 + screener_matched: 스크리너 확인 신호로 2배 부스트
        is_screener_confirmed = (
            "리딩방" in str(r.get("trade_source", ""))
            and int(r.get("screener_matched", 0) or 0) == 1
        )
        weight = (1 + recency_bonus) * (2 if is_screener_confirmed else 1)

        for _ in range(weight):
            if profit > 0:
                win_indicators.append(ind)
            else:
                loss_indicators.append(ind)

    total = len(rows)
    win_count = sum(1 for r in rows if float(r.get("profit", 0) or 0) > 0)

    def _extract_range(indicators, key, sub="daily"):
        vals = [ind[sub].get(key) for ind in indicators if ind[sub].get(key) is not None]
        if not vals:
            return None
        vals_sorted = sorted(vals)
        n = len(vals_sorted)
        return {
            "min":    round(vals_sorted[0], 1),
            "max":    round(vals_sorted[-1], 1),
            "avg":    round(sum(vals_sorted) / n, 1),
            "p25":    round(vals_sorted[int(n * 0.25)], 1),
            "p75":    round(vals_sorted[int(n * 0.75)], 1),
        }

    # 승리 거래 패턴 지표
    win_rsi         = _extract_range(win_indicators, "rsi")
    win_vol_ratio   = _extract_range(win_indicators, "volume_ratio")
    win_pos_52w     = _extract_range(win_indicators, "pos_52w_pct")
    win_gap         = _extract_range(win_indicators, "gap_pct")
    win_ma_rate     = (sum(1 for ind in win_indicators if ind["daily"].get("ma_aligned")) / len(win_indicators) * 100) if win_indicators else 0

    win_time_dist: dict = {}
    for ind in win_indicators:
        tc = ind["minute"].get("time_class")
        if tc:
            win_time_dist[tc] = win_time_dist.get(tc, 0) + 1

    # 손실 거래 패턴 (반대로 피해야 할 조건 파악용)
    loss_rsi        = _extract_range(loss_indicators, "rsi")
    loss_vol_ratio  = _extract_range(loss_indicators, "volume_ratio")

    profile = {
        "total_trades":    total,
        "win_count":       win_count,
        "win_rate_pct":    round(win_count / total * 100, 1) if total else 0,
        "avg_profit_pct":  round(sum(float(r.get("profit_pct", 0) or 0) for r in rows) / total, 2) if total else 0,
        # 승리 패턴 지표
        "win": {
            "rsi":          win_rsi,
            "volume_ratio": win_vol_ratio,
            "pos_52w_pct":  win_pos_52w,
            "gap_pct":      win_gap,
            "ma_aligned_rate_pct": round(win_ma_rate, 1),
            "time_dist":    win_time_dist,
        },
        # 손실 패턴 (피해야 할 조건)
        "loss": {
            "rsi":          loss_rsi,
            "volume_ratio": loss_vol_ratio,
        },
        "data_sources": list(set(str(r.get("trade_source", "")) for r in rows)),
    }

    if source == 'all':
        save_pattern_profile(profile, total)
    save_pattern_profile_v2(profile, total, source)
    return profile


def _score_stock_against_profile(ind: dict, profile: dict) -> float:
    """종목 지표를 패턴 프로파일과 비교해 net 점수 반환 (0~100).

    - 승리 패턴과의 유사도에서 손실 패턴 페널티를 차감
    - 승률이 낮을수록 점수를 중립(50)으로 수렴시켜 과신 방지
    """
    if not profile or "win" not in profile:
        return 50.0

    win_rate    = profile.get("win_rate_pct", 50)
    trade_count = profile.get("total_trades", 0)

    # 데이터 부족 또는 승률 극히 낮으면 중립 반환
    if trade_count < 10 or win_rate < 30:
        return 50.0

    # 신뢰도 계수: 승률 30% → 0, 70% 이상 → 1.0 으로 선형 보간
    reliability = min(1.0, max(0.0, (win_rate - 30) / 40))

    def _range_score(val, rng):
        """해당 지표가 범위 내에 얼마나 부합하는지 0~100 반환"""
        if val is None or rng is None:
            return None
        p25, p75 = rng.get("p25"), rng.get("p75")
        avg = rng.get("avg")
        if p25 is None or p75 is None:
            return None
        span = (p75 - p25) or 1.0
        if p25 <= val <= p75:
            return 100.0
        elif avg is not None:
            dist = abs(val - avg)
            return max(0.0, 100.0 - (dist / span) * 80)
        return 0.0

    win  = profile["win"]
    loss = profile.get("loss", {})

    # ── 승리 패턴 점수 ──────────────────────────────────────────
    win_parts, win_weights = [], []

    s = _range_score(ind["daily"].get("rsi"),          win.get("rsi"))
    if s is not None: win_parts.append(s); win_weights.append(30)

    s = _range_score(ind["daily"].get("volume_ratio"), win.get("volume_ratio"))
    if s is not None: win_parts.append(s); win_weights.append(25)

    s = _range_score(ind["daily"].get("pos_52w_pct"),  win.get("pos_52w_pct"))
    if s is not None: win_parts.append(s); win_weights.append(20)

    s = _range_score(ind["daily"].get("gap_pct"),      win.get("gap_pct"))
    if s is not None: win_parts.append(s); win_weights.append(10)

    ma_win_rate = win.get("ma_aligned_rate_pct", 50) / 100
    ma_score    = (ma_win_rate * 100) if ind["daily"].get("ma_aligned") else ((1 - ma_win_rate) * 30)
    win_parts.append(ma_score); win_weights.append(15)

    total_w   = sum(win_weights)
    raw_win   = sum(s * w for s, w in zip(win_parts, win_weights)) / total_w if total_w else 50.0

    # ── 손실 패턴 페널티 ────────────────────────────────────────
    loss_parts, loss_weights = [], []

    s = _range_score(ind["daily"].get("rsi"),          loss.get("rsi"))
    if s is not None: loss_parts.append(s); loss_weights.append(30)

    s = _range_score(ind["daily"].get("volume_ratio"), loss.get("volume_ratio"))
    if s is not None: loss_parts.append(s); loss_weights.append(25)

    loss_total_w = sum(loss_weights)
    loss_score   = sum(s * w for s, w in zip(loss_parts, loss_weights)) / loss_total_w if loss_total_w else 0.0

    # 손실 패턴 유사도가 높을수록 최대 25점 차감
    penalty = loss_score * 0.25

    # ── 최종 점수 ───────────────────────────────────────────────
    # 승률이 낮으면 중립(50)으로 수렴 — 신뢰 없는 프로필이 결과를 왜곡하지 않도록
    net = raw_win - penalty
    final = 50 + (net - 50) * reliability

    return round(max(0.0, min(100.0, final)), 1)


def screen_by_my_pattern(market: str = "kr") -> dict:
    """오늘 거래량·등락률 상위 종목 중 패턴 프로파일(개인+리딩방 교집합)에 가장 가까운 종목을 추천합니다.
    [v3.220.0] market="us"면 S&P500 눌림목 후보(pullback_universe.build_us)만 같은 산식으로 채점한다.
    국내 전용 신호(거래량·등락률 순위·돌파직전 분봉·수급 순위)는 미국에 없어 건너뛴다."""
    market = "us" if str(market).lower() == "us" else "kr"
    import requests as req_lib
    from db import load_pattern_profile, load_pattern_profile_v2

    # 1. 프로파일 로드 — v2(개인/리딩방 분리) 우선, 없으면 v1 폴백
    personal_profile = load_pattern_profile_v2('personal')
    leading_profile  = load_pattern_profile_v2('leading')
    dual_mode = (
        personal_profile and personal_profile.get('total_trades', 0) >= 5 and
        leading_profile  and leading_profile.get('total_trades', 0) >= 5
    )

    profile = load_pattern_profile()
    if not profile:
        profile = build_pattern_profile('all')
        if "error" in profile:
            return {"error": profile["error"]}

    # 1-b. 프로필 신뢰도 검증
    win_rate    = profile.get("win_rate_pct", 0)
    trade_count = profile.get("total_trades", 0)

    if trade_count < 15:
        return {
            "error": f"거래 데이터 부족 ({trade_count}건). 최소 15건 이상의 완료된 거래가 있어야 패턴이 의미 있게 작동합니다.",
            "profile_warning": "data_insufficient",
        }
    if win_rate < 40:
        return {
            "error": (
                f"패턴 프로필 신뢰도 낮음 (승률 {win_rate}%). "
                "승률이 40% 미만이면 스크리너가 오히려 손실 패턴을 반복 추천할 수 있습니다. "
                "거래 전략을 먼저 점검해보세요."
            ),
            "profile_warning": "low_win_rate",
            "win_rate": win_rate,
            "total_trades": trade_count,
        }

    # 40~50%: 경고 포함해서 계속 진행
    reliability_warning = None
    if win_rate < 50:
        reliability_warning = f"승률 {win_rate}% — 참고용으로만 활용하세요 (손실 패턴 페널티 적용 중)"

    # 2. 후보 수집
    if market == "us":
        # 미국: 시장 전체(S&P500) 눌림목 후보만. 국내 순위·분봉·수급 신호는 미국에 없다.
        candidates: dict[str, dict] = {}
        prebreak_map: dict[str, dict] = {}
        already_surged: set[str] = set()
        try:
            from pullback_universe import load as _load_pullback
            for _u in _load_pullback(market="us"):
                _cc = str(_u.get("code", "")).strip().upper()
                if _cc:
                    candidates[_cc] = {"code": _cc, "name": _u.get("name", ""), "signal": "pullback"}
        except Exception as _e:
            print(f"[screener US] 눌림목 후보 로드 오류: {_e}")
        if not candidates:
            return {"error": "오늘은 조건(추세 안 조정·거래량 평소 이하·RSI 30~55)에 맞는 미국 종목이 없습니다. "
                             "후보 목록은 매일 아침 07시에 새로 만들어집니다.", "market": "us"}
    else:
        # 2. 오늘 거래량·등락률 상위 종목 수집
        candidates: dict[str, dict] = {}

        BASE = "http://127.0.0.1:8000"
        def _extract_code(item: dict) -> str:
            raw = item.get("종목코드") or item.get("code") or item.get("ticker") or ""
            return str(raw).strip().zfill(6)

        def _extract_name(item: dict) -> str:
            return str(item.get("종목명") or item.get("name") or "")

        volume_list: list = []
        change_list: list = []
        try:
            vol_r = req_lib.get(f"{BASE}/api/kr/volume-ranking?market=ALL", timeout=10,
                                headers={"ngrok-skip-browser-warning": "69420"})
            volume_list = vol_r.json() if vol_r.ok else []
            for item in volume_list:
                code = _extract_code(item)
                if code and code != "000000":
                    candidates[code] = {"code": code, "name": _extract_name(item), "signal": "volume"}
        except Exception as e:
            print(f"[screener] volume-ranking 오류: {e}")

        try:
            chg_r = req_lib.get(f"{BASE}/api/kr/change-ranking?market=ALL&direction=up", timeout=10,
                                headers={"ngrok-skip-browser-warning": "69420"})
            change_list = chg_r.json() if chg_r.ok else []
            for item in change_list:
                code = _extract_code(item)
                if code and code != "000000":
                    if code in candidates:
                        candidates[code]["signal"] = "both"
                    else:
                        candidates[code] = {"code": code, "name": _extract_name(item), "signal": "change"}
        except Exception as e:
            print(f"[screener] change-ranking 오류: {e}")

        # 2-b. 돌파 직전(pre-breakout) 후보 시그널 주입 — '오르기 전' 종목을 우선 포착하기 위함.
        #      등락률 -2~+8% 구간(아직 안 터졌지만 거래량 유입)을 분봉으로 검증해 signal_score(0~5) 부여.
        prebreak_map: dict[str, dict] = {}   # code -> {score, label}
        already_surged: set[str] = set()     # 오늘 +8%↑ 이미 급등 (추격 페널티 대상)
        try:
            pb_enriched, pb_done = _compute_prebreakout_signals(volume_list, change_list)
            for s in pb_enriched:
                code = str(s.get("종목코드", "")).strip().zfill(6)
                if not code or code == "000000":
                    continue
                sig = s.get("_signal", {}) or {}
                prebreak_map[code] = {"score": sig.get("signal_score", 0) or 0, "label": sig.get("signal_label", "") or ""}
                # pre-breakout 후보가 후보군에 없으면 추가 (거래량/등락률 랭킹 밖이어도 포착)
                if code not in candidates:
                    candidates[code] = {"code": code, "name": _extract_name(s), "signal": "prebreakout"}
            for s in pb_done:
                code = str(s.get("종목코드", "")).strip().zfill(6)
                if code and code != "000000":
                    already_surged.add(code)
        except Exception as e:
            print(f"[screener] prebreakout 계산 오류: {e}")

        # 2-c. 시장 전체 눌림목 후보 편입 [v3.219.0]
        #   종전(v3.106.0)엔 즐겨찾기+보유를 넣고 맨 앞에 세웠다 — 내 승리 패턴(거래량 조용한 눌림목)이
        #   급등 순위엔 안 잡혀서였다. 그 결과 10-29 기준 최근 15일 픽의 91%가 즐겨찾기 25종목이었다
        #   (사용자: "너무 한정적"). 이제 pullback_universe가 하루 한 번 코스피·코스닥 시총 1,000억+
        #   전체에서 같은 조건(추세 안 조정·거래량 조용·RSI 중립 이하·5일 급등 아님)으로 추린 목록을 쓴다.
        #   즐겨찾기 종목도 조건을 통과하면 여기 들어온다 — 특별 대우만 없앴다.
        try:
            from pullback_universe import load as _load_pullback
            for _u in _load_pullback():
                _cc = str(_u.get("code", "")).zfill(6)
                if _cc and _cc != "000000" and _cc not in candidates:
                    candidates[_cc] = {"code": _cc, "name": _u.get("name", ""), "signal": "pullback"}
        except Exception as _e:
            print(f"[screener] 시장 전체 눌림목 편입 오류: {_e}")

        # 채점 우선순위 정렬: 시장 전체 눌림목·pre-breakout 후보를 앞으로 →
        #   [:60] 컷에서 눌림목 종목이 누락되지 않게.
        candidates = dict(
            sorted(candidates.items(),
                   key=lambda kv: (kv[1].get("signal") == "pullback",
                                   prebreak_map.get(kv[0], {}).get("score", 0)),
                   reverse=True)
        )

    if not candidates:
        return {"error": "시장 데이터를 가져오지 못했습니다. 백엔드 서버가 실행 중인지 확인해주세요."}

    # 3. 각 종목 지표 수집 + 패턴 매칭 점수 계산
    # 시나리오에 등장한 종목 맵 미리 로드 (보너스 점수용)
    from db import load_scenario_stocks_set, load_agent_learning_summary
    scenario_map = load_scenario_stocks_set()

    # AI 에이전트 자기학습 규칙 로드 (조건별 승률 보정용)
    agent_learning = load_agent_learning_summary()
    agent_rules = {r["label"]: r for r in agent_learning.get("rules", [])} if agent_learning.get("sample", 0) >= 5 else {}

    # ── 객관적 시장 신호 주입: 외국인·기관 순매수(수급) + 핫섹터 ──
    # 내 패턴 매칭(주관)에만 의존하지 않도록 실시간 타점포착이 쓰는 신호를 가점으로 반영.
    supply_map: dict[str, dict] = {}   # code -> {rank, frgn, orgn}
    try:
        from data_kr import get_kr_frgn_inst_rank
        _inv = [] if market == "us" else (
            (get_kr_frgn_inst_rank("J", 30, "buy") or []) + (get_kr_frgn_inst_rank("Q", 30, "buy") or []))
        for _i, _s in enumerate(_inv):
            _c = str(_s.get("종목코드", "")).strip().zfill(6)
            if _c and _c not in supply_map:
                supply_map[_c] = {"rank": _i, "frgn": _s.get("외국인순매수", 0), "orgn": _s.get("기관순매수", 0)}
    except Exception as _e:
        print(f"[screener] 수급 랭킹 로드 실패: {_e}")

    hot_code_map: dict[str, str] = {}   # code -> 핫섹터 키워드
    try:
        _hs = get_hot_sectors_nowait() if market == "kr" else None
        if _hs:
            for _sec in _hs.get("sectors", []):
                _kw = _sec.get("keyword", "")
                for _hc in _sec.get("hot_codes", []) or []:
                    _hcs = str(_hc).strip().zfill(6)
                    if _hcs and _hcs not in hot_code_map:
                        hot_code_map[_hcs] = _kw
    except Exception as _e:
        print(f"[screener] 핫섹터 로드 실패: {_e}")

    def _agent_score_adjust(daily: dict) -> tuple[float, str]:
        """에이전트 학습 규칙으로 점수 보정. 반환: (보정점수, 매칭규칙라벨)"""
        if not agent_rules:
            return 0.0, ""
        rsi = daily.get("rsi")
        ma  = daily.get("ma_aligned")
        vr  = daily.get("volume_ratio")
        p52 = daily.get("pos_52w_pct")
        # 현재 종목 상태에 해당하는 규칙 찾기
        matched = []
        if rsi is not None:
            if rsi < 40: matched.append("RSI 40 미만 매수")
            elif rsi < 60: matched.append("RSI 40~60 매수")
            else: matched.append("RSI 60 이상 매수")
        if ma: matched.append("MA 정배열 매수")
        if vr and vr >= 2: matched.append("거래량 2배+ 매수")
        if p52 and p52 >= 80: matched.append("52주 고점권 매수")

        best_adj, best_label = 0.0, ""
        for label in matched:
            rule = agent_rules.get(label)
            if not rule:
                continue
            # 승률 50% 기준으로 ±보정 (승률 70% → +6점, 30% → -6점, 최대 ±10)
            adj = max(-10, min(10, (rule["win_rate"] - 50) * 0.3))
            if abs(adj) > abs(best_adj):
                best_adj, best_label = adj, f"{label} 승률 {rule['win_rate']}%"
        return round(best_adj, 1), best_label

    scored: list[dict] = []
    hard_filtered: list[dict] = []   # 실측 저승률 구간이라 추천에서 제외한 후보 (투명성용)
    for code, meta in list(candidates.items())[:60]:   # 최대 60개 (눌림목 유니버스 포함)
        ind = _get_trade_indicators(code, "")           # buy_date 없이 일봉만

        # ── 실측 하드 필터 (v3.111.0) — ML 감점(±12점)으로는 부족한 '독성 구간' 원천 차단 ──
        # ml_training_samples 561건(d7 라벨) 실측(2026-07-06): 아래 조건 해당 표본은
        # 승률 23.3%·평균 -6.4%(누적 -576%), 나머지는 48.6%·+1.47%(누적 +691%).
        # 독성의 원천은 5일 급등(mom_5) — RSI·거래량 폭증은 급등과 겹칠 때만 유해해서
        # 단독으론 안 거르고 mom_5≥5와 결합해서만 거른다(조용한 고RSI·눌림목 거래량 유입은 통과).
        _fd  = ind["daily"]; _fmx = _fd.get("ml_extra") or {}
        _fm5 = _fmx.get("mom_5"); _fvr = _fd.get("volume_ratio"); _frsi = _fd.get("rsi")
        _toxic = []
        if _fm5 is not None:
            if _fm5 >= 10:
                _toxic.append(f"5일 +{_fm5}% 급등(해당구간 실측 승률 22%)")
            elif _fm5 >= 5:
                if _frsi is not None and _frsi >= 70:
                    _toxic.append(f"5일 +{_fm5}%·RSI {_frsi} 과열 추격(실측 승률 20%)")
                if _fvr is not None and _fvr >= 4:
                    _toxic.append(f"5일 +{_fm5}%·거래량 {_fvr}배 폭증 추격(실측 승률 13%)")
        # ── 섀도우 실측 과열 필터 (v3.225.0) ──
        # [왜] 사용자가 6/29 이후 매매를 안 해 개인 패턴 프로필이 굳었다. 대신 섀도우가 매일 사고판
        # 확정 거래 738건(중복 제거·E 제외, 7~11월)을 시장 대비·비용 차감으로 다시 채점했다(11-18).
        # 전체 44.0%에 비해 아래 구간은 앞·뒤 절반 모두 꼴찌권이었다 — 시장 탓이 아니라 자리 탓.
        #   52주 고점권 80%+ 30.8%(30.8/30.8) · 거래량 2배+ 30.8%(22.2/39.1)
        #   20일선 +10%↑ 32.5%(27.7/37.3) · RSI 65+ 34.4%(29.6/39.0) · 5일 +5~10% 30.6%(29.2/32.0)
        # 하나라도 해당 257건 36.6% vs 해당 없음 481건 48.0% (shadow_pattern_stats.HOT_RULES와 같은 문턱 —
        # 바꾸면 거기도 같이 바꿀 것. 매주 재계산 표와 VERIFY.md V33 판정이 그 정의를 쓴다).
        # SCREENER_SHADOW_FILTER=0 으로 끈다.
        if not _toxic and os.environ.get("SCREENER_SHADOW_FILTER", "1") != "0":
            _fp52 = _fd.get("pos_52w_pct")
            _fma20 = (round((float(_fd["current_price"]) / float(_fd["ma20"]) - 1) * 100, 2)
                      if _fd.get("ma20") and _fd.get("current_price") else None)
            if _fm5 is not None and 5 <= _fm5 < 10:
                _toxic.append(f"5일 +{_fm5}% 상승 추격(섀도우 실측 시장 대비 승률 31%)")
            if _frsi is not None and _frsi >= 65:
                _toxic.append(f"RSI {_frsi} 과열(섀도우 실측 34%)")
            if _fma20 is not None and _fma20 >= 10:
                _toxic.append(f"20일선 +{_fma20}% 이격(섀도우 실측 33%)")
            if _fvr is not None and _fvr >= 2:
                _toxic.append(f"거래량 {_fvr}배 급증(섀도우 실측 31%)")
            if _fp52 is not None and _fp52 >= 80:
                _toxic.append(f"52주 고점권 {_fp52}%(섀도우 실측 31%)")
        if _toxic:
            hard_filtered.append({"code": code, "name": meta.get("name", ""),
                                  "reason": " · ".join(_toxic)})
            continue
        if dual_mode:
            p_score = _score_stock_against_profile(ind, personal_profile)
            l_score = _score_stock_against_profile(ind, leading_profile)
            match_score = round((p_score * l_score) ** 0.5, 1)  # 기하평균: 둘 다 높아야 높은 점수
        else:
            p_score = None
            l_score = None
            match_score = _score_stock_against_profile(ind, profile)
        if meta.get("signal") == "both":
            match_score = min(100, match_score + 8)

        # 시나리오 매칭 보너스 — 등장 횟수당 +3점 (최대 +10)
        scenario_count = scenario_map.get(code, 0)
        if scenario_count > 0:
            match_score = min(100, match_score + min(10, scenario_count * 3))

        # AI 에이전트 자기학습 보정 — 검증된 조건별 승률 반영 (±10점)
        agent_adj, agent_label = _agent_score_adjust(ind["daily"])
        if agent_adj != 0:
            match_score = max(0, min(100, match_score + agent_adj))

        # ── 객관적 시장 신호 가점 ──
        # 외국인·기관 순매수(수급): 스마트머니 매집 = 객관적 강세. 상위일수록 가점 (최대 +10)
        sup = supply_map.get(code)
        supply_signal = None
        if sup:
            supply_bonus = 10 if sup["rank"] < 10 else 6
            match_score = min(100, match_score + supply_bonus)
            _f = sup.get("frgn", 0) or 0; _o = sup.get("orgn", 0) or 0
            _who = "외국인·기관" if (_f > 0 and _o > 0) else ("외국인" if _f > 0 else "기관")
            supply_signal = f"{_who} 순매수 상위"
        # 핫섹터 소속: 오늘 주도 테마 = 객관적 모멘텀 (+6)
        hot_sector = hot_code_map.get(code)
        if hot_sector:
            match_score = min(100, match_score + 6)

        # ── 모멘텀 단계 판정: 돌파직전 / 강한추세지속(대시세 후보) / 과열추격 ──
        # '이미 올랐다'고 무조건 감점하지 않음. 추세가 살아있으면(대시세 가능) 가점, 과열일 때만 감점.
        _d   = ind["daily"]
        _rsi = _d.get("rsi"); _chg = _d.get("today_change_pct")
        _ma  = _d.get("ma_aligned"); _vr = _d.get("volume_ratio"); _p52 = _d.get("pos_52w_pct")
        pb = prebreak_map.get(code)
        pb_score = (pb.get("score", 0) if pb else 0) or 0
        pb_label = pb.get("label", "") if pb else ""
        surged = code in already_surged
        momentum_stage = ""
        if pb_score >= 2 and not surged:
            # 돌파 직전 — 오르기 전 우선 포착
            momentum_stage = "prebreak"
            match_score = min(100, match_score + min(13, pb_score * 2.6))  # signal_score 5 → +13
        elif surged:
            # 이미 +8%↑ 급등 — 과열 vs 강한 추세 지속 구분
            exhausted = bool((_rsi is not None and _rsi >= 80) or (_chg is not None and _chg >= 18))
            strong    = bool(_ma and _vr is not None and _vr >= 2.0 and (_rsi is None or _rsi < 75))
            if exhausted:
                momentum_stage = "exhausted"
                match_score = max(0, match_score - 12)   # 파라볼릭/과매수 → 추격 감점
            elif strong:
                momentum_stage = "runner"
                match_score = min(100, match_score + 5)   # 추세 살아있는 대시세 후보 → 소폭 가점
            else:
                momentum_stage = "extended"               # 이미 올랐고 추세 애매 → 중립(보정 없음)
        elif pb_score:
            # 약한 돌파직전 시그널(1점) — 소폭만 반영
            momentum_stage = "prebreak"
            match_score = min(100, match_score + pb_score * 1.5)

        # ── 현재가 기반 추천 매수 구간 + 과열(추격 주의) 판정 ──
        cur   = ind["daily"].get("current_price")
        chg   = ind["daily"].get("today_change_pct")
        ma20  = ind["daily"].get("ma20")
        rsi_v = ind["daily"].get("rsi")
        p52   = ind["daily"].get("pos_52w_pct")
        is_kr = str(code).strip().isdigit()
        buy_low = buy_high = None
        entry_comment = None
        overheated = False
        if cur:
            # 모멘텀(이미 오른) 종목 추격 방지 — 현재가 약간 아래 눌림목 구간 권장
            overheated = bool((p52 is not None and p52 >= 85) or (chg is not None and chg >= 8) or (rsi_v is not None and rsi_v >= 75))
            low_mult, high_mult = (0.96, 0.99) if overheated else (0.985, 1.0)
            raw_high = cur * high_mult
            raw_low  = cur * low_mult
            # 20일선은 현재가 아래에 있을 때만 받침(하단)으로 쓴다. [v3.220.1]
            # 종전엔 max(현재가×비율, 20일선)이라 주가가 20일선 아래(=눌림목, 이 스크리너가 찾는 자리)면
            # 하단이 상단보다 커졌고, 역전 방지 min()이 둘을 같게 만들어 '493.79 ~ 493.79'처럼 한 점이 됐다.
            if ma20 and ma20 < raw_high:
                raw_low = max(raw_low, ma20)
            if is_kr:
                buy_low, buy_high = int(round(raw_low)), int(round(raw_high))
            else:
                buy_low, buy_high = round(raw_low, 2), round(raw_high, 2)
            entry_comment = ("이미 과열 구간 — 추격 자제, 눌림목 대기 권장" if overheated
                             else "현재가 부근 분할 매수 가능 (이탈 시 손절)")

        # ── 하승훈式 결정론 신호 가점 (돌파눌림목 +3·볼린저상단돌파 +1·MACD히스토전환 +1 → 점수 환산, 최대 +8) ──
        hsh = ind["daily"].get("hsh") or {}
        hsh_score = int(hsh.get("hsh_score", 0) or 0)
        if hsh_score > 0:
            match_score = min(100, match_score + min(8, hsh_score * 1.6))

        # ── 자체 ML 승률 게이트 (v3.108.0) — 우리 매매결과로 학습된 확률을 점수에 반영 ──
        # 학습만 하고 소비처가 없던 predict_win_proba를 여기서 처음 배선. 로컬·무과금.
        # d7(스윙) 확률 기준 ±12점: 확률 50%=중립, 30%면 -6, 15%면 -10.5 (저확률 후보 강제 강등).
        ml_p3 = ml_p7 = ml_p20 = None
        try:
            from ml_model import predict_win_proba
            _mlf = {
                "rsi": _d.get("rsi"), "ma_aligned": 1.0 if _d.get("ma_aligned") else 0.0,
                "pos_52w": _d.get("pos_52w_pct"), "vol_ratio": _d.get("volume_ratio"),
                "is_us": 0.0 if str(code).strip().isdigit() else 1.0,
            }
            _mlf.update(ind["daily"].get("ml_extra") or {})
            ml_p7 = predict_win_proba(_mlf, "d7")
            ml_p3 = predict_win_proba(_mlf, "d3")
            ml_p20 = predict_win_proba(_mlf, "d20")
            # [v3.136.0] 예측값은 계속 기록하되(사후검증·재학습 판정용) 점수 보정은 게이트로 차단.
            # 실전 AUC 0.524(d7)로 복귀 기준 미달 — 노이즈로 후보 순위를 흔들지 않는다.
            from ml_model import ml_decisions_enabled
            if ml_p7 is not None and ml_decisions_enabled():
                match_score = max(0, min(100, match_score + max(-12.0, min(12.0, (ml_p7 - 50) * 0.3))))
        except Exception as _me:
            print(f"[screener ml] {code} 예측 실패: {_me}")

        match_score = round(match_score, 1)   # 누적 보정으로 생긴 부동소수점 오차 정리

        # ── 모멘텀 진단 한 줄(결정론) — '왜 지금 올라와 있나 / 남은 여력 근거'를 카드에 직접 표시 ──
        _vr = ind["daily"].get("volume_ratio"); _ma = ind["daily"].get("ma_aligned")
        def _f(v): return v if v is not None else "?"
        _chg_s = f"{'+' if (chg or 0) >= 0 else ''}{_f(chg)}%"
        if momentum_stage == "prebreak":
            momentum_note = f"🚀 돌파 직전 — 아직 본격 상승 전. {pb_label or '돌파 시그널'} 포착 (RSI {_f(rsi_v)}·거래량 {_f(_vr)}배). 오르기 전 선진입 자리"
        elif momentum_stage == "runner":
            momentum_note = f"🔥 강한 추세 지속 — {'정배열·' if _ma else ''}거래량 {_f(_vr)}배·52주 {_f(p52)}%. 당일 {_chg_s}이지만 추세 살아있어 추가 여력 (눌림목 분할 진입)"
        elif momentum_stage == "exhausted":
            momentum_note = f"⚠️ 과열 — 당일 {_chg_s}·RSI {_f(rsi_v)}·52주 {_f(p52)}%. 이미 상승분 반영, 추격 위험. 눌림목 대기 권장"
        elif momentum_stage == "extended":
            momentum_note = f"➖ 이미 {_chg_s} 상승 — 추세 애매(중립). 추가 재료·수급 근거 없으면 관망"
        else:
            momentum_note = f"52주 {_f(p52)}%·RSI {_f(rsi_v)}·거래량 {_f(_vr)}배"

        scored.append({
            "code":           code,
            "name":           meta["name"],
            "signal":         meta["signal"],
            "match_score":    match_score,
            "momentum_note":  momentum_note,
            "personal_score": p_score,
            "leading_score":  l_score,
            "scenario_count": scenario_count,
            "agent_adjust":   agent_adj,
            "agent_label":    agent_label,
            "rsi":            ind["daily"].get("rsi"),
            "vol_ratio":      ind["daily"].get("volume_ratio"),
            "pos_52w":        ind["daily"].get("pos_52w_pct"),
            "ma_aligned":     ind["daily"].get("ma_aligned"),
            "gap_pct":        ind["daily"].get("gap_pct"),
            "current_price":  cur,
            "today_change_pct": chg,
            "buy_low":        buy_low,
            "buy_high":       buy_high,
            "entry_comment":  entry_comment,
            "overheated":     overheated,
            "prebreakout_score": pb_score,        # 0~5 (분봉 돌파직전 시그널)
            "prebreakout_label": pb_label,        # "거래량가속 2.5x / 박스권돌파" 등
            "is_prebreakout":    momentum_stage == "prebreak",
            "already_surged":    surged,          # 오늘 +8%↑ 이미 급등
            "momentum_stage":    momentum_stage,  # prebreak | runner | exhausted | extended | ""
            "supply_signal":     supply_signal,   # 외국인·기관 순매수 상위 (객관 수급)
            "hot_sector":        hot_sector,      # 오늘 핫섹터 키워드 (객관 모멘텀)
            "hsh_label":         hsh.get("hsh_label", ""),     # 하승훈式 신호 요약 (돌파눌림목·볼린저·MACD)
            "hsh_score":         hsh_score,                    # 0~5
            "hsh_amount_ok":     bool(hsh.get("amount_ok", False)),  # 거래대금 게이트 통과
            "ml_win_proba_d7":   ml_p7,   # 자체 ML 7일 상승확률 % (모델 미학습 시 None)
            "ml_win_proba_d3":   ml_p3,   # 자체 ML 3일 상승확률 %
            "ml_win_proba_d20":  ml_p20,  # 자체 ML 20일 상승확률 % (사후검증 로깅용)
        })

    scored.sort(key=lambda x: x["match_score"], reverse=True)
    top = scored[:8]

    if not top:
        return {"error": "매칭 종목 없음"}

    # 자체 ML 학습 샘플로 기록 (추천 시점 — 피처·결과는 새벽 추적 job이 사후 보강)
    # 추천 시점 ML 예측확률도 함께 저장 → 결과가 채워지면 예측 vs 실제 사후검증(라이브 성적표)
    try:
        from db import log_ml_sample
        for p in top[:5]:
            _c = str(p.get("code", ""))
            log_ml_sample("pattern", _c, p.get("name", ""), "kr" if _c.isdigit() else "us", p.get("current_price"),
                          preds={"d3": p.get("ml_win_proba_d3"), "d7": p.get("ml_win_proba_d7"),
                                 "d20": p.get("ml_win_proba_d20")})
    except Exception:
        pass

    # 4. Gemini 최종 판단
    # 'win'(승리거래 백분위)이 None일 수 있다(승리표본 부족 등) → 빈 dict로 가드(크래시 방지).
    if dual_mode:
        pw = (personal_profile.get('win') or {}); lw = (leading_profile.get('win') or {})
        profile_summary = (
            f"[개인 패턴] 승률 {personal_profile.get('win_rate_pct')}% / 평균수익률 {personal_profile.get('avg_profit_pct')}% / "
            f"RSI {(pw.get('rsi') or {}).get('p25','?')}~{(pw.get('rsi') or {}).get('p75','?')}\n"
            f"[리딩방 패턴] 승률 {leading_profile.get('win_rate_pct')}% / 평균수익률 {leading_profile.get('avg_profit_pct')}% / "
            f"RSI {(lw.get('rsi') or {}).get('p25','?')}~{(lw.get('rsi') or {}).get('p75','?')}\n"
            f"[교집합 스코어] 개인×리딩방 기하평균으로 계산 — 양쪽 모두 높아야 높은 점수"
        )
    else:
        prw = (profile.get('win') or {})
        profile_summary = (
            f"승률 {profile.get('win_rate_pct')}% / "
            f"평균수익률 {profile.get('avg_profit_pct')}% / "
            f"성공 RSI 구간 {(prw.get('rsi') or {}).get('p25','?')}~{(prw.get('rsi') or {}).get('p75','?')} / "
            f"거래량비율 {(prw.get('volume_ratio') or {}).get('p25','?')}~{(prw.get('volume_ratio') or {}).get('p75','?')}배 / "
            f"MA정배열 비율 {prw.get('ma_aligned_rate_pct','?')}%"
        )
    def _stage_tag(s):
        st = s.get("momentum_stage")
        if st == "prebreak":
            return f" [돌파직전 시그널 {s.get('prebreakout_score')}/5: {s.get('prebreakout_label','')}]"
        if st == "runner":
            return " [강한 추세 지속 — 추가 상승 여력 있는 대시세 후보]"
        if st == "exhausted":
            return " [과열(파라볼릭/과매수) — 추격주의]"
        if st == "extended":
            return " [이미 상승 — 추세 애매, 중립]"
        return ""
    def _market_tag(s):
        parts = []
        if s.get("supply_signal"):
            parts.append(s["supply_signal"])
        if s.get("hot_sector"):
            parts.append(f"핫섹터:{s['hot_sector']}")
        return f" [객관신호: {', '.join(parts)}]" if parts else ""
    def _hsh_tag(s):
        lbl = s.get("hsh_label")
        return f" [하승훈式: {lbl}]" if lbl else ""
    candidates_text = "\n".join(
        f"- {s['name']}({s['code']}): 매칭점수={s['match_score']}, RSI={s['rsi']}, "
        f"거래량비율={s['vol_ratio']}배, 52주위치={s['pos_52w']}%, 당일등락={s.get('today_change_pct')}%, "
        f"MA정배열={'O' if s['ma_aligned'] else 'X'}, 갭={s['gap_pct']}%, 신호={s['signal']}"
        + (f", 자체ML 상승확률(우리 매매결과 학습)=7일 {s['ml_win_proba_d7']}%" +
           (f"·3일 {s['ml_win_proba_d3']}%" if s.get('ml_win_proba_d3') is not None else "")
           if s.get('ml_win_proba_d7') is not None else "")
        + f"{_stage_tag(s)}{_market_tag(s)}{_hsh_tag(s)}"
        for s in top
    )

    prompt = f"""당신은 퀀트 트레이딩 AI입니다.\n반드시 모든 출력을 한국어(한글)로 작성하세요. 영어 문장으로 답변하면 안 됩니다 — 영문은 종목 티커·기업 고유명사에만 허용합니다. 한자(漢字)는 절대 금지.
아래는 한 투자자의 과거 성공 매매 패턴 요약과 오늘 시장에서 그 패턴에 가장 근접한 후보 종목들입니다.

=== 나의 성공 패턴 프로파일 ===
{profile_summary}

=== 오늘 패턴 매칭 후보 종목 (매칭점수 높은 순) ===
{"※ 후보는 미국(S&P500) 종목입니다. 가격은 달러, 이 패턴은 주로 국내 매매에서 배운 것이라 미국에선 참고 수준임을 감안하세요." if market == "us" else ""}
{candidates_text}

위 데이터를 바탕으로:
1. TOP 3 종목을 선정하고, 각 종목마다 아래 3가지를 반드시 포함해 설명하세요:
   (a) 현재 모멘텀 단계 명시: 돌파직전 / 강한추세지속 / 과열 / 이미상승.
   (b) ★ 가장 중요 — '이미 오른 종목'(당일 급등·52주 고점권)이면 "왜 지금도 진입 가치가 있는가"를 반드시 구체 근거로 판단하세요:
       · 남은 상승 여력의 근거(목표가까지 거리, 외국인·기관 수급 지속, 재료/테마 유효성, 거래량 동반)가 있으면 그 근거를 제시.
       · 근거가 약하면 솔직하게 "이미 상승분 반영 — 추격 위험, 눌림목 대기/제외"라고 경고. '올랐으니 더 오른다'는 식의 근거 없는 추천은 절대 금지.
       · '돌파직전'이면 "아직 안 올랐고 어떤 시그널(거래량가속·박스권돌파 등)로 곧 갈 것인지" 근거.
   (c) 따라서 지금 진입이 타당한지 한 줄 결론.
   선정 우선순위: ① 돌파직전(선진입) 1순위, ② 강한추세지속은 '추가 여력 근거가 분명할 때만' 유효, ③ 과열은 신중/제외.
   ※ '자체ML 상승확률'은 이 투자자의 실제 매매결과로 학습된 통계 예측입니다. 7일 확률 40% 미만이면 다른 신호가 좋아도 감점 요인으로 명시하고, 55% 이상이면 통계적 뒷받침 근거로 언급하세요.
2. 각 종목의 예상 단기 진입 가격대와 손절 기준 (돌파직전은 돌파 확인 후/눌림목 분할, 추세지속은 눌림목 대기).
3. 주의 리스크 1가지씩.

단기 모멘텀 트레이딩 관점에서 구체적이고 실전적으로, 특히 '이미 오른 종목의 남은 여력 근거'를 분명히 답해주세요."""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.4, timeout_sec=60)
        narrative = _strip_hanja(response.text if hasattr(response, "text") else str(response))
    except Exception as e:
        narrative = f"AI 분석 오류: {str(e)}"

    return {
        "profile_summary": {
            "win_rate_pct":      profile.get("win_rate_pct"),
            "avg_profit_pct":    profile.get("avg_profit_pct"),
            "total_trades":      profile.get("total_trades"),
            "updated_time":      profile.get("_updated_time"),
            "reliability_warning": reliability_warning,
            "dual_mode":         dual_mode,
            "personal_trades":   personal_profile.get("total_trades") if dual_mode else None,
            "leading_trades":    leading_profile.get("total_trades") if dual_mode else None,
        },
        "top_picks":    top[:5],
        "market":       market,
        "hard_filtered": hard_filtered[:10],   # 실측 저승률 구간으로 제외된 후보 (급등추격 차단 내역)
        "ai_narrative": narrative,
    }


# ── 시간대별 진입 타이밍 분석 ────────────────────────────────────────────────

def analyze_entry_timing(source: str = "leading", market: str = "kr") -> dict:
    """거래의 매수 시간을 시간대별로 그룹화해 승률·평균 수익률 산출.
    market: 'kr'=국내장 시간대, 'us'=미국장 시간대(한국시간 기준)
    """
    from db import get_db_conn

    where_parts = []
    if source == "leading":
        where_parts.append("LOWER(COALESCE(trade_source,'')) LIKE '%리딩방%'")
    elif source == "personal":
        where_parts.append("LOWER(COALESCE(trade_source,'')) NOT LIKE '%리딩방%'")

    # 시장 필터 — KR은 숫자 티커, US는 알파벳 포함
    if market == "us":
        where_parts.append("ticker GLOB '*[A-Za-z]*'")
    elif market == "kr":
        where_parts.append("ticker NOT GLOB '*[A-Za-z]*'")

    where = ("WHERE " + " AND ".join(where_parts) + " AND ") if where_parts else "WHERE "

    conn = get_db_conn()
    cursor = conn.cursor()
    cursor.execute(
        f"""SELECT buy_date, profit_pct, result
            FROM trade_history
            {where} buy_date IS NOT NULL AND TRIM(buy_date) != ''"""
    )
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()

    if not rows:
        return {"error": "거래 데이터 없음", "buckets": [], "market": market}

    # 시간대 정의
    if market == "us":
        # 미국장 (한국시간 기준, 서머타임 평균)
        buckets = {
            "프리장 (22:00-23:30)":       {"start": 22, "end": 23.5, "trades": []},
            "정규장 초반 (23:30-01:00)":  {"start": 23.5, "end": 25, "trades": []},
            "정규장 중반 (01:00-04:00)":  {"start": 1, "end": 4, "trades": [], "is_us_mid": True},
            "정규장 후반 (04:00-05:30)":  {"start": 4, "end": 5.5, "trades": []},
            "장마감 (05:30-06:00)":       {"start": 5.5, "end": 6, "trades": []},
        }
    else:
        buckets = {
            "장초반 (09:00-10:00)":   {"start": 9,  "end": 10, "trades": []},
            "오전 (10:00-11:30)":     {"start": 10, "end": 11.5, "trades": []},
            "점심 (11:30-13:00)":     {"start": 11.5, "end": 13, "trades": []},
            "오후 (13:00-14:30)":     {"start": 13, "end": 14.5, "trades": []},
            "장마감 (14:30-15:30)":   {"start": 14.5, "end": 15.5, "trades": []},
        }

    for r in rows:
        try:
            bd_str = str(r["buy_date"])
            if "T" in bd_str:
                time_part = bd_str.split("T")[1]
            elif " " in bd_str:
                time_part = bd_str.split(" ")[1]
            else:
                continue
            hour, minute = int(time_part[:2]), int(time_part[3:5])
            hour_float = hour + minute / 60.0
            # 미국장 자정 넘어가는 정규장 초반(23:30-01:00) 매칭용: 0~1시는 24~25로 처리
            adj_hour = hour_float + 24 if (market == "us" and hour_float < 22) else hour_float

            for label, b in buckets.items():
                in_bucket = b["start"] <= adj_hour < b["end"] or b["start"] <= hour_float < b["end"]
                if in_bucket:
                    b["trades"].append({
                        "profit_pct": float(r.get("profit_pct", 0) or 0),
                        "result": r.get("result", "")
                    })
                    break
        except Exception:
            continue

    result_buckets = []
    best = {"label": None, "win_rate": -1, "avg_pct": 0}
    for label, b in buckets.items():
        trades = b["trades"]
        cnt = len(trades)
        if cnt == 0:
            result_buckets.append({"label": label, "count": 0, "win_rate": 0, "avg_pct": 0})
            continue
        wins = sum(1 for t in trades if t["profit_pct"] > 0)
        win_rate = round(wins / cnt * 100, 1)
        avg_pct = round(sum(t["profit_pct"] for t in trades) / cnt, 2)
        result_buckets.append({
            "label": label,
            "count": cnt,
            "win_rate": win_rate,
            "avg_pct": avg_pct,
        })
        # 거래 3건 이상인 시간대 중 승률 최고
        if cnt >= 3 and win_rate > best["win_rate"]:
            best = {"label": label, "win_rate": win_rate, "avg_pct": avg_pct, "count": cnt}

    return {
        "source": source,
        "market": market,
        "total_trades": len(rows),
        "buckets": result_buckets,
        "best_timing": best["label"] and best,
    }


# ── 에이전트 일일 이슈/심리 자동 분석 ────────────────────────────────────────

def analyze_agent_daily_issues() -> dict:
    """매일 아침 자동 실행 — 오늘의 시장 핫이슈/테마/투자심리를 분석해 DB 저장.
    에이전트 매매 판단 + 시나리오 탭 표시에 공용으로 사용.
    뉴스 검색 1회만 사용 (하루 1~2회 호출이라 비용 최소).
    """
    from db import save_agent_daily_issues

    news_text = ""
    try:
        news_text = get_market_news("general") or ""
    except Exception:
        pass

    prompt = f"""당신은 한국·미국 주식시장을 함께 보는 시장 분석가입니다. 절대로 한자를 사용하지 마세요.
아래 최신 뉴스를 바탕으로 '오늘 시장을 움직이는 핵심 이슈/테마'를 5~7개 추출하세요.
각 이슈마다 그 이슈에 대한 투자자들의 심리(sentiment)와 관련 종목을 함께 정리하세요.

=== 최신 뉴스 ===
{news_text[:3000]}

반드시 아래 JSON 형식으로만 응답하세요 (마크다운 없이):
{{
  "issues": [
    {{
      "title": "이슈 제목 (간결하게)",
      "theme": "관련 테마/섹터 (예: AI반도체, 2차전지, 방산 등)",
      "sentiment": "긍정 | 부정 | 혼조 중 하나 + 한줄 심리 설명 (예: '긍정 — 실적 기대감으로 매수세 유입')",
      "related_tickers": ["관련 종목 티커 배열 (국내는 6자리, 미국은 심볼)"],
      "summary": "이 이슈가 시장에 미치는 영향 1~2문장"
    }}
  ]
}}"""

    try:
        response = _call_llm(prompt, use_search=True, temperature=0.4, timeout_sec=90)
        result = _parse_json_response(response)
        issues = result.get("issues", []) if isinstance(result, dict) else []
        if issues:
            save_agent_daily_issues(issues)

        # ── 상위 이슈로 시나리오 자동 생성 (최대 3개) ──
        # 종목(related_tickers)이 매핑된 이슈를 우선 — 시나리오화 성공률이 높음
        from db import save_agent_scenario
        MAX_SCENARIOS = 3
        sorted_issues = sorted(
            issues,
            key=lambda x: 0 if (x.get("related_tickers") and len(x.get("related_tickers")) > 0) else 1
        )
        scenario_count = 0
        for iss in sorted_issues:
            if scenario_count >= MAX_SCENARIOS:
                break
            kw = (iss.get("title") or iss.get("theme") or "").strip()
            if not kw:
                continue
            try:
                sc = analyze_custom_issue(kw)
                if sc and "error" not in sc:
                    save_agent_scenario(kw, sc)
                    scenario_count += 1
                else:
                    print(f"[agent scenario] '{kw}' 빈 결과 또는 오류")
            except Exception as se:
                print(f"[agent scenario] '{kw}' 생성 실패: {se}")

        # ── 메인 매크로 시나리오도 미리 생성해 캐시에 저장 (탭 들어오면 바로 표시) ──
        main_scenario_ok = False
        try:
            from db import load_ai_cache, save_ai_cache
            # 오늘 캐시가 이미 있으면 스킵
            existing = load_ai_cache("market_scenarios_latest")
            if not (existing and "error" not in existing):
                main_res = generate_market_scenarios()
                if main_res and "error" not in main_res:
                    save_ai_cache("market_scenarios_latest", main_res, 12)
                    main_scenario_ok = True
                    # 날짜별 기록도 함께 — 06:10·15:40 슬롯이 만든 시나리오는 아침 보충 루프의
                    #   ensure_today_scenario_log(08~11시)에만 기대고 있어, 오후 생성분은 기록에서 빠졌다.
                    try:
                        from db import save_daily_market_log
                        save_daily_market_log("scenarios", main_res)
                    except Exception as le:
                        print(f"[agent main scenario] 날짜별 기록 실패: {le}")
            else:
                main_scenario_ok = True  # 이미 있음
        except Exception as me:
            print(f"[agent main scenario] 생성 실패: {me}")

        return {"count": len(issues), "issues": issues,
                "scenarios_generated": scenario_count,
                "main_scenario_ready": main_scenario_ok}
    except Exception as e:
        return {"error": str(e), "count": 0, "issues": []}


# ── 자금 회전(Capital Rotation) 어드바이저 ───────────────────────────────────

def scan_holdings_risk(owner: str = "USER") -> dict:
    """보유 종목 자동 위험 점검 — 손절 근접·추세 약화·과열을 결정론으로 감지(AI 호출 없음).
    매일/탭 진입 시 호출해 '점검 필요 보유종목'을 띄우는 용도. 테스트 종목 제외."""
    from db import load_portfolio_from_gsheet
    portfolio = [p for p in (load_portfolio_from_gsheet(owner) or [])
                 if str(p.get("trade_type", "실매매")) != "테스트"]

    # 객관적 수급 신호(외국인·기관) — 가격·지표 외에 '세력이 사고 있나/팔고 있나'를 함께 본다.
    buy_set, sell_set = set(), set()
    try:
        from data_kr import get_kr_frgn_inst_rank
        for mkt in ["J", "Q"]:
            for s in get_kr_frgn_inst_rank(mkt, top_n=30, sort="buy") or []:
                buy_set.add(str(s.get("종목코드", "")).zfill(6))
            for s in get_kr_frgn_inst_rank(mkt, top_n=30, sort="sell") or []:
                sell_set.add(str(s.get("종목코드", "")).zfill(6))
    except Exception:
        pass

    flagged = []
    for p in portfolio:
        ticker = str(p.get("ticker", "")).strip()
        avg = float(p.get("buy_price") or 0)
        if not ticker or avg <= 0:
            continue
        try:
            d = _get_trade_indicators(ticker, "").get("daily", {})
        except Exception:
            continue
        cur = d.get("current_price")
        if not cur:
            continue
        loss = (cur - avg) / avg * 100
        rsi = d.get("rsi"); ma20 = d.get("ma20"); ma60 = d.get("ma60"); p52 = d.get("pos_52w_pct")
        tk6 = ticker.zfill(6) if ticker.isdigit() else ticker

        # ── 객관 신호들 ──
        # 추세 붕괴: 코스닥 등 변동성 큰 종목은 20일선을 자주 들락거리므로, '20일선 + 60일선 동시 이탈'을
        #           구조적 하락으로 본다(단순 20일선 터치로 과민 반응 방지) + RSI 약세.
        trend_break = bool(cur and ma20 and ma60 and cur < ma20 and cur < ma60 and (rsi is not None and rsi < 45))
        overheated  = bool((p52 is not None and p52 >= 90) and (rsi is not None and rsi >= 75))
        supply_buy  = tk6 in buy_set      # 세력 매집(객관적 긍정)
        supply_sell = tk6 in sell_set     # 세력 이탈(객관적 부정)

        # 신호 수집 (요즘 -15~-25%가 흔한 장 → 하락폭 임계는 보수적으로)
        flags = []
        if loss <= -20:   flags.append(f"큰 손실 {loss:.1f}%")
        elif loss <= -10: flags.append(f"손실 {loss:.1f}%")
        if trend_break:  flags.append("추세 붕괴(20일선 이탈+RSI 약세)")
        if overheated:   flags.append("과열(고점권+과매수)")
        if supply_sell:  flags.append("외국인·기관 순매도(세력 이탈)")

        # ── 손절 / 점검 / 관찰 판정 (하락폭이 아니라 '객관적 악재 결합'으로) ──
        # 진짜 손절감 = 추세 붕괴 + (세력 이탈 또는 큰 손실). 단 세력 매집 중이면 손절 아님.
        cut    = (not supply_buy) and trend_break and (supply_sell or loss <= -20)
        review = (not cut) and (not supply_buy) and (trend_break or supply_sell or loss <= -15)

        if supply_buy and (loss <= -10 or trend_break):
            # 급락·추세 흔들려도 세력이 사고 있으면 = 시장 하락일 가능성, 손절 아닌 관찰
            objective = "🏦 외국인·기관 순매수 중 (세력 매집 — 시장 하락일 수 있음, 단순 손절 주의)"
            action, urgent, sev = "👀 관찰 (보유 무방)", False, 1
        elif cut:
            objective = "🏦 외국인·기관 순매도(세력 이탈)" if supply_sell else "추세 붕괴 + 손실 확대"
            action, urgent, sev = "🛑 손절 검토", True, 3
        elif review:
            objective = "🏦 외국인·기관 순매도(세력 이탈)" if supply_sell else ""
            action, urgent, sev = "⚠️ 점검 필요", False, 2
        elif overheated or loss <= -10:
            objective = ""
            action, urgent, sev = "👀 관찰", False, 1
        else:
            continue   # 신호 약하면 배너에서 제외 (노이즈 감소)

        flagged.append({
            "ticker": ticker, "name": p.get("name", ticker),
            "buy_price": avg, "current_price": round(cur, 2),
            "loss_pct": round(loss, 2), "rsi": rsi, "pos_52w": p52,
            "flags": flags, "severity": sev,
            "urgent": urgent, "action": action, "objective": objective,
            "has_reason": bool(str(p.get("buy_reason", "")).strip()),
        })
    flagged.sort(key=lambda x: (x.get("urgent", False) is False, -x["severity"], x["loss_pct"]))
    return {"checked": len(portfolio), "flagged": flagged}


def analyze_capital_rotation(owner: str = "USER", target_ticker: str = "") -> dict:
    """보유 종목별로 '홀딩 / 차익실현+재진입 / 다른 섹터 로테이션' 판단.
    보유 종목 지표 + 패턴 프로파일(성공 RSI 구간) + 수급 유입 후보를 종합해 Gemini가 판단.
    target_ticker 지정 시 해당 종목만 분석.
    """
    import requests as req_lib
    from db import load_portfolio_from_gsheet, load_pattern_profile

    # 1. 보유 종목 로드 — 실거래만 (테스트 종목 제외, 돈이 걸린 실제 자금만 회전 판단)
    portfolio = load_portfolio_from_gsheet(owner)
    portfolio = [p for p in portfolio if str(p.get("trade_type", "실매매")) != "테스트"]
    if not portfolio:
        return {"error": "분석할 실거래 보유 종목이 없습니다. (테스트 종목은 자금 회전 분석에서 제외됩니다)"}

    # 단일 종목 모드 — 해당 종목만 필터
    if target_ticker:
        tt = str(target_ticker).strip()
        tt_norm = tt.zfill(6) if tt.isdigit() else tt.upper()
        portfolio = [
            p for p in portfolio
            if str(p.get("ticker", "")).strip().zfill(6) == tt_norm
            or str(p.get("ticker", "")).strip().upper() == tt_norm
        ]
        if not portfolio:
            return {"error": f"보유 종목 중 {target_ticker}을(를) 찾을 수 없습니다."}

    # 2. 각 보유 종목 현재 지표 수집
    holdings = []
    for p in portfolio:
        ticker = str(p.get("ticker", "")).strip()
        if not ticker:
            continue
        ind = _get_trade_indicators(ticker, "")
        daily = ind.get("daily", {})
        holdings.append({
            "ticker":     ticker,
            "name":       p.get("name", ticker),
            "buy_price":  p.get("buy_price", 0),
            "rsi":        daily.get("rsi"),
            "pos_52w":    daily.get("pos_52w_pct"),
            "ma_aligned": daily.get("ma_aligned"),
            "volume_ratio": daily.get("volume_ratio"),
            "gap_pct":    daily.get("gap_pct"),
        })

    # 3. 패턴 프로파일에서 성공 매수 RSI 구간 (재진입 기준)
    profile = load_pattern_profile() or {}
    win_rsi = (profile.get("win", {}) or {}).get("rsi", {}) or {}
    reentry_rsi_low  = win_rsi.get("p25", 40)
    reentry_rsi_high = win_rsi.get("p75", 55)

    # 4. 수급 유입 후보 (외국인·기관 순매수 TOP) — 로테이션 대안
    inflow_candidates = []
    try:
        from data_kr import get_kr_frgn_inst_rank
        for mkt in ["J", "Q"]:
            for s in get_kr_frgn_inst_rank(mkt, top_n=8, sort="buy") or []:
                inflow_candidates.append({
                    "ticker": s.get("종목코드"),
                    "name":   s.get("종목명"),
                    "frgn":   s.get("외국인순매수", 0),
                    "orgn":   s.get("기관순매수", 0),
                })
    except Exception as e:
        print(f"[capital rotation] 수급 후보 로드 실패: {e}")

    # 5. 핫섹터 (대안 섹터 컨텍스트)
    hot_sectors = []
    try:
        BASE = "http://127.0.0.1:8000"
        r = req_lib.get(f"{BASE}/api/kr/hot-sectors", timeout=10,
                        headers={"ngrok-skip-browser-warning": "69420"})
        if r.ok:
            data = r.json()
            sector_list = data.get("sectors", []) if isinstance(data, dict) else []
            hot_sectors = sorted(sector_list, key=lambda x: x.get("hot_score", 0), reverse=True)[:6]
    except Exception:
        pass

    # 6. 프롬프트 작성
    holdings_text = "\n".join(
        f"- {h['name']}({h['ticker']}): RSI={h['rsi']}, 52주위치={h['pos_52w']}%, "
        f"MA정배열={'O' if h['ma_aligned'] else 'X'}, 거래량비율={h['volume_ratio']}배, 갭={h['gap_pct']}%"
        for h in holdings
    ) or "(보유 종목 없음)"

    inflow_text = "\n".join(
        f"- {c['name']}({c['ticker']}): 외인 {c['frgn']:,}주 / 기관 {c['orgn']:,}주"
        for c in inflow_candidates[:10]
    ) or "(수급 데이터 없음)"

    hot_text = "\n".join(
        f"- {s.get('sector','?')}: 핫스코어 {s.get('hot_score','?')}"
        for s in hot_sectors
    ) or "(데이터 없음)"

    prompt = f"""당신은 자금 회전(capital rotation) 전략 전문가입니다. 절대로 한자를 사용하지 마세요.
투자자의 보유 종목을 분석해, 각 종목을 계속 들고 갈지 / 차익 실현 후 다른 곳으로 자금을 돌릴지 판단해주세요.

=== 투자자 보유 종목 (현재 지표) ===
{holdings_text}

=== 투자자의 성공 매수 RSI 구간 (과거 패턴 기반 재진입 기준) ===
RSI {reentry_rsi_low} ~ {reentry_rsi_high} 구간에서 매수했을 때 승률이 높았음

=== 지금 외국인·기관 자금이 유입 중인 종목 (로테이션 대안 후보) ===
{inflow_text}

=== 현재 핫 섹터 ===
{hot_text}

각 보유 종목에 대해 아래 형식의 JSON 배열로만 응답하세요 (설명 없이):
{{
  "holdings": [
    {{
      "ticker": "종목코드",
      "name": "종목명",
      "decision": "HOLD | TAKE_PROFIT | ROTATE | CUT_LOSS",
      "decision_label": "🟢 홀딩 | 🔴 차익실현 | 🔄 로테이션 | 🛑 손절 중 하나",
      "reason": "판단 근거 1~2문장 (RSI·52주위치·수급 종합)",
      "stop_loss": "CUT_LOSS인 경우 손절 기준가(직전 지지선/이탈선)와 이유. 그 외엔 빈 문자열",
      "reentry_hint": "차익실현/로테이션인 경우 재진입 타이밍 힌트 (예: RSI 45 부근, N일 후 등). 홀딩이면 빈 문자열",
      "rotation_target": "로테이션 추천 시 대안 종목명+코드 (수급 유입 후보 중에서). 없으면 빈 문자열"
    }}
  ],
  "summary": "전체 포트폴리오 자금 회전 전략 요약 2~3문장"
}}

판단 기준:
- RSI 70+ 이고 52주 고점 근처(80%+)면 과열 → TAKE_PROFIT 또는 ROTATE 고려
- RSI 40~60 이고 MA 정배열이면 → HOLD
- 과열인데 마침 수급 유입 중인 대안 종목이 있으면 → ROTATE (구체적 대안 제시)
- ★ 추세 붕괴(MA 정배열 깨짐·하락 지속)나 손실 확대로 상승 논리가 훼손됐으면 → CUT_LOSS(손절). stop_loss에 손절 기준가 제시. '버티면 오르겠지'식 방치 금지.
- 재진입 힌트는 반드시 투자자의 성공 RSI 구간을 참고
- 이것은 참고용 분석이며 투자 권유가 아님을 인지하고 신중하게 판단"""

    try:
        response = _call_llm(prompt, use_search=False, temperature=0.4, timeout_sec=90, max_output_tokens=8000, thinking=True)
        result = _parse_json_response(response)
    except Exception as e:
        return {"error": f"AI 분석 오류: {str(e)}"}

    # 지표 데이터를 결과에 병합 (UI 표시용)
    holdings_map = {h["ticker"]: h for h in holdings}
    for item in result.get("holdings", []):
        h = holdings_map.get(str(item.get("ticker", "")).strip())
        if h:
            item["rsi"] = h["rsi"]
            item["pos_52w"] = h["pos_52w"]
            item["ma_aligned"] = h["ma_aligned"]

    result["reentry_rsi_range"] = f"{reentry_rsi_low}~{reentry_rsi_high}"
    return result


# ── 자동 알림 — 패턴 스크리너 + 시나리오 적중률 일일 요약 ──────────────────

def compose_daily_alert_message() -> tuple[str, dict]:
    """매일 장 시작 전 알림용 메시지 작성. 반환: (telegram 텍스트, 메타데이터)"""
    from db import load_pattern_profile, load_pattern_profile_v2

    msg_parts = ["📊 *Stockcy 일일 알림*\n"]
    meta = {"sent": False, "scenario_count": 0, "screener_picks_count": 0}

    # 1. 패턴 스크리너 추천 — 캐시된 최근 결과만 사용 (Gemini 호출 안 함)
    try:
        from db import get_db_conn
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT picked_date, ticker, name, match_score, signal
               FROM screener_picks
               ORDER BY picked_date DESC LIMIT 10"""
        )
        latest = [dict(r) for r in cursor.fetchall()]
        conn.close()
        if latest:
            latest_date = latest[0].get("picked_date")
            same_day = [p for p in latest if p.get("picked_date") == latest_date]
            meta["screener_picks_count"] = len(same_day)
            msg_parts.append(f"\n🎯 *패턴 스크리너 추천* ({latest_date})")
            for p in same_day[:5]:
                msg_parts.append(f"  • {p['name']} ({p['ticker']}) — {p.get('match_score',0)}점")
    except Exception:
        pass

    # 2. 시나리오 적중률 요약
    try:
        stats = track_scenario_stocks_performance()
        by_sc = stats.get("by_scenario", [])
        if by_sc:
            meta["scenario_count"] = len(by_sc)
            msg_parts.append(f"\n📋 *시나리오 적중률 TOP*")
            for s in by_sc[:3]:
                ret = s.get("avg_d3_return", 0)
                sign = "+" if ret >= 0 else ""
                msg_parts.append(f"  • {s['keyword']}: 3일 평균 {sign}{ret}% (승률 {s.get('win_rate_d3',0)}%)")
    except Exception:
        pass

    # 2-b. 오늘의 시나리오 핵심 종목 (적중률이 아직 안 쌓였을 때도 종목은 보이게)
    try:
        from db import load_agent_scenarios
        scs = load_agent_scenarios(days=1) or []
        if scs:
            msg_parts.append(f"\n🧭 오늘의 시나리오 종목")
            for sc in scs[:3]:
                kw = _tg_escape(sc.get("_keyword") or sc.get("title") or "")
                picks = []
                for br in (sc.get("scenarios") or [])[:1]:
                    for fld in ("rising_stocks", "theme_stocks"):
                        for st in (br.get(fld) or [])[:2]:
                            nm = _tg_escape(st.get("name", ""))
                            if nm:
                                picks.append(nm)
                line = f"  • {kw}"
                if picks:
                    line += f" — {', '.join(picks[:4])}"
                msg_parts.append(line)
    except Exception:
        pass

    # 3. 패턴 프로파일 신뢰도
    try:
        profile = load_pattern_profile() or {}
        wr = profile.get("win_rate_pct")
        if wr is not None:
            msg_parts.append(f"\n📈 *현재 프로파일* 승률 {wr}% / 거래 {profile.get('total_trades',0)}건")
    except Exception:
        pass

    text = "\n".join(msg_parts)
    return text, meta


def send_daily_alert() -> dict:
    """텔레그램 일일 알림 발송 (텔레그램 설정 필요)."""
    try:
        import telegram_bot as tg
        if not tg.is_configured():
            return {"sent": False, "reason": "텔레그램 미설정"}
        text, meta = compose_daily_alert_message()
        ok = tg.send_message(text)
        meta["sent"] = bool(ok)
        meta["preview"] = text[:200]
        return meta
    except Exception as e:
        return {"sent": False, "error": str(e)}


def _tg_escape(s) -> str:
    """텔레그램 parse_mode=HTML 안전 이스케이프 (&, <, > 만 처리)."""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def compose_scenario_alert_message() -> tuple:
    """오늘 생성된 에이전트 시나리오를 텔레그램용 메시지로 작성. 반환 (text, meta).
    시나리오가 없으면 ("", meta)를 반환한다."""
    from db import load_agent_scenarios
    from datetime import datetime

    scenarios = load_agent_scenarios(days=1) or []
    today = datetime.now().strftime("%Y-%m-%d")
    todays = [s for s in scenarios if str(s.get("_scenario_date", "")) == today]
    scenarios = todays or scenarios
    meta = {"sent": False, "scenario_count": len(scenarios)}
    if not scenarios:
        return "", meta

    lines = [f"🧭 <b>Stockcy 새 시나리오</b> ({today})"]
    for sc in scenarios[:3]:
        kw = _tg_escape(sc.get("_keyword") or sc.get("title") or "")
        lines.append(f"\n📌 <b>{kw}</b>")
        summary = sc.get("summary")
        if summary:
            lines.append(f"  {_tg_escape(str(summary)[:90])}")
        branches = sc.get("scenarios") or []
        if branches:
            br = max(branches, key=lambda b: b.get("probability_pct", 0) or 0)
            label = _tg_escape(br.get("label", ""))
            prob = br.get("probability_pct", 0)
            direction = _tg_escape(br.get("market_direction", ""))
            br_title = _tg_escape(str(br.get("title", ""))[:40])
            lines.append(f"  ▶ {label} {prob}% {direction} — {br_title}")
            picks = []
            for fld in ("rising_stocks", "theme_stocks"):
                for st in (br.get(fld) or [])[:3]:
                    nm = _tg_escape(st.get("name", ""))
                    tk = _tg_escape(st.get("ticker", ""))
                    if nm:
                        picks.append(f"{nm}({tk})")
            if picks:
                lines.append("  ▲ " + ", ".join(picks[:5]))
    return "\n".join(lines), meta


def send_scenario_alert() -> dict:
    """오늘의 에이전트 시나리오를 텔레그램으로 발송 (새 시나리오 생성 직후 호출)."""
    try:
        import telegram_bot as tg
        if not tg.is_configured():
            return {"sent": False, "reason": "텔레그램 미설정"}
        text, meta = compose_scenario_alert_message()
        if not text:
            return {"sent": False, "reason": "발송할 시나리오 없음"}
        ok = tg.send_message(text)
        meta["sent"] = bool(ok)
        return meta
    except Exception as e:
        return {"sent": False, "error": str(e)}


def compose_main_scenario_alert(data: dict) -> str:
    """[v3.227.0] 오늘의 메인 시나리오를 텔레그램 1통으로 — 이슈마다 3줄(제목·우세 시나리오·종목).
    상세(배경·체크포인트·타점)는 앱 시나리오 화면 몫. 빈 데이터면 ""."""
    from datetime import datetime
    issues = (data or {}).get("issues") or []
    if not issues:
        return ""
    now = datetime.now()
    wd = "월화수목금토일"[now.weekday()]
    U = {"긴급": "🔴", "주의": "🟠", "관찰": "🟢"}
    D = {"강세": "📈", "약세": "📉", "혼조": "↔️"}
    L = [f"🧭 <b>오늘의 시나리오</b> · {now:%m/%d}({wd}) · 이슈 {len(issues)}개"]

    def _names(br, fld, n=3):
        out = []
        for s in (br.get(fld) or [])[:n]:
            nm = s.get("name") or s.get("ticker")
            if nm:
                out.append(_tg_escape(nm))
        return out

    for it in issues[:8]:
        title = _tg_escape(str(it.get("title") or "")[:60])
        tag = {"신규": " 🆕", "새국면": " 🔄"}.get(str(it.get("scout_status") or ""), "")
        L.append(f"\n{U.get(it.get('urgency'), '▪️')} <b>{title}</b>{tag}")
        brs = it.get("scenarios") or []
        if not brs:
            continue
        br = max(brs, key=lambda b: b.get("probability_pct") or 0)
        d = str(br.get("market_direction") or "")
        L.append(f"   {D.get(d, '▶')} {_tg_escape(br.get('label', ''))} {br.get('probability_pct', '?')}% {_tg_escape(d)}"
                 f" — {_tg_escape(str(br.get('title') or '')[:38])}")
        up = _names(br, "rising_stocks") or _names(br, "theme_stocks")
        dn = _names(br, "falling_stocks", 2)
        parts = ([f"▲ {', '.join(up)}"] if up else []) + ([f"▼ {', '.join(dn)}"] if dn else [])
        if parts:
            L.append("   " + "   ".join(parts))
    L.append("\n<i>배경·체크포인트·타점 → 시나리오 화면</i>")
    return "\n".join(L)


def compose_scenario_tracking_alert_message() -> tuple:
    """추적 완료된 시나리오 종목의 '등장가 대비 수익률'을 요약한 텔레그램 메시지.
    DB의 d1/d3/d7 수익률 중 가장 성숙한 값을 사용(네트워크/순환참조 없음). 반환 (text, meta)."""
    from db import get_db_conn
    from datetime import datetime

    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT ticker, name, market, scenario_keyword,
                      d1_return, d3_return, d7_return
               FROM scenario_stocks
               WHERE captured_price IS NOT NULL
                 AND (d1_return IS NOT NULL OR d3_return IS NOT NULL OR d7_return IS NOT NULL)"""
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    _HZ = {"d7_return": "7일", "d3_return": "3일", "d1_return": "1일"}
    items = []
    for r in rows:
        ret, hz = None, ""
        for k in ("d7_return", "d3_return", "d1_return"):
            if r.get(k) is not None:
                ret, hz = r[k], _HZ[k]
                break
        if ret is None:
            continue
        is_us = any(c.isalpha() for c in str(r.get("ticker", "")))
        items.append({**r, "ret": ret, "hz": hz, "is_us": is_us})

    meta = {"sent": False, "count": len(items)}
    if not items:
        return "", meta

    today = datetime.now().strftime("%Y-%m-%d")

    def _line(x):
        nm = _tg_escape(x.get("name") or x.get("ticker"))
        tk = _tg_escape(x.get("ticker"))
        sign = "+" if x["ret"] >= 0 else ""
        return f"  • {nm}({tk}) {sign}{x['ret']}% ({x['hz']})"

    us_items = sorted([x for x in items if x["is_us"]], key=lambda x: x["ret"], reverse=True)
    kr_items = sorted([x for x in items if not x["is_us"]], key=lambda x: x["ret"], reverse=True)

    lines = [f"📈 <b>Stockcy 시나리오 추적 결과</b> ({today}) · {len(items)}종목"]
    if us_items:
        lines.append("\n🇺🇸 <b>미국 종목</b> (등장가 대비)")
        for x in us_items[:8]:
            lines.append(_line(x))
    if kr_items:
        lines.append("\n🇰🇷 <b>국내 상위</b>")
        for x in kr_items[:4]:
            lines.append(_line(x))
        if len(kr_items) > 6:
            lines.append("  …")
            for x in kr_items[-2:]:
                lines.append(_line(x))
    return "\n".join(lines), meta


def send_scenario_tracking_alert() -> dict:
    """시나리오 추적 결과(등장가 대비 수익률)를 텔레그램으로 발송 (매일 추적 직후 호출)."""
    try:
        import telegram_bot as tg
        if not tg.is_configured():
            return {"sent": False, "reason": "텔레그램 미설정"}
        text, meta = compose_scenario_tracking_alert_message()
        if not text:
            return {"sent": False, "reason": "발송할 추적 결과 없음"}
        ok = tg.send_message(text)
        meta["sent"] = bool(ok)
        return meta
    except Exception as e:
        return {"sent": False, "error": str(e)}


# ── 시나리오 적중률 추적 ──────────────────────────────────────────────────────

def _rescore_scenarios(cursor) -> dict:
    """[v3.208.0] 시나리오 다시 채점 — '예측력 0' 결론이 채점 방식 탓이었는지 가른다.
    종전 채점과 다른 점:
      1) 중복 제거: 같은 날 같은 종목·같은 역할이 여러 시나리오에 반복되면 한 번만 센다
         (12,176행 중 서로 다른 건 6,264건 — 반복 편입된 종목이 표본을 지배했다).
      2) 보유 기간: 7일만이 아니라 20·60일까지. 시나리오는 몇 주~몇 달짜리 테마인데
         ML은 3·7일로 채점했다 — '예측력 0'은 거기서 나왔다.
      3) 승률과 평균을 같이: 이긴 비율은 42%인데 평균 초과는 플러스일 수 있다
         (소수의 큰 승자가 수익을 만드는 구조). 중앙값도 낸다.
      4) 방향 반영 초과수익: 피해 종목은 시장보다 덜 오르면(더 빠지면) 플러스로 센다.
    종목코드 오류는 저장·소급 교정(v3.196.0)으로 이미 0행이라 따로 거르지 않는다."""
    cursor.execute(
        """SELECT id, ticker, role, market, captured_at, mom5_at_capture AS m5,
                  d7_return, bench_d7_return, d20_return, bench_d20_return,
                  d60_return, bench_d60_return
           FROM scenario_stocks WHERE d7_return IS NOT NULL ORDER BY id""")
    rows = [dict(r) for r in cursor.fetchall()]
    total = len(rows)
    seen, uniq = set(), []
    for r in rows:
        k = (r["ticker"], str(r["captured_at"] or "")[:10], r["role"] or "")
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)

    def _stats(rs, h):
        xs = []
        for r in rs:
            ret = r.get(f"d{h}_return")
            if ret is None:
                continue
            fee = 0.21 if (r.get("market") or ("kr" if str(r["ticker"]).isdigit() else "")) == "kr" else 0.15
            ex = ret - (r.get(f"bench_d{h}_return") or 0)
            if r.get("role") == "피해":
                ex = -ex
            xs.append((ex, ex > fee))
        if not xs:
            return None
        exs = sorted(e for e, _ in xs)
        mid = len(exs) // 2
        med = exs[mid] if len(exs) % 2 else (exs[mid - 1] + exs[mid]) / 2
        return {"n": len(xs), "win_rate": round(sum(w for _, w in xs) / len(xs) * 100, 1),
                "avg_excess": round(sum(exs) / len(exs), 2), "median_excess": round(med, 2)}

    def _row(label, rs):
        return {"label": label, "count": len(rs),
                **{f"d{h}": _stats(rs, h) for h in (7, 20, 60)}}

    calm = [r for r in uniq if r["m5"] is not None and r["m5"] < 10]
    groups = [_row("전체", uniq), _row("비급등", calm),
              _row("급등 후 편입", [r for r in uniq if r["m5"] is not None and r["m5"] >= 10])]
    by_role = [_row(role, [r for r in calm if (r["role"] or "수혜") == role])
               for role in ("수혜", "테마", "피해")]
    d60_dates = sorted(str(r["captured_at"])[:10] for r in uniq if r.get("d60_return") is not None)
    return {
        "rows_total": total, "rows_unique": len(uniq),
        "groups": groups, "by_role_calm": [g for g in by_role if g["count"]],
        "d60_period": [d60_dates[0], d60_dates[-1]] if d60_dates else None,
        "basis": "시장 대비 초과수익(피해는 방향 반대) · 같은 날 같은 종목 1회 · 승리 = 비용 초과",
    }


_SCENARIO_FEE_SQL = ("(CASE WHEN COALESCE(market, '') = 'kr' "
                     "        OR (COALESCE(market, '') = '' AND ticker NOT GLOB '*[^0-9]*') "
                     "      THEN 0.21 ELSE 0.15 END)")


def _scenario_win_sql(col, bench):
    # 피해(하락 예상)는 시장보다 비용 이상 더 빠져야 적중.
    # [v3.208.0] 종전 식 `col < -(bench + fee)`는 시장 수익률의 부호까지 뒤집었다 —
    # 시장 -5%인 날엔 +4.79% 아래면 적중, 시장 +3%인 날엔 -3.21% 아래여야 적중이었다.
    return (f"((COALESCE(role,'') != '피해' AND {col} > COALESCE({bench}, 0) + {_SCENARIO_FEE_SQL}) OR "
            f"(role = '피해' AND {col} < COALESCE({bench}, 0) - {_SCENARIO_FEE_SQL}))")


def _aggregate_scenario_stats(cursor) -> dict:
    """scenario_stocks 테이블에서 시나리오/horizon별 적중률·수익률을 집계한다.
    DB만 사용하고 네트워크 호출이 전혀 없어 즉시 반환된다 (가격 재추적과 분리)."""
    # 방향성 반영 적중 판정: 피해(하락 예상)는 하락해야 적중, 그 외(수혜/테마)는 상승해야 적중
    #
    # [v3.192.0] 기준선을 0%에서 **시장 수익률 + 왕복 비용**으로 바꿨다.
    # [왜] 0% 기준은 "시장이 빠져서 진 것"과 "종목을 잘못 골라서 진 것"을 섞는다.
    # 실측(2026-09-23, 표본 9,033): 0% 기준 37.2% vs 시장 대비 46.8% — 9.6%p가 시장 탓이었다.
    # 비용도 뺀다. 0%만 넘으면 이겼다고 세면 +0.1%짜리도 승리가 되는데, 왕복 수수료·세가
    # 국내 0.21%·미국 0.15%라 실제로는 손실이다.
    # 벤치마크가 없는 과거 행은 COALESCE로 0을 써서 종전과 같게 집계된다(표본 유실 없음).
    # [v3.199.0] 왕복 비용을 **시장 컬럼**으로 가른다. 종전은 `ticker GLOB '[0-9]*'`였는데
    # `8035.T`(도쿄일렉트론)처럼 숫자로 시작하는 해외 심볼이 국내 수수료 0.21%로 잡혔다.
    # market이 비어 있는 과거 행은 '전부 숫자면 국내'로 되짚는다(종전과 같은 결과).
    _win = _scenario_win_sql

    _WIN_D3 = _win("d3_return", "bench_d3_return")
    _WIN_D7 = _win("d7_return", "bench_d7_return")
    # 종전 기준(0%)도 함께 낸다 — 화면 숫자가 갑자기 바뀌는 이유를 보여주기 위함이다.
    _RAW_D3 = "((COALESCE(role,'') != '피해' AND d3_return > 0) OR (role = '피해' AND d3_return < 0))"
    _RAW_D7 = "((COALESCE(role,'') != '피해' AND d7_return > 0) OR (role = '피해' AND d7_return < 0))"

    # 시나리오별 집계 통계
    cursor.execute(
        f"""SELECT scenario_keyword, scenario_title,
                  COUNT(*) AS n,
                  COUNT(d7_return) AS n7,
                  AVG(d3_return) AS avg_d3,
                  AVG(d7_return) AS avg_d7,
                  SUM(CASE WHEN {_WIN_D3} THEN 1 ELSE 0 END) AS wins_d3,
                  SUM(CASE WHEN {_WIN_D7} THEN 1 ELSE 0 END) AS wins_d7,
                  SUM(CASE WHEN {_RAW_D7} THEN 1 ELSE 0 END) AS raw_wins_d7,
                  AVG(d7_return - COALESCE(bench_d7_return, 0)) AS excess_d7
           FROM scenario_stocks
           WHERE d3_return IS NOT NULL
           GROUP BY scenario_keyword
           ORDER BY n DESC"""
    )
    by_scenario = []
    for r in cursor.fetchall():
        d = dict(r)
        n = d.get("n", 0) or 0
        # d7 승률 분모는 d7이 찬 행만 [v3.201.1] — d3만 찬 행을 '패배'로 세면 승률이 깎인다
        # (성과 페이지가 이 값을 가중평균해 39.5%로 보이던 원인. 실제 전체는 42.6%).
        n7 = d.get("n7", 0) or 0
        by_scenario.append({
            "keyword": d.get("scenario_keyword"),
            "title":   d.get("scenario_title"),
            "count":   n,
            "avg_d3_return": round(d.get("avg_d3") or 0, 2),
            "avg_d7_return": round(d.get("avg_d7") or 0, 2),
            "win_rate_d3":  round((d.get("wins_d3") or 0) / n * 100, 1) if n else 0,
            "win_rate_d7":  round((d.get("wins_d7") or 0) / n7 * 100, 1) if n7 else 0,
            # 종전 기준(0%) — 숫자가 왜 달라졌는지 비교용
            "win_rate_d7_raw": round((d.get("raw_wins_d7") or 0) / n7 * 100, 1) if n7 else 0,
            "excess_d7_return": round(d.get("excess_d7") or 0, 2),
        })

    # 종목 단위 최고/최저 결과
    cursor.execute(
        """SELECT ticker, name, scenario_keyword, d7_return
           FROM scenario_stocks WHERE d7_return IS NOT NULL
           ORDER BY d7_return DESC LIMIT 5"""
    )
    top_winners = [dict(r) for r in cursor.fetchall()]
    cursor.execute(
        """SELECT ticker, name, scenario_keyword, d7_return
           FROM scenario_stocks WHERE d7_return IS NOT NULL
           ORDER BY d7_return ASC LIMIT 5"""
    )
    top_losers = [dict(r) for r in cursor.fetchall()]

    # horizon별 집계 (단타 vs 중장기) — 방향성 반영 승률
    cursor.execute(
        f"""SELECT horizon,
                  COUNT(*) AS n,
                  COUNT(d7_return) AS n7,
                  AVG(d3_return) AS avg_d3,
                  AVG(d7_return) AS avg_d7,
                  SUM(CASE WHEN {_WIN_D3} THEN 1 ELSE 0 END) AS wins_d3,
                  SUM(CASE WHEN {_WIN_D7} THEN 1 ELSE 0 END) AS wins_d7,
                  SUM(CASE WHEN {_RAW_D7} THEN 1 ELSE 0 END) AS raw_wins_d7,
                  AVG(d7_return - COALESCE(bench_d7_return, 0)) AS excess_d7
           FROM scenario_stocks
           WHERE d3_return IS NOT NULL AND horizon IN ('단타', '중장기')
           GROUP BY horizon"""
    )
    by_horizon = []
    for r in cursor.fetchall():
        d = dict(r)
        n = d.get("n", 0) or 0
        # d7 승률 분모는 d7이 찬 행만 [v3.201.1] — d3만 찬 행을 '패배'로 세면 승률이 깎인다
        # (성과 페이지가 이 값을 가중평균해 39.5%로 보이던 원인. 실제 전체는 42.6%).
        n7 = d.get("n7", 0) or 0
        by_horizon.append({
            "horizon": d.get("horizon"),
            "count":   n,
            "avg_d3_return": round(d.get("avg_d3") or 0, 2),
            "avg_d7_return": round(d.get("avg_d7") or 0, 2),
            "win_rate_d3":  round((d.get("wins_d3") or 0) / n * 100, 1) if n else 0,
            "win_rate_d7":  round((d.get("wins_d7") or 0) / n7 * 100, 1) if n7 else 0,
            "win_rate_d7_raw": round((d.get("raw_wins_d7") or 0) / n7 * 100, 1) if n7 else 0,
            "excess_d7_return": round(d.get("excess_d7") or 0, 2),
        })

    # 전체 요약 — 화면이 "무엇을 기준으로 잰 승률인가"를 알 수 있게 함께 낸다.
    cursor.execute(
        f"""SELECT COUNT(*) n,
                   SUM(CASE WHEN {_WIN_D7} THEN 1 ELSE 0 END) w,
                   SUM(CASE WHEN {_RAW_D7} THEN 1 ELSE 0 END) rw,
                   SUM(CASE WHEN bench_d7_return IS NOT NULL THEN 1 ELSE 0 END) benched,
                   AVG(d7_return) avg_d7,
                   AVG(d7_return - COALESCE(bench_d7_return, 0)) excess
            FROM scenario_stocks WHERE d7_return IS NOT NULL""")
    o = dict(cursor.fetchone() or {})
    _n = o.get("n") or 0
    overall = {
        "count": _n,
        "benched": o.get("benched") or 0,
        "win_rate_d7": round((o.get("w") or 0) / _n * 100, 1) if _n else 0,
        "win_rate_d7_raw": round((o.get("rw") or 0) / _n * 100, 1) if _n else 0,
        "avg_d7_return": round(o.get("avg_d7") or 0, 2),
        "excess_d7_return": round(o.get("excess") or 0, 2),
        "basis": "시장 수익률 + 왕복 비용(국내 0.21% · 미국 0.15%) 초과분",
    }

    # ── 테마 이름표별 집계 [v3.194.0] ────────────────────────────────────────
    # [왜] scenario_keyword로는 집계가 불가능했다 — 6,816종 중 4,407종이 1회성이고
    # 40건 이상 쌓인 키워드가 0개였다. theme_id는 사전에 고정된 식별자라 표본이 쌓인다.
    # d20까지 함께 내는 이유: d7 전체 초과가 -1.31%p인데 d20은 +1.36%p로 부호가 뒤집힌다
    # (V17). 테마별로 '보유기간을 늘려야 하는 것'과 '아예 피할 것'이 갈릴 수 있다.
    _WIN_D20 = _win("d20_return", "bench_d20_return")
    cursor.execute(
        f"""SELECT COALESCE(theme_id, '미분류') AS theme_id,
                  COUNT(*) AS n,
                  SUM(CASE WHEN {_WIN_D7} THEN 1 ELSE 0 END) AS wins_d7,
                  AVG(d7_return - COALESCE(bench_d7_return, 0)) AS excess_d7,
                  COUNT(d20_return) AS n20,
                  SUM(CASE WHEN d20_return IS NOT NULL AND {_WIN_D20} THEN 1 ELSE 0 END) AS wins_d20,
                  AVG(CASE WHEN d20_return IS NOT NULL
                           THEN d20_return - COALESCE(bench_d20_return, 0) END) AS excess_d20
           FROM scenario_stocks
           WHERE d7_return IS NOT NULL
           GROUP BY COALESCE(theme_id, '미분류')
           ORDER BY n DESC"""
    )
    try:
        from theme_taxonomy import theme_label, theme_group
    except Exception:
        theme_label = theme_group = lambda x: str(x or "미분류")
    by_theme = []
    for r in cursor.fetchall():
        d = dict(r)
        n = d.get("n") or 0
        n20 = d.get("n20") or 0
        tid = d.get("theme_id")
        by_theme.append({
            "theme_id": tid,
            "label":    theme_label(None if tid == "미분류" else tid),
            "group":    theme_group(None if tid == "미분류" else tid),
            "count":    n,
            "win_rate_d7":  round((d.get("wins_d7") or 0) / n * 100, 1) if n else 0,
            "excess_d7":    round(d.get("excess_d7") or 0, 2),
            "count_d20":    n20,
            "win_rate_d20": round((d.get("wins_d20") or 0) / n20 * 100, 1) if n20 else None,
            "excess_d20":   round(d["excess_d20"], 2) if d.get("excess_d20") is not None else None,
        })

    # ── 뒷북(급등 후 편입) 분해 [v3.195.0] ──────────────────────────────────
    # V17 판정을 화면으로 옮긴다. 급등 편입분은 시간을 줘도 회복되지 않는다 —
    # d7 -4.12%p → d20 -4.43%p → d60 -6.32%p로 오히려 벌어진다(2026-09-29).
    by_chase = []
    for tag, cond in (("급등 후 편입", "mom5_at_capture >= 10"),
                      ("비급등", "mom5_at_capture < 10")):
        cursor.execute(
            f"""SELECT COUNT(*) n,
                       SUM(CASE WHEN {_WIN_D7} THEN 1 ELSE 0 END) w7,
                       AVG(d7_return) avg7,
                       AVG(d7_return - COALESCE(bench_d7_return, 0)) ex7,
                       COUNT(d20_return) n20,
                       SUM(CASE WHEN d20_return IS NOT NULL AND {_WIN_D20} THEN 1 ELSE 0 END) w20,
                       AVG(CASE WHEN d20_return IS NOT NULL
                                THEN d20_return - COALESCE(bench_d20_return, 0) END) ex20
                FROM scenario_stocks
                WHERE d7_return IS NOT NULL AND mom5_at_capture IS NOT NULL AND {cond}"""
        )
        d = dict(cursor.fetchone() or {})
        n, n20 = d.get("n") or 0, d.get("n20") or 0
        if not n:
            continue
        by_chase.append({
            "label": tag,
            "count": n,
            "win_rate_d7": round((d.get("w7") or 0) / n * 100, 1),
            # 성과 페이지 대표 카드가 '비급등' 행을 헤드라인으로 쓴다 [v3.202.0]
            "avg_d7_return": round(d.get("avg7") or 0, 2),
            "excess_d7": round(d.get("ex7") or 0, 2),
            "count_d20": n20,
            "win_rate_d20": round((d.get("w20") or 0) / n20 * 100, 1) if n20 else None,
            "excess_d20": round(d["ex20"], 2) if d.get("ex20") is not None else None,
        })
    cursor.execute("SELECT COUNT(*), COUNT(mom5_at_capture) FROM scenario_stocks")
    _mt, _mh = (cursor.fetchone() or (0, 0))[:2]
    chase_meta = {
        "measured": _mh or 0,
        "total": _mt or 0,
        "coverage_pct": round((_mh or 0) / _mt * 100, 1) if _mt else 0,
        "threshold": "포착 직전 5거래일 +10% 이상",
    }

    # ── 진입 기준가 분해 [v3.203.0] ──────────────────────────────────────────
    # 같은 행을 '등장일 종가 진입(종전)'과 '등장 순간 진입(지금)'으로 나란히 잰다.
    # 재계산이 끝난 행만 비교한다 — 섞으면 차이가 기준 탓인지 표본 탓인지 모른다.
    _BASIS_LABEL = {"quote": "장중 등장 · 등장 순간 시세",
                    "quote_pre": "정규장 전 등장 · 장외 체결가", "quote_after": "정규장 뒤 등장 · 장외 체결가", "close": "장중 등장 · 시세 없음(종가)",
                    "open": "장 전 등장 · 당일 시가", "next_open": "마감 뒤 등장 · 다음날 시가"}
    by_entry_basis = []
    cursor.execute(
        f"""SELECT COALESCE(entry_basis, 'pending') AS b, COUNT(*) n,
                   SUM(CASE WHEN {_WIN_D7} THEN 1 ELSE 0 END) w7,
                   AVG(d7_return) avg7
            FROM scenario_stocks WHERE d7_return IS NOT NULL
            GROUP BY b ORDER BY n DESC""")
    for r in cursor.fetchall():
        d = dict(r)
        n = d.get("n") or 0
        if not n:
            continue
        by_entry_basis.append({
            "basis": d["b"],
            "label": _BASIS_LABEL.get(d["b"], "재계산 대기(종가 기준)"),
            "count": n,
            "win_rate_d7": round((d.get("w7") or 0) / n * 100, 1),
            "avg_d7_return": round(d.get("avg7") or 0, 2),
        })
    _WIN_D7_LEG = _win("legacy_d7_return", "legacy_bench_d7_return")
    entry_compare = {}
    for tag, cond_new, cond_old in (("전체", "1=1", "1=1"),
                                    ("비급등", "mom5_at_capture < 10", "legacy_mom5 < 10")):
        cursor.execute(
            f"""SELECT SUM(CASE WHEN {cond_new} THEN 1 ELSE 0 END) n_new,
                       SUM(CASE WHEN {cond_new} AND {_WIN_D7} THEN 1 ELSE 0 END) w_new,
                       AVG(CASE WHEN {cond_new} THEN d7_return END) a_new,
                       SUM(CASE WHEN {cond_old} THEN 1 ELSE 0 END) n_old,
                       SUM(CASE WHEN {cond_old} AND {_WIN_D7_LEG} THEN 1 ELSE 0 END) w_old,
                       AVG(CASE WHEN {cond_old} THEN legacy_d7_return END) a_old
                FROM scenario_stocks
                WHERE entry_basis IS NOT NULL AND d7_return IS NOT NULL
                  AND legacy_d7_return IS NOT NULL""")
        d = dict(cursor.fetchone() or {})
        nn, no = d.get("n_new") or 0, d.get("n_old") or 0
        if not (nn and no):
            continue
        entry_compare[tag] = {
            "count_new": nn, "win_rate_d7_new": round((d.get("w_new") or 0) / nn * 100, 1),
            "avg_d7_new": round(d.get("a_new") or 0, 2),
            "count_close": no, "win_rate_d7_close": round((d.get("w_old") or 0) / no * 100, 1),
            "avg_d7_close": round(d.get("a_old") or 0, 2),
        }

    try:
        rescore = _rescore_scenarios(cursor)
    except Exception as e:
        rescore = {"error": str(e)}

    return {
        "rescore": rescore,
        "by_entry_basis": by_entry_basis,
        "entry_compare": entry_compare,
        "overall": overall,
        "by_scenario": by_scenario,
        "by_theme":  by_theme,
        "by_chase":  by_chase,
        "chase_meta": chase_meta,
        "by_horizon":  by_horizon,
        "top_winners": top_winners,
        "top_losers":  top_losers,
    }


def load_scenario_tracking_stats() -> dict:
    """시나리오 적중률 통계를 빠르게 조회한다 (가격 재추적 없이 DB 집계만).
    /scenario-tracking/stats(페이지 로드 시 호출) 전용 — 25초씩 걸리던 타임아웃 방지."""
    from db import get_db_conn
    conn = get_db_conn()
    try:
        stats = _aggregate_scenario_stats(conn.cursor())
    finally:
        conn.close()
    return {"updated_now": 0, **stats}


# ── 실측 적중률 배지 [v3.212.0] ──────────────────────────────────────────────
# AI가 붙인 probability_pct는 적중과 무관했다(2026-10-27, 본선·대안 둘 다 d7 46%).
# 갈린 축은 시나리오 방향 × 종목 역할이었다 — 강세 시나리오 수혜주 39%, 약세 시나리오
# 수혜주 57%·피해주 60%. 화면의 AI 확률 옆에 이 실측치를 붙여 '믿을 숫자'를 바꾼다.
# 최근 8주만 본다: 장세가 바뀌면 같이 바뀌어야 하는 숫자다(V25가 유지 여부를 판정).
_HIT_RATE_DAYS = 56
_HIT_RATE_MIN_N = 20
_hit_rate_cache: dict = {"ts": 0.0, "data": None}
_mom5_cache: dict = {}            # ticker → (ts, pct|None)
_HIT_RATE_TTL = 1800


def load_scenario_hit_rates() -> dict:
    """시장 방향(강세/약세/혼조) × 역할(수혜/피해/테마)별 최근 8주 d7 실측 적중률.
    같은 날 같은 종목·역할은 한 번만 센다. 표본이 _HIT_RATE_MIN_N 미만이면 win_rate=None.
    up/down_rate_d7 [v3.223.0] = 시장과 무관하게 주가가 실제로 오른/떨어진 비율. 승률 정의는 그대로다.
    약세 시나리오 수혜주는 시장을 70% 이겼지만 실제 오른 건 44%였다(11-05) — '수혜'가 대개
    '덜 빠짐'이라 승률만 보면 계좌가 줄어드는 걸 못 본다."""
    now = time.time()
    if _hit_rate_cache["data"] is not None and now - _hit_rate_cache["ts"] < _HIT_RATE_TTL:
        return _hit_rate_cache["data"]
    from db import get_db_conn
    win = _scenario_win_sql("d7_return", "bench_d7_return")
    conn = get_db_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""SELECT ticker, substr(captured_at, 1, 10) AS day, role, market_direction AS dir,
                       {win} AS w, d7_return - COALESCE(bench_d7_return, 0) AS ex, d7_return AS ret
                FROM scenario_stocks
                WHERE d7_return IS NOT NULL AND market_direction IS NOT NULL
                  AND captured_at >= date('now', ?)
                ORDER BY id""", (f"-{_HIT_RATE_DAYS} day",))
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    seen, groups = set(), {}
    for r in rows:
        k = (r["ticker"], r["day"], r["role"])
        if k in seen:
            continue
        seen.add(k)
        ex = -(r["ex"] or 0) if r["role"] == "피해" else (r["ex"] or 0)
        groups.setdefault((r["dir"], r["role"]), []).append((bool(r["w"]), ex, r["ret"]))
    buckets = []
    for (d, role), v in sorted(groups.items()):
        n = len(v)
        enough = n >= _HIT_RATE_MIN_N
        buckets.append({
            "direction": d, "role": role, "count": n,
            "win_rate_d7": round(sum(x[0] for x in v) / n * 100, 1) if enough else None,
            "excess_d7": round(sum(x[1] for x in v) / n, 2) if enough else None,
            "up_rate_d7": round(sum(x[2] > 0 for x in v) / n * 100, 1) if enough else None,
            "down_rate_d7": round(sum(x[2] < 0 for x in v) / n * 100, 1) if enough else None,
        })
    total = sum(len(v) for v in groups.values())
    wins = sum(x[0] for v in groups.values() for x in v)
    data = {"days": _HIT_RATE_DAYS, "min_count": _HIT_RATE_MIN_N, "buckets": buckets,
            "overall_win_rate_d7": round(wins / total * 100, 1) if total else None,
            "count": total}
    _hit_rate_cache.update(ts=now, data=data)
    return data


def scenario_live_mom5(tickers: list) -> dict:
    """화면에 뜬 시나리오 종목의 최근 5거래일 수익률(%) — '추격주의' 표시용.
    포착 직전 5일 +15% 이상이 d7 37%·평균 -4.3%로 최악 구간이었다(V17 뒷북과 같은 현상).
    오늘 봉(장중)까지 포함한다 — 지금 사면 쫓아 사는 것인지가 질문이라서. 30분 캐시."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime as _dt, timedelta as _td
    now = time.time()
    out, todo = {}, []
    for t in dict.fromkeys(str(x).strip() for x in tickers if str(x).strip()):
        hit = _mom5_cache.get(t)
        # 실패(None)는 5분만 기억한다 — 소스가 잠깐 막힌 걸 30분 동안 고정하지 않게
        if hit and now - hit[0] < (_HIT_RATE_TTL if hit[1] is not None else 300):
            out[t] = hit[1]
        else:
            todo.append(t)
    start = (_dt.now() - _td(days=20)).strftime("%Y-%m-%d")
    end = (_dt.now() + _td(days=1)).strftime("%Y-%m-%d")

    def _pct(closes):
        if len(closes) < 6 or not closes[-6] or closes[-6] <= 0:
            return None
        return round((closes[-1] - closes[-6]) / closes[-6] * 100, 2)

    def _one(t):
        try:
            df = _fetch_scenario_bars(t, t.isdigit(), start, end)
            v = _pct([float(x) for x in _bar_col(df, "Close").dropna()])
            if v is not None:
                return t, v
        except Exception:
            pass
        # FDR(국내)은 네이버 차트를 쓴다 — 10-27 네이버가 이 PC에서 통째로 안 열렸다. 토스 일봉으로 한 번 더.
        try:
            from toss_api import get_candles
            return t, _pct([c["close"] for c in get_candles(t, "1d", 8) if c.get("close")])
        except Exception:
            return t, None

    if todo:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for t, v in ex.map(_one, todo[:40]):
                _mom5_cache[t] = (now, v)
                out[t] = v
    return out


def load_scenario_tracking_list(limit: int = 300) -> list:
    """추적 중인 시나리오 종목 원본 목록 (DB만, 네트워크 0).
    현재가/현재수익률 보강은 라우터에서 캐시/배치로 처리한다."""
    from db import get_db_conn
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT ticker, name, market, scenario_keyword, scenario_title, role, horizon,
                      captured_at, captured_price, d1_return, d3_return, d7_return,
                      theme_id, mom5_at_capture, bench_d7_return, entry_basis, quote_price
               FROM scenario_stocks
               ORDER BY captured_at DESC
               LIMIT ?""",
            (limit,)
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return rows


_SCENARIO_TRACK_LOCK = threading.Lock()
_AIREC_TRACK_LOCK = threading.Lock()


def track_ai_recommendation_outcomes() -> dict:
    """AI추천(ai_recommendations)의 사후 성과(d1/d3/d7 수익률)를 logged_time 기준으로 자동 측정.
    추천 시점 가격을 따로 저장하지 않아도, 추천일 종가를 기준가로 잡아 1/3/7거래일 후 수익률을 계산한다.
    (시나리오 추적과 동일한 방식 — AI 호출 없이 가격 데이터만 사용.)"""
    if not _AIREC_TRACK_LOCK.acquire(blocking=False):
        return {"updated_now": 0, "skipped": "already_running"}
    try:
        return _track_ai_recommendation_outcomes_impl()
    finally:
        _AIREC_TRACK_LOCK.release()


def _track_ai_recommendation_outcomes_impl() -> dict:
    from db import get_db_conn
    from datetime import datetime, timedelta
    import FinanceDataReader as fdr
    import yfinance as yf

    conn = get_db_conn()
    cursor = conn.cursor()
    # 최근 30일 내 추천 중 아직 d7까지 안 채워진 것만 (오래된 건 한 번 채워지면 영구 스킵)
    cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    cursor.execute(
        """SELECT id, ticker, name, logged_time, d7_return
           FROM ai_recommendations
           WHERE logged_time >= ? AND d7_return IS NULL
           ORDER BY logged_time ASC""",
        (cutoff,)
    )
    rows = [dict(r) for r in cursor.fetchall()]
    today = datetime.now().date()
    pending = []

    for row in rows:
        try:
            logged = datetime.fromisoformat(str(row["logged_time"])[:19]).date()
        except Exception:
            try:
                logged = datetime.strptime(str(row["logged_time"])[:10], "%Y-%m-%d").date()
            except Exception:
                continue
        if (today - logged).days < 1:
            continue   # 하루도 안 지나면 측정 불가

        raw = str(row["ticker"]).strip()
        is_us = any(c.isalpha() for c in raw)
        ticker = raw.upper() if is_us else raw.zfill(6)
        fetch_start = (logged - timedelta(days=10)).strftime("%Y-%m-%d")
        end_date = (logged + timedelta(days=14)).strftime("%Y-%m-%d")

        try:
            if is_us:
                df = yf.download(ticker, start=fetch_start, end=end_date, progress=False, timeout=10)
            else:
                df = fdr.DataReader(ticker, fetch_start, end_date)
            if df is None or df.empty:
                continue

            # 기준가 = 추천일(logged) 이하 마지막 거래일 종가
            base_i = None
            for j, dt in enumerate(df.index):
                d = dt.date() if hasattr(dt, "date") else dt
                if d <= logged:
                    base_i = j
                else:
                    break
            if base_i is None:
                base_i = 0
            entry = float(df["Close"].iloc[base_i])
            if entry <= 0:
                continue

            def _p(offset):
                k = base_i + offset
                return float(df["Close"].iloc[k]) if len(df) > k else None

            d1, d3, d7 = _p(1), _p(3), _p(7)
            def _r(p): return round((p - entry) / entry * 100, 2) if p else None
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pending.append((entry, _r(d1), _r(d3), _r(d7), now, row["id"]))
        except Exception as e:
            print(f"[ai-rec tracking] {ticker} 실패: {e}")
            continue

    updated = 0
    if pending:
        try:
            cursor.executemany(
                """UPDATE ai_recommendations
                   SET rec_price = ?, d1_return = ?, d3_return = ?, d7_return = ?, outcome_checked_at = ?
                   WHERE id = ?""",
                pending,
            )
            conn.commit()
            updated = len(pending)
        except Exception as e:
            print(f"[ai-rec tracking] 일괄 저장 실패: {e}")
    conn.close()
    return {"updated_now": updated, "scanned": len(rows)}


_ANALYSIS_TRACK_LOCK = threading.Lock()


def track_analysis_history_outcomes() -> dict:
    """종목분석 이력(analysis_history)의 사후 성과(d1/d3/d7 수익률)를 자동 측정.

    분석일 종가를 기준가로 잡아 1/3/7거래일 후 수익률을 계산한다. AI 호출 없이 가격만 사용.
    [v3.140.0] 기존 ai_recommendations 추적은 그 테이블에 데이터가 들어오는 경로가 없어
    매일 빈 테이블을 돌고 있었다. 실제로 데이터가 쌓이는 쪽이 analysis_history이므로
    적중률 검증은 이쪽에서 한다.
    """
    if not _ANALYSIS_TRACK_LOCK.acquire(blocking=False):
        return {"updated_now": 0, "skipped": "already_running"}
    try:
        return _track_analysis_history_outcomes_impl()
    finally:
        _ANALYSIS_TRACK_LOCK.release()


def _track_analysis_history_outcomes_impl() -> dict:
    from db import get_db_conn
    from datetime import datetime, timedelta
    import FinanceDataReader as fdr
    import pandas as pd
    import yfinance as yf

    conn = get_db_conn()
    cursor = conn.cursor()
    # 최근 40일 내 분석 중 아직 d7이 안 채워진 것만. 7거래일 + 주말/휴일 여유를 감안한 창이며,
    # 한 번 채워진 행은 영구 스킵된다.
    cutoff = (datetime.now() - timedelta(days=40)).strftime("%Y-%m-%d")
    cursor.execute(
        """SELECT id, ticker, name, market, analysis_time
           FROM analysis_history
           WHERE analysis_time >= ? AND d7_return IS NULL
           ORDER BY analysis_time ASC""",
        (cutoff,),
    )
    rows = [dict(r) for r in cursor.fetchall()]
    today = datetime.now().date()
    pending = []

    for row in rows:
        try:
            analyzed = datetime.fromisoformat(str(row["analysis_time"])[:19]).date()
        except Exception:
            try:
                analyzed = datetime.strptime(str(row["analysis_time"])[:10], "%Y-%m-%d").date()
            except Exception:
                continue
        if (today - analyzed).days < 1:
            continue   # 하루도 안 지나면 측정 불가

        raw = str(row["ticker"]).strip()
        # market 컬럼을 우선 신뢰하고, 없을 때만 티커 모양으로 추정한다.
        mk = str(row.get("market") or "").strip().upper()
        is_us = (mk == "US") if mk in ("US", "KR") else any(c.isalpha() for c in raw)
        ticker = raw.upper() if is_us else raw.zfill(6)
        fetch_start = (analyzed - timedelta(days=10)).strftime("%Y-%m-%d")
        end_date = (analyzed + timedelta(days=20)).strftime("%Y-%m-%d")

        try:
            if is_us:
                df = yf.download(ticker, start=fetch_start, end=end_date, progress=False, timeout=10)
            else:
                df = fdr.DataReader(ticker, fetch_start, end_date)
            if df is None or df.empty:
                continue
            # yf.download는 단일 티커에도 MultiIndex 컬럼(('Close','AAPL'))을 준다.
            # df["Close"]는 그래도 통하지만 dropna(subset=["Close"])는 KeyError로 터지므로
            # 여기서 한 겹 벗겨 평평하게 만든다.
            if isinstance(df.columns, pd.MultiIndex):
                df = df.droplevel(1, axis=1)
            # yfinance는 당일 장 시작 전 행을 NaN으로 끼워 넣는다 — 기준가가 nan이 되는 걸 막는다.
            df = df.dropna(subset=["Close"])
            if df.empty:
                continue

            # 기준가 = 분석일(analyzed) 이하 마지막 거래일 종가
            base_i = None
            for j, dt in enumerate(df.index):
                d = dt.date() if hasattr(dt, "date") else dt
                if d <= analyzed:
                    base_i = j
                else:
                    break
            if base_i is None:
                base_i = 0
            entry = float(df["Close"].iloc[base_i])
            if entry <= 0:
                continue

            def _p(offset):
                k = base_i + offset
                return float(df["Close"].iloc[k]) if len(df) > k else None

            def _r(p):
                return round((p - entry) / entry * 100, 2) if p else None

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pending.append((entry, _r(_p(1)), _r(_p(3)), _r(_p(7)), now, row["id"]))
        except Exception as e:
            print(f"[analysis track] {ticker} 실패: {e}")
            continue

    updated = 0
    if pending:
        try:
            cursor.executemany(
                """UPDATE analysis_history
                   SET base_price = ?, d1_return = ?, d3_return = ?, d7_return = ?, outcome_checked_at = ?
                   WHERE id = ?""",
                pending,
            )
            conn.commit()
            updated = len(pending)
        except Exception as e:
            print(f"[analysis track] 일괄 저장 실패: {e}")
    conn.close()
    return {"updated_now": updated, "scanned": len(rows)}


def analysis_hit_rate(min_days: int = 0) -> dict:
    """종목분석 적중률 실측. AI가 낸 단기 전망의 '방향'이 실제와 맞았는지를 센다.

    short_term_view_pct는 "+5~+8%" 같은 구간 문자열이라 숫자를 모두 뽑아 평균 부호를 방향으로 본다.
    d7_return이 채워진 행만 대상. 표본이 없으면 n=0으로 반환하며, 판정은 호출부(VERIFY.md 기준)에서.
    """
    from db import get_db_conn
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT market, short_term_view_pct, d7_return, analysis_json
               FROM analysis_history
               WHERE d7_return IS NOT NULL AND short_term_view_pct IS NOT NULL"""
        )
        rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        conn.close()
        return {"n": 0, "error": str(e)[:80]}
    conn.close()

    hit = miss = flat = 0
    clamped_rows = 0
    err_sum = 0.0
    err_n = 0
    for r in rows:
        nums = [float(x) for x in re.findall(r'[-+]?\d+(?:\.\d+)?', str(r["short_term_view_pct"] or ""))]
        if not nums:
            continue
        pred = sum(nums) / len(nums)
        actual = float(r["d7_return"])
        if abs(pred) < 0.5:
            flat += 1
        elif (pred > 0) == (actual > 0):
            hit += 1
        else:
            miss += 1
        err_sum += abs(pred - actual)
        err_n += 1
        # 변동폭 앵커가 AI 원값을 잘라낸 비율 — 프롬프트 개선 효과의 대리 지표
        try:
            j = json.loads(r["analysis_json"] or "{}")
            if (j.get("volatility_anchor") or {}).get("clamped"):
                clamped_rows += 1
        except Exception:
            pass

    judged = hit + miss
    return {
        "n": len(rows),
        "judged": judged,
        "hit": hit,
        "miss": miss,
        "flat": flat,
        "hit_rate_pct": round(hit / judged * 100, 1) if judged else None,
        "mean_abs_error_pct": round(err_sum / err_n, 2) if err_n else None,
        "clamped_rows": clamped_rows,
        "clamped_rate_pct": round(clamped_rows / len(rows) * 100, 1) if rows else None,
    }



def track_confluence_outcomes() -> dict:
    """교차검증 원장(confluence_log)의 사후 성과(d1/d3/d7)를 채운다. AI 호출 없이 가격만 사용.

    기준일은 event_date — 교차검증이 **성립한 날**(대조군은 최초 포착일)이다. 화면에 뜬 날이
    아니라 신호가 성립한 날을 기준으로 재야 "그때 샀으면" 질문에 답이 된다.
    가격 조회 방식은 track_analysis_history_outcomes와 동일하게 맞춘다 — 두 원장이 서로 다른
    기준으로 재면 비교가 무의미해진다.
    """
    from db import get_db_conn
    from datetime import datetime, timedelta
    import FinanceDataReader as fdr
    import pandas as pd
    import yfinance as yf

    conn = get_db_conn()
    cursor = conn.cursor()
    cutoff = (datetime.now() - timedelta(days=40)).strftime("%Y-%m-%d")
    cursor.execute(
        """SELECT id, ticker, name, market, event_date FROM confluence_log
           WHERE event_date >= ? AND d7_return IS NULL ORDER BY event_date ASC""",
        (cutoff,),
    )
    rows = [dict(r) for r in cursor.fetchall()]
    today = datetime.now().date()
    pending = []

    for row in rows:
        try:
            evt = datetime.strptime(str(row["event_date"])[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        if (today - evt).days < 1:
            continue

        raw = str(row["ticker"]).strip()
        mk = str(row.get("market") or "").strip().lower()
        is_us = (mk == "us") if mk in ("us", "kr") else any(c.isalpha() for c in raw)
        ticker = raw.upper() if is_us else raw.zfill(6)
        fetch_start = (evt - timedelta(days=10)).strftime("%Y-%m-%d")
        end_date = (evt + timedelta(days=20)).strftime("%Y-%m-%d")

        try:
            if is_us:
                df = yf.download(ticker, start=fetch_start, end=end_date, progress=False, timeout=10)
            else:
                df = fdr.DataReader(ticker, fetch_start, end_date)
            if df is None or df.empty:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df = df.droplevel(1, axis=1)
            df = df.dropna(subset=["Close"])
            if df.empty:
                continue

            base_i = None
            for j, dt in enumerate(df.index):
                d = dt.date() if hasattr(dt, "date") else dt
                if d <= evt:
                    base_i = j
                else:
                    break
            if base_i is None:
                base_i = 0
            entry = float(df["Close"].iloc[base_i])
            if entry <= 0:
                continue

            def _p(offset):
                k = base_i + offset
                return float(df["Close"].iloc[k]) if len(df) > k else None

            def _r(p):
                return round((p - entry) / entry * 100, 2) if p else None

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pending.append((entry, _r(_p(1)), _r(_p(3)), _r(_p(7)), now, row["id"]))
        except Exception as e:
            print(f"[confluence track] {ticker} 실패: {e}")
            continue

    updated = 0
    if pending:
        try:
            cursor.executemany(
                """UPDATE confluence_log
                   SET base_price = ?, d1_return = ?, d3_return = ?, d7_return = ?, outcome_checked_at = ?
                   WHERE id = ?""",
                pending,
            )
            conn.commit()
            updated = len(pending)
        except Exception as e:
            print(f"[confluence track] 일괄 저장 실패: {e}")
    conn.close()
    return {"updated_now": updated, "scanned": len(rows)}


def track_scenario_stocks_performance(limit: int = 2500) -> dict:
    """시나리오에 등장한 종목들의 등장 시점 가격 + 1/3/7일 후 가격 자동 추적."""
    # 중복 실행 방지: 이미 추적이 돌고 있으면 즉시 반환.
    # (동시 실행 시 느린 네트워크 구간에서 DB write 락이 겹쳐 'database is locked' 발생)
    if not _SCENARIO_TRACK_LOCK.acquire(blocking=False):
        return {"updated_now": 0, "skipped": "already_running"}
    try:
        return _track_scenario_stocks_performance_impl(limit)
    finally:
        _SCENARIO_TRACK_LOCK.release()


# ── 진입 기준가 [v3.203.0] ────────────────────────────────────────────────────
# 종전: 등장일(또는 직전 거래일) **종가**에 샀다고 쳤다. 등장 순간 실제로 살 수 있던
# 가격이 아니다. 국내 측정분의 등장 시각(2026-10-19 실측):
#   · 장중(09~15시) 48% → 등장 뒤 오른 만큼 비싸게 산 셈(승률 과소)
#   · 마감 뒤(16~23시) 35% → 등장 **전에** 정해진 가격으로 산 셈, 다음 날 갭을 안 냄(과대)
#   · 장 전(00~08시) 17% → 그날 장중 움직임만큼 어긋남
# 지금: 등장 순간 실제로 살 수 있던 가격.
#   · 장중 + 저장 순간 시세(quote_price) 있음 → 그 시세                basis='quote'
#   · 장중인데 시세 없음(과거 행·조회 실패) → 그날 종가(종전과 같음)    basis='close'
#   · 장 시작 전 → 그날 시가                                            basis='open'
#   · 장 마감 뒤·휴장일 → 다음 거래일 시가                               basis='next_open'
# 매도(d1~d60)는 **진입봉** 기준 n거래일 뒤 종가다. 시각 판정은 그 시장의 현지 시간으로
# 한다 — 미국은 한국 날짜와 하루씩 어긋나서 종전 방식이 엉뚱한 봉을 잡았다.
_MARKET_SESSION = {
    "kr": ("Asia/Seoul", (9, 0), (15, 30)),
    "us": ("America/New_York", (9, 30), (16, 0)),
    "jp": ("Asia/Tokyo", (9, 0), (15, 30)),
    "hk": ("Asia/Hong_Kong", (9, 30), (16, 0)),
    "cn": ("Asia/Shanghai", (9, 30), (15, 0)),
    "de": ("Europe/Berlin", (9, 0), (17, 30)),
    "uk": ("Europe/London", (8, 0), (16, 30)),
    # 장 시간을 확인 안 한 시장은 종전 방식(등장일 이하 마지막 종가)으로 둔다
}

# 시장별 기준 지수 [v3.199.0] — 종전에는 '미국이냐 아니냐'뿐이라 해외 상장 심볼이
# 전부 S&P500과 비교됐다(8035.T 도쿄일렉트론·1211.HK BYD·2222.SR 아람코, 실측 5행).
# 사우디(^TASI)는 yfinance가 주지 않아 일부러 비워둔다 — 없는 기준선을 지어내면
# '시장 대비'가 아니라 절대 수익을 재면서 그렇게 안 보인다.
_BENCH_SYMBOL = {
    "us": "^GSPC", "jp": "^N225", "hk": "^HSI", "cn": "000001.SS",
    "de": "^GDAXI", "uk": "^FTSE",
    # "sa": ^TASI 없음 · ca/au/fr/nl/it/es/ch/tw 미확인 — 확인한 것만 넣는다
}


def _bar_col(df, name: str):
    """일봉의 한 컬럼을 1차원으로 — yfinance 멀티인덱스(NVDA에서 실측) 방어."""
    col = df[name]
    if hasattr(col, "columns"):
        col = col.iloc[:, 0]
    return col


# 장외 체결가 진입 — 사용자는 정규장 밖에서도 산다.
#   [v3.204.0] 국내 넥스트레이드 프리 08:00~08:50 · 애프터 15:30~20:00
#   [v3.206.0] 미국 프리 04:00~09:30 · 애프터 16:00~20:00 · 주간거래 20:00~04:00(현지)
#     = 사실상 평일 24시간. 토스가 주간거래 체결가를 준다(2026-10-19 KST 10:41 AAPL 실측).
# 두 갈래로 접는다:
#   'pre'   = 그날 정규장 **전** (진입봉 = 그날, 지수는 그날 시가에서)      basis='quote_pre'
#   'after' = 그날 정규장 **뒤** (진입봉 = 그날, d1 = 다음날 종가, 지수는 그날 종가에서)
#             미국 주간거래 저녁분(20~24시)도 여기다 — 그날 봉은 이미 끝났다.  basis='quote_after'
# 체결가가 '지금 거래된 값'일 때만 쓴다(토스 timestamp가 같은 갈래·등장 30분 안).
# NXT 미상장·무체결이면 직전 종가가 남아 있으므로 종전처럼 정규장 시가(open / next_open)로 간다.
_EXT_WINDOWS = {
    #       pre 갈래              after 갈래        가격 상식 범위(직전 종가 대비)
    "kr": (((8, 0), (9, 0)),   ((15, 30), (20, 0)), 0.30),   # 가격제한폭 ±30%
    "us": (((0, 0), (9, 30)),  ((16, 0), (24, 0)), 0.50),   # 제한폭 없음 — 다른 종목 값만 거른다
}


def _fresh_ext_quote(quote_price, quote_ts, local, window, ref_close, band) -> float | None:
    """장외 시간대에 받은 시세가 실제 그 시간대 체결가면 그 값, 아니면 None."""
    from datetime import datetime as _dt
    try:
        q = float(quote_price or 0)
        if q <= 0 or not quote_ts or not ref_close:
            return None
        ts = _dt.fromisoformat(str(quote_ts)).astimezone(local.tzinfo)
    except Exception:
        return None
    start, end = window
    t = (ts.hour, ts.minute)
    in_window = ts.date() == local.date() and start <= t < end
    # after 갈래의 시작 시각(국내 15:30·미국 16:00)은 정규장 종가 체결이다 — 장외 체결로 치지 않는다
    if start in ((15, 30), (16, 0)) and t == start:
        in_window = False
    recent = abs((local - ts).total_seconds()) <= 1800
    sane = ref_close * (1 - band) <= q <= ref_close * (1 + band)
    return q if (in_window and recent and sane) else None


def _scenario_entry(df, captured_at, mkt: str, quote_price=None, quote_ts=None):
    """등장 순간 실제로 살 수 있던 진입가. (진입봉 인덱스, 진입가, basis) — 진입봉이 아직
    없으면(마감 뒤 등장인데 다음 거래일이 안 왔다) None."""
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    cap = _dt.fromisoformat(str(captured_at)[:19])
    dates = [(d.date() if hasattr(d, "date") else d) for d in df.index]
    opens, closes = _bar_col(df, "Open"), _bar_col(df, "Close")
    highs, lows = _bar_col(df, "High"), _bar_col(df, "Low")

    def _open(i):
        # 거래정지일은 FDR이 시가를 0으로 준다 — 그날 종가로 대신한다
        o = float(opens.iloc[i])
        return o if o == o and o > 0 else float(closes.iloc[i])

    sess = _MARKET_SESSION.get(mkt)
    if sess is None:
        idx = None
        for j, d in enumerate(dates):
            if d <= cap.date():
                idx = j
            else:
                break
        return (idx, float(closes.iloc[idx]), "close") if idx is not None else None

    tz, open_hm, close_hm = sess
    # captured_at은 노트북 시계(KST)로 찍힌다
    local = cap.replace(tzinfo=ZoneInfo("Asia/Seoul")).astimezone(ZoneInfo(tz))
    ld, hm = local.date(), (local.hour, local.minute)
    day_i = next((j for j, d in enumerate(dates) if d == ld), None)
    ext = _EXT_WINDOWS.get(mkt)
    if ext:
        pre_w, after_w, band = ext
        if pre_w[0] <= hm < pre_w[1] and day_i is not None and day_i >= 1:
            q = _fresh_ext_quote(quote_price, quote_ts, local, pre_w,
                                 float(closes.iloc[day_i - 1]), band)
            if q:
                return day_i, q, "quote_pre"
        elif after_w[0] <= hm < after_w[1]:
            # 그날이 휴장(미국 일요일 밤 주간거래 등)이면 직전 거래일 봉이 진입봉이다
            last_i = None
            for j, d in enumerate(dates):
                if d <= ld:
                    last_i = j
                else:
                    break
            if last_i is not None:
                q = _fresh_ext_quote(quote_price, quote_ts, local, after_w,
                                     float(closes.iloc[last_i]), band)
                if q:
                    return last_i, q, "quote_after"
    if day_i is not None and hm < open_hm:
        return day_i, _open(day_i), "open"
    if day_i is not None and hm < close_hm:
        q = float(quote_price) if quote_price else 0.0
        # 시세가 그날 고저 범위를 크게 벗어나면 다른 종목·다른 날 값이다 — 쓰지 않는다
        if q > 0 and float(lows.iloc[day_i]) * 0.97 <= q <= float(highs.iloc[day_i]) * 1.03:
            return day_i, q, "quote"
        return day_i, float(closes.iloc[day_i]), "close"
    nxt = next((j for j, d in enumerate(dates) if d > ld), None)
    if nxt is None:
        return None
    return nxt, _open(nxt), "next_open"


def backfill_perf_benchmarks() -> dict:
    """스크리너(d1·d3·d7)·에이전트 확정 거래(매수~매도) 행에 같은 기간 지수 수익률을 채운다 (v3.214.0).
    시나리오만 시장 대비로 채점하고 나머지는 '0%보다 올랐나'로 채점해서, 하락장에선 같은 화면의
    세 기능이 서로 다른 잣대로 비교되고 있었다(10-28). 지수 2개만 받으므로 회당 호출 2~4번."""
    import FinanceDataReader as fdr
    import yfinance as yf
    from datetime import datetime, timedelta
    from db import get_db_conn
    series = {}

    def _ser(mkt):
        if mkt in series:
            return series[mkt]
        ser = None
        for src in ((("fdr", "KS11"), ("yf", "^KS11")) if mkt == "kr" else (("yf", "^GSPC"),)):
            try:
                if src[0] == "fdr":
                    df = fdr.DataReader(src[1], "2026-01-01")
                else:
                    df = yf.download(src[1], start="2026-01-01", progress=False, timeout=15)
                if df is not None and not df.empty:
                    o, c = _bar_col(df, "Open"), _bar_col(df, "Close")
                    ser = [(d.strftime("%Y-%m-%d"), float(o.loc[d]), float(v)) for d, v in c.dropna().items()]
                    break
            except Exception as e:
                print(f"[perf bench] {src[1]} 실패: {e}")
        series[mkt] = ser
        return ser

    def _idx(ser, day):  # day 이하 마지막 거래일 위치
        bi = None
        for j, (d, _, _) in enumerate(ser):
            if d <= day:
                bi = j
            else:
                break
        return bi

    out = {"screener": 0, "agent": 0}
    conn = get_db_conn(); cur = conn.cursor()
    # 스크리너: 픽 날 종가 진입 → 3·7거래일 뒤 종가 (d3/d7과 같은 오프셋)
    rows = cur.execute("""SELECT id, picked_date, d1_return, d3_return, d7_return, COALESCE(market, 'kr') AS market
                          FROM screener_backtest_results
                          WHERE (d1_return IS NOT NULL AND bench_d1_return IS NULL)
                             OR (d3_return IS NOT NULL AND bench_d3_return IS NULL)
                             OR (d7_return IS NOT NULL AND bench_d7_return IS NULL)""").fetchall()
    _sers = {}
    for r in rows:
        _m = "us" if r["market"] == "us" else "kr"
        if _m not in _sers:
            _sers[_m] = _ser(_m)
        ser = _sers[_m]
        if not ser:
            continue
        bi = _idx(ser, str(r["picked_date"])[:10])
        if bi is None:
            continue
        c0 = ser[bi][2]
        b1 = round((ser[bi + 1][2] / c0 - 1) * 100, 2) if bi + 1 < len(ser) and r["d1_return"] is not None else None
        b3 = round((ser[bi + 3][2] / c0 - 1) * 100, 2) if bi + 3 < len(ser) and r["d3_return"] is not None else None
        b7 = round((ser[bi + 7][2] / c0 - 1) * 100, 2) if bi + 7 < len(ser) and r["d7_return"] is not None else None
        if b1 is None and b3 is None and b7 is None:
            continue
        cur.execute("UPDATE screener_backtest_results SET bench_d1_return = COALESCE(bench_d1_return, ?), "
                    "bench_d3_return = COALESCE(bench_d3_return, ?), "
                    "bench_d7_return = COALESCE(bench_d7_return, ?) WHERE id = ?", (b1, b3, b7, r["id"]))
        out["screener"] += 1
    # 에이전트 확정 거래: 매수 시각(장중 → 그날 시가) ~ 매도 시각(그날 종가). 미국은 KST-14h로 현지 날짜.
    rows = cur.execute("""SELECT rowid AS id, ticker, buy_date AS decided_at, sell_date AS outcome_checked_at
                          FROM trade_history
                          WHERE UPPER(owner) = 'AI_AGENT' AND bench_return IS NULL
                            AND COALESCE(buy_date, '') != '' AND COALESCE(sell_date, '') != ''""").fetchall()
    for r in rows:
        us = not str(r["ticker"]).isdigit()
        ser = _ser("us" if us else "kr")
        if not ser:
            continue

        def _day(ts):
            dt = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
            return (dt - timedelta(hours=14) if us else dt).strftime("%Y-%m-%d")
        d0, d1 = _day(r["decided_at"]), _day(r["outcome_checked_at"])
        i0, i1 = _idx(ser, d0), _idx(ser, d1)
        if i0 is None or i1 is None:
            continue
        b0 = ser[i0][1] if ser[i0][0] == d0 and ser[i0][1] > 0 else ser[i0][2]
        cur.execute("UPDATE trade_history SET bench_return = ? WHERE rowid = ?",
                    (round((ser[i1][2] / b0 - 1) * 100, 2), r["id"]))
        out["agent"] += 1
    conn.commit(); conn.close()
    return out


def _make_bench_lookup():
    """기준 지수 수익률 조회기 — 사이클마다 지수 2~3개만 받는다(시장별 캐시)."""
    import FinanceDataReader as fdr
    import yfinance as yf
    cache: dict = {}

    def _series(market: str):
        key = str(market or "us").lower()
        if key in cache:
            return cache[key]
        ser = None
        try:
            if key == "kr":
                bdf = fdr.DataReader("KS11", "2026-01-01")
            else:
                sym = _BENCH_SYMBOL.get(key)
                bdf = yf.download(sym, start="2026-01-01", progress=False, timeout=10) if sym else None
            if bdf is not None and not bdf.empty:
                o, c = _bar_col(bdf, "Open"), _bar_col(bdf, "Close")
                ser = [(d.date(), float(o.loc[d]), float(v)) for d, v in c.dropna().items()]
        except Exception as e:
            print(f"[scenario tracking] 벤치마크({key}) 로드 실패: {e}")
        cache[key] = ser
        return ser

    def lookup(entry_date, basis: str, market: str):
        """진입봉과 **같은 거래일 오프셋**의 지수 수익률(%) 1·3·7·20·60. 못 구하면 None들.
        종목을 시가·장중에 샀으면 지수도 그날 시가에서 출발한다(장중 지수값은 없어 시가로 근사)."""
        none5 = (None,) * 5
        ser = _series(market)
        if not ser:
            return none5
        bi = None
        for j, (d, _, _) in enumerate(ser):
            if d <= entry_date:
                bi = j
            else:
                break
        if bi is None:
            return none5
        d0, o0, c0 = ser[bi]
        # 애프터마켓 진입은 지수가 이미 그날 종가로 끝난 뒤다 — 종가에서 출발
        b0 = o0 if (basis not in ("close", "quote_after") and d0 == entry_date
                    and o0 == o0 and o0 > 0) else c0
        if b0 <= 0:
            return none5

        def _br(off):
            k = bi + off
            return round((ser[k][2] - b0) / b0 * 100, 2) if k < len(ser) else None

        return (_br(1), _br(3), _br(7), _br(20), _br(60))

    def since(cap_date, basis: str, market: str):
        """진입부터 **지금까지** 지수 수익률(%) — 7일이 안 찬 행의 진행 중 판정용.
        다음날 시가 진입(next_open)은 등장일 다음 거래일 시가가 출발점이다. 아직 진입 전이면 None."""
        ser = _series(market)
        if not ser:
            return None
        if basis == "next_open":
            nxt = [x for x in ser if x[0] > cap_date]
            if not nxt:
                return None
            b0 = nxt[0][1]
        else:
            prev = [x for x in ser if x[0] <= cap_date]
            if not prev:
                return None
            d0, o0, c0 = prev[-1]
            b0 = o0 if (basis not in ("close", "quote_after") and d0 == cap_date
                        and o0 == o0 and o0 > 0) else c0
        if not b0 or b0 <= 0:
            return None
        return round((ser[-1][2] - b0) / b0 * 100, 2)

    lookup.since = since
    return lookup


_LIST_BENCH = {"at": 0.0, "fn": None}


def add_scenario_list_verdicts(rows: list) -> list:
    """추적 목록 행마다 성적표와 **같은 기준**의 판정을 붙인다 [v3.218.0].
    종전 목록은 '±1% 넘게 오르면 적중'(시장 무시)이라 성적표 승률과 판정이 엇갈렸다 —
    코스피 +5%일 때 +3% 오른 종목이 목록에선 ✅, 성적표에선 빗나감.
      · 7일 확정 행: _rescore_scenarios와 같은 식(d7 - 지수 d7, 피해는 반대, 비용 초과면 적중)
      · 7일 전 행: 같은 식을 '지금까지'로 — 확정이 아니라 진행 중 표시(lead/lag)
    """
    import time as _time
    from datetime import datetime as _dt, timedelta as _td
    if _LIST_BENCH["fn"] is None or _time.time() - _LIST_BENCH["at"] > 600:
        _LIST_BENCH["fn"], _LIST_BENCH["at"] = _make_bench_lookup(), _time.time()
    bench = _LIST_BENCH["fn"]

    for r in rows:
        mkt = (r.get("market") or ("kr" if str(r.get("ticker", "")).isdigit() else "us")).lower()
        fee = 0.21 if mkt == "kr" else 0.15
        sgn = -1 if r.get("role") == "피해" else 1
        r["fee"] = fee
        r["verdict"] = None
        d7 = r.get("d7_return")
        if d7 is not None:
            b7 = r.get("bench_d7_return")
            r["bench_return"] = b7
            ex = round(sgn * (d7 - (b7 or 0)), 2)
            r["excess"] = ex
            r["verdict"] = "hit" if ex > fee else "miss"
            continue
        cur = r.get("current_return")
        if cur is None:
            continue
        try:
            cap = _dt.strptime(str(r.get("captured_at"))[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        if mkt != "kr":
            cap = cap - _td(hours=14)      # KST → 현지 거래일(백필과 같은 근사)
        b = bench.since(cap.date(), r.get("entry_basis") or "", mkt)
        r["bench_return"] = b
        ex = round(sgn * (cur - (b or 0)), 2)
        r["excess"] = ex
        r["verdict"] = "lead" if ex > fee else "lag"
    return rows


def _measure_scenario_row(df, row: dict, mkt: str, bench) -> tuple | None:
    """한 행의 진입가·n일 뒤 가격·수익률·지수·포착 직전 모멘텀. UPDATE 인자 순서로 반환.
    진입봉이 아직 없으면 None(실패가 아니다 — 다음 사이클에 다시 본다)."""
    from datetime import datetime as _dt
    ent = _scenario_entry(df, row["captured_at"], mkt, row.get("quote_price"), row.get("quote_ts"))
    if ent is None:
        return None
    ei, entry, basis = ent
    if not entry or entry <= 0:
        return None
    closes = _bar_col(df, "Close")

    def _p(off):
        k = ei + off
        return float(closes.iloc[k]) if len(closes) > k else None

    d1, d3, d7, d20, d60 = _p(1), _p(3), _p(7), _p(20), _p(60)
    def _r(p): return round((p - entry) / entry * 100, 2) if p else None

    # 포착 직전 5거래일 수익률 — '뒷북 여부'. [v3.203.0] 등장 **전에 끝난** 마지막 봉에서 잰다.
    # 종전에는 등장일 종가를 썼는데, 장중 등장 종목이 등장 뒤 급등하면 그 급등까지 '등장 전
    # 모멘텀'으로 세서 급등 편입으로 분류됐다(미래 정보). 장 시간을 모르는 시장은 종전대로.
    # 애프터마켓 진입은 그날 정규장이 이미 끝났으므로 그날 봉까지 등장 전이다
    pre = ei - 1 if (mkt in _MARKET_SESSION and basis != "quote_after") else ei
    mom5 = None
    if pre >= 5:
        prev, last = float(closes.iloc[pre - 5]), float(closes.iloc[pre])
        if prev > 0:
            mom5 = round((last - prev) / prev * 100, 2)

    ed = df.index[ei]
    ed = ed.date() if hasattr(ed, "date") else ed
    b1, b3, b7, b20, b60 = bench(ed, basis, mkt)
    now = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    return (entry, d1, d3, d7, d20, d60,
            _r(d1), _r(d3), _r(d7), _r(d20), _r(d60),
            b1, b3, b7, b20, b60, mom5, basis, now, row["id"])


# 종가 기준 시절 값(legacy_*)은 **처음 재계산될 때 한 번만** 떠 둔다 — SQLite의 SET 우변은
# 갱신 전 값을 보므로 같은 문장 안에서 안전하다.
_SCENARIO_MEASURE_UPDATE = """UPDATE scenario_stocks
   SET legacy_d7_return = CASE WHEN entry_basis IS NULL THEN d7_return ELSE legacy_d7_return END,
       legacy_bench_d7_return = CASE WHEN entry_basis IS NULL THEN bench_d7_return ELSE legacy_bench_d7_return END,
       legacy_d20_return = CASE WHEN entry_basis IS NULL THEN d20_return ELSE legacy_d20_return END,
       legacy_bench_d20_return = CASE WHEN entry_basis IS NULL THEN bench_d20_return ELSE legacy_bench_d20_return END,
       legacy_mom5 = CASE WHEN entry_basis IS NULL THEN mom5_at_capture ELSE legacy_mom5 END,
       captured_price = ?, d1_price = ?, d3_price = ?, d7_price = ?,
       d20_price = ?, d60_price = ?,
       d1_return = ?, d3_return = ?, d7_return = ?,
       d20_return = ?, d60_return = ?,
       bench_d1_return = ?, bench_d3_return = ?, bench_d7_return = ?,
       bench_d20_return = ?, bench_d60_return = ?,
       mom5_at_capture = COALESCE(?, mom5_at_capture),
       entry_basis = ?,
       updated_at = ?
   WHERE id = ?"""


def _fetch_scenario_bars(ticker: str, is_kr: bool, start: str, end: str):
    import FinanceDataReader as fdr
    import yfinance as yf
    if is_kr:
        return fdr.DataReader(ticker, start, end)
    return yf.download(ticker, start=start, end=end, progress=False, timeout=10)


def _track_scenario_stocks_performance_impl(limit: int = 2500) -> dict:
    from db import get_db_conn, resolve_market as _rm
    from datetime import datetime, timedelta

    conn = get_db_conn()
    cursor = conn.cursor()
    # [v3.193.0] 장기 창(d20·d60)이 생기면서 "이미 끝난 행"의 정의가 달라졌다.
    # 전부 읽어 파이썬에서 거르면 매일 수천 행이 네트워크로 내려간다 — SQL에서 추린다.
    #   · d60까지 찬 행은 영원히 끝
    #   · d20(20거래일 ≈ 28달력일)·d60(60거래일 ≈ 84달력일)은 시간이 지나야 채울 수 있다
    cursor.execute(
        """SELECT id, ticker, name, market, captured_at, captured_price, quote_price, quote_ts,
                  d1_return, d3_return, d7_return, d20_return, d60_return
           FROM scenario_stocks
           WHERE d60_return IS NULL
             AND COALESCE(track_attempts, 0) < 5
             AND (
                  d7_return IS NULL
               OR (d20_return IS NULL AND julianday('now') - julianday(captured_at) >= 28)
               OR (julianday('now') - julianday(captured_at) >= 84)
             )
           ORDER BY CASE WHEN d1_return IS NULL THEN 0
                         WHEN d7_return IS NULL THEN 1
                         WHEN d20_return IS NULL THEN 2 ELSE 3 END,
                    captured_at ASC
           LIMIT ?""",
        (int(limit),),
    )
    # [v3.201.1] 정렬을 '오래된 순'에서 '짧은 창 먼저'로 바꿨다.
    # [왜] d20·d60 창(v3.193.0)이 생기자 대기열이 7,959행으로 불었는데 하루 600행을
    # 오래된 순으로만 집었다. 5~8월 행(d20·d60 대기)이 매일 600칸을 다 먹어서
    # 9/19 이후 포착분은 d3조차 한 번도 채워지지 않았다 — 화면 적중률이 9월 중순에 멈춘 원인.
    # d1~d7은 화면 적중률의 재료라 먼저, 장기 창은 남는 칸으로 채운다.
    # [v3.220.2] 같은 일이 '7일 대기열'에서 또 났다. 시나리오가 하루 250~320행으로 늘자
    # d7을 기다리는 행만 1,800행 — 600칸을 10-20~22 행이 매일 다 먹어서
    # 10-23 오후 이후 포착분은 진입가조차 한 번도 안 채워졌다(성적표가 10-23에 멈춤).
    # 한 번도 안 잰 행(d1 공백)을 맨 앞에, 칸은 2,500으로. 같은 종목·같은 날은 봉 캐시로 한 번만 받는다.
    rows = [dict(r) for r in cursor.fetchall()]
    today = datetime.now().date()
    # 네트워크 단계(느림)와 DB write 단계(빠름)를 분리한다.
    # [v3.192.0] 시장 기준선 — 종목과 **같은 거래일 오프셋**으로 잰다.
    bench = _make_bench_lookup()

    pending_updates = []
    # 조회가 실패한 행 — 시도 횟수를 올려 5회 뒤에는 대상에서 빠지게 한다.
    # [왜] 비상장 자리표시자('미상장'·'비상장')와 yfinance가 못 주는 ADR(BMWYY·IFX)을
    #      매일 다시 두드리고 있었다. 로그에 "['비상장'] possibly delisted"가 매일 찍혔다.
    failed_ids: list = []
    _bar_cache: dict = {}

    for row in rows:
        try:
            captured = datetime.fromisoformat(str(row["captured_at"])[:19]).date()
        except Exception:
            continue
        if (today - captured).days < 1:
            continue
        # 대상 선별은 위 SQL이 한다 — 두 곳에 두면 어긋난다.

        raw_ticker = str(row["ticker"]).strip()
        # 시장은 티커에서 직접 판정한다 [v3.199.0] — DB의 market 컬럼은 종전 규칙
        # ("영문 포함이면 us")으로 쓰인 과거 값이 섞여 있어 그대로 믿을 수 없다.
        mkt = _rm(raw_ticker)
        if mkt == "unknown":
            failed_ids.append(row["id"])
            continue
        is_kr = (mkt == "kr")
        ticker = raw_ticker.zfill(6) if is_kr else raw_ticker.upper()
        # [v3.195.0] 포착 직전 5거래일 모멘텀을 재려면 진입봉 앞에 6봉이 있어야 한다
        # (연휴가 끼면 10달력일로는 모자란다).
        fetch_start = (captured - timedelta(days=15)).strftime("%Y-%m-%d")
        # d60(60거래일)까지 담으려면 약 90달력일이 필요하다.
        end_date = (captured + timedelta(days=95)).strftime("%Y-%m-%d")

        try:
            # 같은 종목이 여러 시나리오에 중복 등장한다(실측 9,752행 / 1,048티커 = 9.3배).
            # 티커+구간 단위로 캐시하지 않으면 같은 봉을 아홉 번 받는다.
            _ck = (ticker, fetch_start, end_date)
            if _ck in _bar_cache:
                df = _bar_cache[_ck]
            else:
                df = _fetch_scenario_bars(ticker, is_kr, fetch_start, end_date)
                _bar_cache[_ck] = df
            if df is None or df.empty:
                failed_ids.append(row["id"])
                continue
            m = _measure_scenario_row(df, row, mkt, bench)
            if m is not None:
                pending_updates.append(m)
        except Exception as e:
            failed_ids.append(row["id"])
            print(f"[scenario tracking] {ticker} 실패: {e}")
            continue

    # 네트워크 단계가 끝난 뒤에만 write 트랜잭션을 짧게 열어 일괄 커밋한다.
    updated = 0
    if pending_updates:
        try:
            cursor.executemany(_SCENARIO_MEASURE_UPDATE, pending_updates)
            conn.commit()
            updated = len(pending_updates)
        except Exception as e:
            print(f"[scenario tracking] 일괄 저장 실패: {e}")
    if failed_ids:
        try:
            cursor.executemany(
                "UPDATE scenario_stocks SET track_attempts = COALESCE(track_attempts, 0) + 1 "
                "WHERE id = ?", [(i,) for i in failed_ids])
            conn.commit()
        except Exception as e:
            print(f"[scenario tracking] 실패 기록 실패: {e}")

    # 집계는 공용 헬퍼로 위임 (DB만 사용) — /stats 경량 조회와 동일 로직 공유
    stats = _aggregate_scenario_stats(cursor)
    conn.close()
    return {"updated_now": updated, **stats}


def rebase_scenario_entries(max_tickers: int = 150) -> dict:
    """[v3.203.0] 이미 측정된 과거 행을 '등장 순간 진입가' 기준으로 다시 잰다.

    일일 추적은 아직 안 끝난 행만 보므로, d7·d60까지 찬 과거 행은 여기서 고친다.
    종가 기준 값은 덮어쓰기 전에 legacy_*로 떠 둔다(_SCENARIO_MEASURE_UPDATE).
    과거 행은 등장 순간 시세가 없어서 장중 등장분은 종가(basis='close')로 남는다 —
    장 전·마감 뒤 등장분만 실제로 바뀐다.

    티커 단위로 긴 구간을 한 번 받아 그 종목의 행을 한꺼번에 계산한다(backfill_scenario_mom5와 같은 이유).
    회당 max_tickers개 — 일일 작업에 걸어두면 며칠에 걸쳐 끝난다.
    """
    from db import get_db_conn, resolve_market as _rm
    from datetime import datetime, timedelta

    MAX_TRY = 3
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT ticker, MIN(captured_at) AS first_at, MAX(captured_at) AS last_at
               FROM scenario_stocks
               WHERE entry_basis IS NULL AND d3_return IS NOT NULL
                 AND COALESCE(rebase_attempts, 0) < ?
               GROUP BY ticker
               ORDER BY MAX(COALESCE(rebase_attempts, 0)) ASC, COUNT(*) DESC
               LIMIT ?""",
            (MAX_TRY, int(max_tickers)),
        )
        targets = [dict(r) for r in cur.fetchall()]
        bench = _make_bench_lookup()
        today = datetime.now().date()
        rebased, failed = 0, 0

        def _mark_failed(tk):
            cur.execute(
                """UPDATE scenario_stocks SET rebase_attempts = COALESCE(rebase_attempts, 0) + 1
                   WHERE ticker = ? AND entry_basis IS NULL""", (tk,))
            conn.commit()

        for t in targets:
            raw = str(t["ticker"]).strip()
            mkt = _rm(raw)
            if mkt == "unknown":
                _mark_failed(raw)
                failed += 1
                continue
            is_kr = (mkt == "kr")
            ticker = raw.zfill(6) if is_kr else raw.upper()
            try:
                start = (datetime.fromisoformat(str(t["first_at"])[:19]).date()
                         - timedelta(days=15)).strftime("%Y-%m-%d")
                end_d = min(datetime.fromisoformat(str(t["last_at"])[:19]).date()
                            + timedelta(days=95), today + timedelta(days=1))
                df = _fetch_scenario_bars(ticker, is_kr, start, end_d.strftime("%Y-%m-%d"))
                if df is None or df.empty:
                    _mark_failed(raw)
                    failed += 1
                    continue
                cur.execute(
                    """SELECT id, captured_at, quote_price, quote_ts FROM scenario_stocks
                       WHERE ticker = ? AND entry_basis IS NULL AND d3_return IS NOT NULL""",
                    (raw,))
                ups = []
                for r in [dict(x) for x in cur.fetchall()]:
                    m = _measure_scenario_row(df, r, mkt, bench)
                    if m is not None:
                        ups.append(m)
                if ups:
                    cur.executemany(_SCENARIO_MEASURE_UPDATE, ups)
                    conn.commit()
                    rebased += len(ups)
                else:
                    _mark_failed(raw)
                    failed += 1
            except Exception as e:
                failed += 1
                try:
                    _mark_failed(raw)
                except Exception:
                    pass
                print(f"[entry rebase] {ticker} 실패: {str(e)[:60]}")

        cur.execute(
            """SELECT COUNT(DISTINCT ticker) FROM scenario_stocks
               WHERE entry_basis IS NULL AND d3_return IS NOT NULL
                 AND COALESCE(rebase_attempts, 0) < ?""", (MAX_TRY,))
        left = cur.fetchone()[0]
        return {"ok": True, "rebased": rebased, "failed_tickers": failed,
                "tickers_left": left, "done": left == 0}
    finally:
        conn.close()


def backfill_scenario_mom5(max_tickers: int = 80) -> dict:
    """[v3.195.0] 과거 행의 `mom5_at_capture`(포착 직전 5거래일 수익률)를 소급해 채운다.

    [왜 별도 함수인가] 일일 추적 job은 '아직 안 끝난 행'만 훑으므로, 이미 d60까지 찬
    과거 행은 영원히 다시 보지 않는다. 그런데 V17(급등 후 편입을 제외할지)의 판정 대상은
    바로 그 끝난 행들이다.

    [왜 티커 단위인가] 행 단위로 받으면 같은 종목을 아홉 번 받는다(9,755행 / 1,048티커).
    티커마다 긴 구간 한 번만 받아 그 종목의 모든 행을 한꺼번에 계산한다.

    한 번에 max_tickers개만 처리하고 끝낸다 — 일일 작업에 걸어두면 며칠에 걸쳐 채워진다.
    (V17의 d20·d60 적재도 같은 방식으로 회당 600행씩 채웠다.)
    """
    from db import get_db_conn
    from datetime import datetime, timedelta
    import FinanceDataReader as fdr
    import yfinance as yf

    conn = get_db_conn()
    cur = conn.cursor()
    try:
        # ⚠️ 시도 횟수를 세지 않으면 이 함수는 진행하지 않는다. 실패한 티커가 매번 같은
        #    'n DESC' 상위에 다시 뽑혀 새 티커에 도달하지 못한다(실측: 14회 반복 중
        #    후반 10회가 같은 실패 티커만 재시도해 회당 4행씩 채웠다).
        #    3회 실패하면 접는다 — 상장폐지·비상장·FDR 미수록은 기다려도 안 나온다.
        MAX_TRY = 3
        cur.execute(
            """SELECT ticker, market, COUNT(*) AS n,
                      MIN(captured_at) AS first_at, MAX(captured_at) AS last_at,
                      MAX(COALESCE(mom5_attempts, 0)) AS tries
               FROM scenario_stocks
               WHERE mom5_at_capture IS NULL AND COALESCE(mom5_attempts, 0) < ?
               GROUP BY ticker, market
               ORDER BY tries ASC, n DESC
               LIMIT ?""",
            (MAX_TRY, int(max_tickers)),
        )
        targets = [dict(r) for r in cur.fetchall()]
        if not targets:
            cur.execute("""SELECT COUNT(*), COUNT(mom5_at_capture),
                                  SUM(CASE WHEN mom5_at_capture IS NULL
                                            AND COALESCE(mom5_attempts,0) >= ? THEN 1 ELSE 0 END)
                           FROM scenario_stocks""", (MAX_TRY,))
            tot, done, gave_up = cur.fetchone()[:3]
            return {"ok": True, "done": True, "filled": 0, "total": tot, "with_mom5": done,
                    "unavailable": gave_up or 0}

        def _mark_failed(tk):
            """조회 실패를 그 티커의 모든 행에 기록한다(다음 호출에서 뒤로 밀리도록)."""
            try:
                cur.execute(
                    """UPDATE scenario_stocks SET mom5_attempts = COALESCE(mom5_attempts, 0) + 1
                       WHERE ticker = ? AND mom5_at_capture IS NULL""", (tk,))
                conn.commit()
            except Exception:
                pass

        filled, failed = 0, 0
        for t in targets:
            raw = str(t["ticker"]).strip()
            is_us = (t.get("market") == "us") or any(c.isalpha() for c in raw)
            ticker = raw.upper() if is_us else raw.zfill(6)
            try:
                start = (datetime.fromisoformat(str(t["first_at"])[:19])
                         - timedelta(days=20)).strftime("%Y-%m-%d")
                end = (datetime.fromisoformat(str(t["last_at"])[:19])
                       + timedelta(days=3)).strftime("%Y-%m-%d")
                if is_us:
                    df = yf.download(ticker, start=start, end=end, progress=False, timeout=10)
                else:
                    df = fdr.DataReader(ticker, start, end)
                if df is None or df.empty:
                    failed += 1
                    _mark_failed(t["ticker"])
                    continue
                col = df["Close"]
                if hasattr(col, "columns"):   # yfinance 멀티인덱스 방어(NVDA에서 실측 실패)
                    col = col.iloc[:, 0]
                closes = [(d.date() if hasattr(d, "date") else d, float(v))
                          for d, v in col.dropna().items()]
                if len(closes) < 6:
                    failed += 1
                    _mark_failed(t["ticker"])
                    continue

                cur.execute(
                    """SELECT id, captured_at FROM scenario_stocks
                       WHERE ticker = ? AND mom5_at_capture IS NULL""",
                    (t["ticker"],),
                )
                rows = [dict(r) for r in cur.fetchall()]
                ups = []
                for r in rows:
                    try:
                        cap = datetime.fromisoformat(str(r["captured_at"])[:19]).date()
                    except Exception:
                        continue
                    base_i = None
                    for j, (d, _) in enumerate(closes):
                        if d <= cap:
                            base_i = j
                        else:
                            break
                    if base_i is None or base_i < 5:
                        continue
                    prev, now_px = closes[base_i - 5][1], closes[base_i][1]
                    if prev > 0:
                        ups.append((round((now_px - prev) / prev * 100, 2), r["id"]))
                if ups:
                    cur.executemany(
                        "UPDATE scenario_stocks SET mom5_at_capture = ? WHERE id = ?", ups)
                    conn.commit()
                    filled += len(ups)
                else:
                    # 봉은 받았는데 포착일 앞에 5봉이 없는 경우 — 기다려도 생기지 않는다.
                    _mark_failed(t["ticker"])
            except Exception as e:
                failed += 1
                _mark_failed(t["ticker"])
                print(f"[mom5 backfill] {ticker} 실패: {str(e)[:60]}")
                continue

        cur.execute("""SELECT COUNT(*), COUNT(mom5_at_capture),
                              SUM(CASE WHEN mom5_at_capture IS NULL
                                        AND COALESCE(mom5_attempts,0) >= ? THEN 1 ELSE 0 END)
                       FROM scenario_stocks""", (MAX_TRY,))
        tot, done, gave_up = cur.fetchone()[:3]
        cur.execute(
            "SELECT COUNT(DISTINCT ticker) FROM scenario_stocks "
            "WHERE mom5_at_capture IS NULL AND COALESCE(mom5_attempts,0) < ?", (MAX_TRY,))
        left = cur.fetchone()[0]
        return {"ok": True, "done": left == 0, "filled": filled, "failed": failed,
                "tickers_done": len(targets), "tickers_left": left,
                "unavailable": gave_up or 0,
                "total": tot, "with_mom5": done,
                "coverage_pct": round((done or 0) / tot * 100, 1) if tot else 0}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        conn.close()


# ── 패턴 스크리너 백테스트 ────────────────────────────────────────────────────

import threading as _bt_threading
_BACKTEST_LOCK = _bt_threading.Lock()   # 동시 실행 가드 (웹 워커 프로세스 내 공유)
_BT_IO_POOL = None                       # 자식 프로세스 안에서 쓰는 다운로드용 스레드풀


def _bt_io_pool():
    """백테스트 자식 프로세스 안에서 종목 다운로드에 쓰는 스레드풀(지연 생성)."""
    global _BT_IO_POOL
    if _BT_IO_POOL is None:
        from concurrent.futures import ThreadPoolExecutor
        _BT_IO_POOL = ThreadPoolExecutor(max_workers=3)
    return _BT_IO_POOL


def _bt_download(ticker: str, is_us: bool, start_date: str, end_date: str):
    import FinanceDataReader as fdr
    import yfinance as yf
    if is_us:
        return yf.download(ticker, start=start_date, end=end_date, progress=False, timeout=10)
    return fdr.DataReader(ticker, start_date, end_date)   # FDR은 자체 타임아웃이 없음 → 아래에서 감쌈


def _fetch_backtest_df(ticker, is_us, start_date, end_date, timeout_sec: int = 15):
    """[종목별 타임아웃] FDR/yfinance 다운로드를 timeout_sec로 감싼다.
    한 종목이 응답 안 해도 전체 백테스트가 막히지 않도록 스킵(None 반환)한다.
    (스레드는 강제 종료가 불가능하나, 자식 프로세스 전체 타임아웃이 최종 안전망)."""
    from concurrent.futures import TimeoutError as _FTimeout
    fut = _bt_io_pool().submit(_bt_download, ticker, is_us, start_date, end_date)
    try:
        return fut.result(timeout=timeout_sec)
    except _FTimeout:
        print(f"[backtest] {ticker} 다운로드 {timeout_sec}s 타임아웃 → 스킵")
        return None
    except Exception as e:
        print(f"[backtest] {ticker} 다운로드 실패: {e}")
        return None


def _backtest_worker(q):
    """별도 프로세스 진입점 — 결과(dict)를 Queue로 돌려준다."""
    try:
        q.put(_backtest_screener_picks_impl())
    except Exception as e:
        q.put({"error": f"백테스트 처리 오류: {e}"})


def backtest_screener_picks(timeout_sec: int = 600) -> dict:
    """[격리 실행] 무거운 백테스트를 별도 프로세스에서 돌려 웹 워커(이벤트 루프)를 절대 막지 않는다.
    + 동시 실행 가드(이미 돌면 즉시 반환) + 전체 타임아웃(초과 시 자식 강제 종료).
    호출부(스케줄러 동기호출 / 엔드포인트 to_thread)는 그대로 두고 내부만 격리한다."""
    if not _BACKTEST_LOCK.acquire(blocking=False):
        return {"error": "백테스트가 이미 실행 중입니다. 잠시 후 다시 시도하세요.", "running": True}
    try:
        import multiprocessing as mp
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        proc = ctx.Process(target=_backtest_worker, args=(q,), daemon=True)
        proc.start()
        proc.join(timeout_sec)
        if proc.is_alive():
            proc.terminate()
            proc.join(5)
            print(f"[backtest] 전체 타임아웃({timeout_sec}s) — 자식 프로세스 강제 종료")
            return {"error": f"백테스트 시간 초과({timeout_sec}s) — 중단했습니다.", "timeout": True}
        try:
            return q.get_nowait()
        except Exception:
            return {"error": "백테스트 결과를 받지 못했습니다."}
    except Exception as e:
        return {"error": f"백테스트 실행 오류: {e}"}
    finally:
        _BACKTEST_LOCK.release()


def _backtest_screener_picks_impl() -> dict:
    """screener_picks 테이블의 모든 추천 종목에 대해 +1/+3/+7일 가격을 조회해 사후 성과 통계를 만듭니다.
    국내(숫자 티커)는 FDR, 미국(알파벳 티커)은 yfinance 사용.
    ⚠️ 별도 프로세스에서 실행됨 — backtest_screener_picks()를 통해서만 호출할 것."""
    from db import get_db_conn, save_backtest_result, load_backtest_stats
    from datetime import datetime, timedelta
    import FinanceDataReader as fdr
    import yfinance as yf

    conn = get_db_conn()
    cursor = conn.cursor()
    cursor.execute(
        """SELECT picked_date, ticker, name, match_score, signal, COALESCE(market, 'kr') AS market
           FROM screener_picks
           ORDER BY picked_date ASC"""
    )
    picks = [dict(r) for r in cursor.fetchall()]
    conn.close()

    if not picks:
        return {"error": "추천 기록 없음. 패턴 스크리너를 먼저 실행하세요."}

    today = datetime.now().date()
    processed = 0
    skipped_too_recent = 0

    for pick in picks:
        try:
            picked = datetime.strptime(pick["picked_date"], "%Y-%m-%d").date()
        except Exception:
            continue

        # 최소 1일은 지나야 백테스트 가능
        if (today - picked).days < 1:
            skipped_too_recent += 1
            continue

        raw_ticker = str(pick["ticker"]).strip()
        # [v3.220.0] 시장은 픽에 적힌 값으로 — 국내도 'Q570082'(ETN)처럼 영문이 섞인 코드가 있다
        is_us = pick.get("market") == "us"
        ticker = raw_ticker.upper() if is_us else raw_ticker.zfill(6)

        try:
            # [v3.214.0] 종전 +10일(달력)은 주말 둘이면 7거래일째가 겨우 들어오고 연휴가 끼면 빠졌다
            # → d7이 403건 중 173건만 채워졌다. 16일이면 연휴 포함해도 7거래일을 넘는다.
            end_date = (picked + timedelta(days=16)).strftime("%Y-%m-%d")
            start_date = picked.strftime("%Y-%m-%d")
            df = _fetch_backtest_df(ticker, is_us, start_date, end_date)   # 종목별 타임아웃
            if df is None:
                continue
            if is_us and (df.empty or "Close" not in df.columns):
                continue
            if df.empty or len(df) < 2:
                continue

            entry_price = float(df["Close"].iloc[0])
            if entry_price <= 0:
                continue

            def _price_at(days_offset):
                if len(df) > days_offset:
                    return float(df["Close"].iloc[days_offset])
                return None

            d1 = _price_at(1)
            d3 = _price_at(3)
            d7 = _price_at(7)

            def _ret(p):
                return round((p - entry_price) / entry_price * 100, 2) if p else None

            save_backtest_result({
                "picked_date":  pick["picked_date"],
                "ticker":       ticker,
                "name":         pick.get("name", ticker),
                "match_score":  pick.get("match_score"),
                "signal":       pick.get("signal"),
                "market":       pick.get("market") or "kr",
                "entry_price":  entry_price,
                "d1_price":     d1,
                "d3_price":     d3,
                "d7_price":     d7,
                "d1_return":    _ret(d1),
                "d3_return":    _ret(d3),
                "d7_return":    _ret(d7),
            })
            processed += 1
        except Exception as e:
            print(f"[backtest] {ticker} 처리 실패: {e}")
            continue

    # INSERT OR REPLACE가 지수 수익률 칸을 비우므로 바로 다시 채운다 (v3.214.0)
    try:
        backfill_perf_benchmarks()
    except Exception as e:
        print(f"[backtest] 지수 보강 실패: {e}")
    stats = load_backtest_stats()
    stats["processed_now"] = processed
    stats["skipped_too_recent"] = skipped_too_recent
    return stats


# ── ③ 실시간 수급 이동 감지 ──────────────────────────────────────────────────

def detect_us_supply_rotation() -> dict:
    """미국 주식 수급 분석 — 즐겨찾기·보유 종목의 yfinance institutional/insider/volume 데이터 기반."""
    import yfinance as yf
    from db import get_db_conn

    # 사용자 보유 + 즐겨찾기 미국 종목 수집
    conn = get_db_conn()
    cursor = conn.cursor()
    tickers = set()
    try:
        for row in cursor.execute("SELECT ticker FROM portfolio").fetchall():
            t = str(row["ticker"]).strip()
            if t and any(c.isalpha() for c in t):
                tickers.add(t.upper())
        for row in cursor.execute("SELECT ticker FROM favorites").fetchall():
            t = str(row["ticker"]).strip()
            if t and any(c.isalpha() for c in t):
                tickers.add(t.upper())
    except Exception:
        pass
    conn.close()

    # 부족 시 메이저 미국 종목으로 보강
    fallback = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA",
                "AMD", "AVGO", "TSM", "PLTR", "COIN", "MSTR"]
    for t in fallback:
        if len(tickers) >= 15:
            break
        tickers.add(t)

    if not tickers:
        return {"error": "분석할 미국 종목 없음 (포트폴리오·즐겨찾기에 미국 종목 추가 필요)"}

    # yfinance로 종목별 데이터 수집 (병렬화)
    from concurrent.futures import ThreadPoolExecutor, as_completed
    def _fetch(t):
        try:
            tk = yf.Ticker(t)
            info = tk.info or {}
            hist = tk.history(period="10d")
            recent_vol = float(hist["Volume"].iloc[-1]) if not hist.empty else 0
            avg_vol = float(hist["Volume"].iloc[-6:-1].mean()) if len(hist) >= 6 else recent_vol
            vol_ratio = round(recent_vol / avg_vol, 2) if avg_vol > 0 else 1.0
            price = float(hist["Close"].iloc[-1]) if not hist.empty else 0
            prev = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else price
            chg_pct = round((price - prev) / prev * 100, 2) if prev > 0 else 0
            return {
                "ticker": t,
                "name": info.get("shortName") or info.get("longName") or t,
                "price": price,
                "change_pct": chg_pct,
                "vol_ratio": vol_ratio,
                "institutional_pct": round(float(info.get("heldPercentInstitutions") or 0) * 100, 1),
                "insider_pct": round(float(info.get("heldPercentInsiders") or 0) * 100, 1),
                "float_short_pct": round(float(info.get("shortPercentOfFloat") or 0) * 100, 2),
                "sector": info.get("sector", ""),
            }
        except Exception as e:
            return {"ticker": t, "error": str(e)[:80]}

    results = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for fut in as_completed([ex.submit(_fetch, t) for t in tickers]):
            r = fut.result()
            if r and "error" not in r:
                results.append(r)

    # 거래량 급증 (vol_ratio > 1.5) 종목 우선 정렬
    results.sort(key=lambda r: (-r["vol_ratio"], -abs(r["change_pct"])))
    top = results[:12]

    def _fmt(items):
        return "\n".join(
            f"- {s['name']}({s['ticker']}): 등락 {s['change_pct']:+.2f}% / 거래량 {s['vol_ratio']}배 / "
            f"기관 보유 {s['institutional_pct']}% / 내부자 {s['insider_pct']}% / 공매도 {s['float_short_pct']}% / {s['sector']}"
            for s in items
        ) or "(데이터 없음)"

    prompt = f"""당신은 미국 주식 수급 분석 전문가입니다. 절대로 한자를 사용하지 마세요.
아래는 분석 대상 미국 종목의 실시간 가격 변화 + 거래량 비율 + 기관/내부자 보유 비율 + 공매도 비중입니다.

=== 분석 대상 (거래량 급증 순) ===
{_fmt(top)}

다음 5가지를 분석해주세요:

1. **기관 진입 의심 종목** — 기관 보유 비중이 높으면서(>60%) 거래량 급증(>1.5배) + 양봉 → 기관 추가 매수 신호
2. **공매도 압박 종목** — 공매도 비중 높고(>10%) 거래량 급증 → Short Squeeze 가능성
3. **내부자 매수 신호** — 내부자 보유 비중이 의미 있는 수준(>3%)이면서 거래량 동반 → CEO/임원 매수 가능성
4. **세력 이동 시나리오** — 어느 섹터/테마에서 다른 곳으로 자금이 옮겨가는지
5. **주의 종목** — 가짜 수급(거래량만 폭증, 기관 보유 낮음) 또는 펀더멘털 미반영 종목

실전 투자자가 바로 활용할 수 있게 구체적으로 답해주세요."""

    try:
        response = _call_llm(prompt, use_search=False, temperature=0.5, timeout_sec=90)
        raw = response.text if hasattr(response, "text") and response.text else str(response)
        narrative = _strip_hanja(raw)
    except Exception as e:
        narrative = f"AI 분석 오류: {str(e)}"

    return {
        "narrative": narrative,
        "stocks": top,
        "analyzed_count": len(results),
    }


def detect_realtime_supply_rotation() -> dict:
    """오늘의 거래량·등락률 + 외국인·기관 수급 데이터로 실시간 수급 이동을 분석합니다."""
    import requests as req_lib

    BASE = "http://127.0.0.1:8000"
    headers = {"ngrok-skip-browser-warning": "69420"}

    def _safe_get(url):
        try:
            r = req_lib.get(url, timeout=10, headers=headers)
            return r.json() if r.ok else []
        except Exception:
            return []

    vol_up  = _safe_get(f"{BASE}/api/kr/volume-ranking?market=ALL")
    chg_up  = _safe_get(f"{BASE}/api/kr/change-ranking?market=ALL&direction=up")
    chg_dn  = _safe_get(f"{BASE}/api/kr/change-ranking?market=ALL&direction=down")
    sectors = _safe_get(f"{BASE}/api/kr/hot-sectors")

    # 외국인·기관 순매수/순매도 TOP 10 (KOSPI/KOSDAQ 각각)
    try:
        from data_kr import get_kr_frgn_inst_rank
        kospi_buy   = get_kr_frgn_inst_rank("J", top_n=10, sort="buy")  or []
        kospi_sell  = get_kr_frgn_inst_rank("J", top_n=10, sort="sell") or []
        kosdaq_buy  = get_kr_frgn_inst_rank("Q", top_n=10, sort="buy")  or []
        kosdaq_sell = get_kr_frgn_inst_rank("Q", top_n=10, sort="sell") or []
    except Exception as e:
        print(f"[supply rotation] 외국인/기관 데이터 실패: {e}")
        kospi_buy = kospi_sell = kosdaq_buy = kosdaq_sell = []

    def _fmt(items, key_name, key_val, n=12):
        lines = []
        for s in items[:n]:
            name = s.get("종목명") or s.get("name","?")
            code = s.get("종목코드") or s.get("code","")
            val  = s.get(key_val, "")
            lines.append(f"- {name}({code}): {key_name} {val}")
        return "\n".join(lines) if lines else "(없음)"

    vol_text    = _fmt(vol_up,  "거래량", "거래량")
    chg_up_text = _fmt(chg_up, "등락률", "등락률")
    chg_dn_text = _fmt(chg_dn, "등락률", "등락률")

    def _fmt_inst(items, n=8):
        lines = []
        for s in items[:n]:
            name = s.get("종목명","?")
            code = s.get("종목코드","")
            frgn = s.get("외국인순매수", 0)
            orgn = s.get("기관순매수", 0)
            total = frgn + orgn
            sign = "+" if total >= 0 else ""
            lines.append(f"- {name}({code}): 외인 {frgn:,}주 / 기관 {orgn:,}주 / 합계 {sign}{total:,}주")
        return "\n".join(lines) if lines else "(데이터 없음)"

    kospi_buy_text   = _fmt_inst(kospi_buy)
    kospi_sell_text  = _fmt_inst(kospi_sell)
    kosdaq_buy_text  = _fmt_inst(kosdaq_buy)
    kosdaq_sell_text = _fmt_inst(kosdaq_sell)

    sector_list = sectors.get("sectors", []) if isinstance(sectors, dict) else []
    hot_text = "\n".join(
        f"- {s.get('sector','?')}: 핫스코어 {s.get('hot_score','?')}"
        for s in sorted(sector_list, key=lambda x: x.get("hot_score",0), reverse=True)[:8]
    ) if sector_list else "(없음)"

    prompt = f"""당신은 주식 수급 분석 전문가입니다. 절대로 한자를 사용하지 마세요.
오늘의 실시간 시장 데이터와 뉴스를 분석해 수급 이동 흐름을 파악해주세요.
**특히 외국인·기관 순매수/순매도 데이터를 핵심 신호로 활용하세요. 단순 거래량만으로는 단타 개인 자금일 수 있지만, 외인·기관 매수가 동반되면 진짜 주포 진입 신호입니다.**

=== 오늘 거래량 상위 종목 ===
{vol_text}

=== 등락률 상위 (상승) ===
{chg_up_text}

=== 등락률 상위 (하락/소화) ===
{chg_dn_text}

=== [핵심] 외국인·기관 순매수 TOP (KOSPI) ===
{kospi_buy_text}

=== [핵심] 외국인·기관 순매도 TOP (KOSPI) ===
{kospi_sell_text}

=== [핵심] 외국인·기관 순매수 TOP (KOSDAQ) ===
{kosdaq_buy_text}

=== [핵심] 외국인·기관 순매도 TOP (KOSDAQ) ===
{kosdaq_sell_text}

=== 섹터 핫스코어 ===
{hot_text}

위 데이터와 오늘의 뉴스·이슈를 종합하여 다음 5가지를 분석해주세요:

1. **주포 진입 종목/섹터** — 외인·기관 순매수 TOP 중 진짜 자금 유입 신호가 강한 곳 (단순 거래량 급증 vs 외인·기관 동반 매수 구분)
2. **주포 이탈 종목/섹터** — 외인·기관 순매도 TOP 중 자금 빠지는 곳 (개인 매수만 남은 위험 신호)
3. **수급 이동 시나리오** — 어느 종목/섹터에서 어디로 외인·기관 자금이 옮겨가고 있는지
4. **가짜 수급 vs 진짜 수급** — 거래량은 폭증했지만 외인·기관은 빠지는 종목 (단타 개미 집중) 경고
5. **개인투자자 대응 전략** — 위 수급 흐름에서 개인이 취해야 할 구체적 행동(추종/관망/회피)

실전 투자자가 즉시 활용할 수 있는 구체적인 분석을 해주세요."""

    try:
        response = _call_llm(prompt, use_search=False, temperature=0.5, timeout_sec=90)
        raw = response.text if hasattr(response, "text") and response.text else str(response)
        narrative = _strip_hanja(raw)
    except Exception as e:
        narrative = f"AI 분석 오류: {str(e)}"

    return {
        "narrative":       narrative,
        "vol_ranking":     vol_up[:12],
        "chg_up":          chg_up[:10],
        "chg_dn":          chg_dn[:10],
        "frgn_inst": {
            "kospi_buy":   kospi_buy[:8],
            "kospi_sell":  kospi_sell[:8],
            "kosdaq_buy":  kosdaq_buy[:8],
            "kosdaq_sell": kosdaq_sell[:8],
        },
    }

