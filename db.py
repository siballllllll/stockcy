import os
import json as _json
import gspread
import st_compat as st
import pandas as pd
import sqlite3
import threading
from datetime import datetime, timedelta


def _fix_curl_ca_bundle():
    """curl(curl_cffi/yfinance)이 한글 경로('스톡시') 안의 CA 인증서를 못 읽는 문제 우회.
    증상: US 시세 전부 SSLError(curl error 77) → 'possibly delisted' 오판(NVDA·TSLA까지 실패).
    해결: certifi 인증서를 ASCII 경로(~/.cacert.pem)로 복사 후 CURL_CA_BUNDLE로 지정.
    db.py는 모든 모듈이 import하므로 프로세스 전역에 1회 적용된다."""
    if os.environ.get("CURL_CA_BUNDLE"):
        return
    try:
        import certifi, shutil
        src = certifi.where()
        if src.isascii():   # 인증서 경로에 비ASCII가 없으면 문제 없음
            return
        dst = os.path.join(os.path.expanduser("~"), ".cacert.pem")
        if not dst.isascii():
            return
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copyfile(src, dst)
        os.environ["CURL_CA_BUNDLE"] = dst
        os.environ["SSL_CERT_FILE"] = dst
    except Exception:
        pass   # 실패해도 기존 동작 유지 (best-effort)


_fix_curl_ca_bundle()

# 구글 스프레드시트 API 호출 429 초과 방지용 메모리 캐시 및 TTL(60초) 정의
_GSHEET_CACHE = {}
_GSHEET_CACHE_TTL = timedelta(seconds=60)

# 클라우드(영구 디스크) 배포 시 DB_PATH 환경변수로 위치 지정 가능.
# 미지정(로컬)이면 기존과 동일하게 프로젝트 루트의 db.sqlite3 사용.
DB_PATH = os.environ.get("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "db.sqlite3")
_US_FDR_SECTOR_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_csv", "us_fdr_sector_cache.json")

def _pad_kr_ticker(ticker: str) -> str:
    """숫자로만 이루어진 국내 종목 코드는 무조건 6자리 제로패딩. 미국 주식은 대문자 반환."""
    t = str(ticker).strip()
    if t.isdigit():
        return t.zfill(6)
    return t.upper()


# ── Turso 원격 백업 복원 가드 (best-effort, 실패해도 로컬DB로 정상 동작) ──────────
# 첫 DB 연결 직전 1회만 실행: 로컬 DB가 비어있고 Turso 백업이 있으면 복원한다.
# 모든 DB 접근이 get_db_conn()을 거치므로 어떤 코드보다 먼저 복원이 보장된다.
import db_sync as _db_sync
_restore_lock = threading.Lock()
_restore_done = False


def _ensure_restored_once():
    global _restore_done
    if _restore_done:
        return
    with _restore_lock:
        if _restore_done:
            return
        try:
            if _db_sync.enabled():
                need_restore = (not os.path.exists(DB_PATH)) or os.path.getsize(DB_PATH) == 0
                if need_restore:
                    _db_sync.restore_to(DB_PATH)
                # 백업 데몬 1회 기동(주기적 백업)
                _db_sync.start_backup_loop(DB_PATH)
        except Exception as e:
            print(f"[turso] 복원 가드 오류(무시): {e}")
        finally:
            _restore_done = True


def get_db_conn():
    _ensure_restored_once()
    # [v3.155.0] busy timeout 15초.
    # v3.153.0에서 10초 → 30초로 올렸다가 되돌린다. 프론트의 fetch 타임아웃이 30초라
    # (frontend/lib/api.ts req), DB에서 30초를 기다리면 응답 전에 브라우저가 요청을 끊어
    # "AbortError: signal is aborted without reason"으로 보인다 — 실제로 즐겨찾기 추가가
    # 그렇게 실패했다. 락을 오래 쥐던 원인(섀도우 사이클이 네트워크 대기 중에 쓰기
    # 트랜잭션을 물고 있던 것)은 v3.155.0에서 건건이 커밋하도록 고쳤으므로, 여기서는
    # 프론트 예산 안쪽(15초)에서 끝내고 실패는 정직하게 오류로 드러내는 편이 낫다.
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    # WAL 모드: write가 진행 중에도 read가 블로킹되지 않음
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

def init_local_db():
    conn = get_db_conn()
    cursor = conn.cursor()
    
    # 1. favorites
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS favorites (
            owner TEXT,
            ticker TEXT,
            name TEXT,
            market_type TEXT,
            added_time TEXT,
            memo TEXT,
            sector TEXT,
            PRIMARY KEY (owner, ticker)
        )
    """)
    
    # 2. portfolio
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS portfolio (
            owner TEXT,
            ticker TEXT,
            name TEXT,
            quantity REAL,
            buy_price REAL,
            rating TEXT,
            updated_time TEXT,
            buy_reason TEXT,
            PRIMARY KEY (owner, ticker)
        )
    """)
    
    # 3. ai_portfolio
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_portfolio (
            ticker TEXT PRIMARY KEY,
            name TEXT,
            quantity REAL,
            buy_price REAL,
            rating TEXT,
            updated_time TEXT
        )
    """)
    
    # 4. trade_history
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trade_history (
            owner TEXT,
            sell_date TEXT,
            ticker TEXT,
            name TEXT,
            quantity REAL,
            buy_price REAL,
            sell_price REAL,
            profit REAL,
            profit_pct REAL,
            result TEXT,
            learning_point TEXT,
            buy_reason TEXT,
            PRIMARY KEY (owner, sell_date, ticker)
        )
    """)
    
    # 5. virtual_balances
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS virtual_balances (
            owner TEXT PRIMARY KEY,
            balance REAL,
            updated_time TEXT
        )
    """)
    
    # 6. ai_recommendations
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_recommendations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            logged_time TEXT,
            rec_type TEXT,
            ticker TEXT,
            name TEXT,
            rating TEXT,
            buy_target TEXT,
            sell_target TEXT,
            stop_loss TEXT
        )
    """)
    
    # 7. ai_scan_logs
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_scan_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_time TEXT,
            ticker TEXT,
            name TEXT,
            price REAL,
            position TEXT,
            action TEXT,
            confidence INTEGER,
            reason TEXT
        )
    """)
    
    # 8. price_alerts
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS price_alerts (
            owner TEXT,
            market TEXT,
            ticker TEXT,
            name TEXT,
            alert_type TEXT,
            target_price REAL,
            updated_time TEXT,
            status TEXT,
            PRIMARY KEY (owner, ticker, alert_type)
        )
    """)
    
    # 9. trade_analysis
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS trade_analysis (
            key_name TEXT PRIMARY KEY,
            analysis_json TEXT
        )
    """)
    
    # 10. telegram_config
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS telegram_config (
            key TEXT PRIMARY KEY,
            token TEXT,
            chat_id TEXT
        )
    """)

    # 11. ai_cache
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ai_cache (
            cache_key TEXT PRIMARY KEY,
            saved_time TEXT,
            expire_time TEXT,
            data_json TEXT
        )
    """)

    # 12. analysis_history
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS analysis_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            analysis_time TEXT,
            market TEXT,
            ticker TEXT,
            name TEXT,
            current_price TEXT,
            buy_target TEXT,
            sell_target TEXT,
            stop_loss TEXT,
            rating TEXT,
            long_term_rating TEXT,
            short_term_view_pct TEXT,
            analysis_json TEXT
        )
    """)

    # 13. exchange_rates
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS exchange_rates (
            date_str TEXT PRIMARY KEY,
            rate REAL,
            updated_time TEXT
        )
    """)

    # 14. pattern_profile — 내 거래 기록에서 학습한 성공 패턴 프로파일
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pattern_profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            profile_json TEXT,
            trade_count INTEGER,
            updated_time TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS screener_picks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            picked_date TEXT,
            ticker TEXT,
            name TEXT,
            match_score REAL,
            signal TEXT,
            rsi REAL,
            vol_ratio REAL,
            pos_52w REAL,
            ma_aligned INTEGER DEFAULT 0,
            price REAL
        )
    """)

    # [v3.174.0] AI 타점 포착 결과 적재. 예전에는 SSE로 화면에 흘려보내기만 하고 저장하지
    # 않아, 돈을 들여 만든 픽이 새로고침 한 번에 사라졌고 교차검증 엔진으로도 쓸 수 없었다.
    # 같은 날 같은 종목을 다시 잡으면 무시한다(UNIQUE) — 하루에 여러 번 돌려도 1회로 센다.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS realtime_picks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            picked_date TEXT,
            picked_at TEXT,
            ticker TEXT,
            name TEXT,
            market TEXT,
            rank INTEGER,
            pattern TEXT,
            theme TEXT,
            urgency TEXT,
            horizon TEXT,
            price REAL,
            entry REAL,
            target REAL,
            stop REAL,
            from_search INTEGER DEFAULT 0,
            price_warning TEXT,
            UNIQUE(picked_date, ticker)
        )
    """)

    # [v3.173.0] 교차검증 픽의 사후 성과 원장. 화면은 "겹칠수록 승률이 높다"고 단언해 왔지만
    # 그 주장은 한 번도 측정된 적이 없었다. 여기에 픽과 **대조군**(패턴스크리너 단독)을 같이
    # 쌓아 d1/d3/d7을 비교한다. 겹친 쪽이 더 낫지 않으면 이 탭의 전제가 틀린 것이다.
    # event_date = 교차검증 성립일(score>=2) 또는 최초 포착일(대조군). 종목당 1회만 기록한다.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS confluence_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_date TEXT,
            ticker TEXT,
            name TEXT,
            market TEXT,
            score INTEGER,
            strength REAL,
            engines TEXT,
            rec_price REAL,
            logged_at TEXT,
            base_price REAL,
            d1_return REAL,
            d3_return REAL,
            d7_return REAL,
            outcome_checked_at TEXT,
            UNIQUE(ticker, event_date)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pattern_profile_v2 (
            source TEXT PRIMARY KEY,
            profile_json TEXT,
            trade_count INTEGER,
            updated_time TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_daily_issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_date TEXT,
            title TEXT,
            theme TEXT,
            sentiment TEXT,
            related_tickers TEXT,
            summary TEXT,
            created_at TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_scenarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scenario_date TEXT,
            keyword TEXT,
            scenario_json TEXT,
            created_at TEXT,
            UNIQUE(scenario_date, keyword)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS agent_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            decided_at TEXT,
            ticker TEXT,
            name TEXT,
            market TEXT,
            action TEXT,
            confidence INTEGER,
            entry_price REAL,
            rsi REAL,
            ma_aligned INTEGER,
            pos_52w REAL,
            vol_ratio REAL,
            reason TEXT,
            outcome_return REAL,
            outcome_checked_at TEXT,
            is_realized INTEGER DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS scenario_stocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scenario_keyword TEXT,
            scenario_title TEXT,
            ticker TEXT,
            name TEXT,
            market TEXT DEFAULT 'kr',
            role TEXT,
            horizon TEXT,
            captured_at TEXT,
            captured_price REAL,
            d1_price REAL,
            d3_price REAL,
            d7_price REAL,
            d1_return REAL,
            d3_return REAL,
            d7_return REAL,
            updated_at TEXT
        )
    """)

    # 외국인·기관 수급 일일 스냅샷 (세력 자금 흐름 추적용)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS frgn_inst_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_date TEXT,
            market TEXT,          -- J=KOSPI, Q=KOSDAQ
            ticker TEXT,
            name TEXT,
            frgn_ntby INTEGER,    -- 외국인 순매수 수량
            orgn_ntby INTEGER,    -- 기관 순매수 수량
            combined INTEGER,     -- 외국인+기관 합산 (세력 강도)
            created_at TEXT,
            UNIQUE(snapshot_date, market, ticker)
        )
    """)

    # 섹터별 외국인·기관 수급 일일 집계 (섹터 자금 로테이션 추적용)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sector_flow_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_date TEXT,
            sector TEXT,
            frgn_sum INTEGER,     -- 섹터 내 외국인 순매수 합
            orgn_sum INTEGER,     -- 섹터 내 기관 순매수 합
            combined_sum INTEGER, -- 외국인+기관 합산 (섹터 세력 강도)
            stock_count INTEGER,
            created_at TEXT,
            UNIQUE(snapshot_date, sector)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS screener_backtest_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            picked_date TEXT,
            ticker TEXT,
            name TEXT,
            match_score REAL,
            signal TEXT,
            entry_price REAL,
            d1_price REAL,
            d3_price REAL,
            d7_price REAL,
            d1_return REAL,
            d3_return REAL,
            d7_return REAL,
            computed_at TEXT,
            UNIQUE(picked_date, ticker)
        )
    """)

    # ev_ebitda_snapshots (밸류에이션 EV/EBITDA 일별 스냅 — 자체 5년 밴드 누적용)
    # 종목 조회 시 그날 값을 1줄씩 적재 → 시간이 쌓이면 밴드(하단/중간/상단) 계산 가능
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ev_ebitda_snapshots (
            ticker TEXT,
            snap_date TEXT,
            ev_ebitda REAL,
            PRIMARY KEY (ticker, snap_date)
        )
    """)

    # custom_scenarios (유저별 커스텀 이슈 시나리오 — 서버 영속, 브라우저 localStorage 대체)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS custom_scenarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner TEXT NOT NULL,
            keyword TEXT,
            title TEXT,
            payload TEXT,
            searched_at TEXT,
            created_time TEXT
        )
    """)

    # recent_searches (유저별 최근 검색어 — 서버 영속)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS recent_searches (
            owner TEXT NOT NULL,
            keyword TEXT NOT NULL,
            searched_time TEXT,
            PRIMARY KEY (owner, keyword)
        )
    """)

    # 28. daily_market_log — 시장 인사이트·시나리오 해설을 날짜별로 누적 보관(덮어쓰기 대신 역사 기록)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS daily_market_log (
            log_date TEXT,            -- YYYY-MM-DD
            kind TEXT,                -- 'commentary' | 'scenarios'
            title TEXT,
            data_json TEXT,
            created_at TEXT,
            UNIQUE(log_date, kind)
        )
    """)

    # 30. ml_training_samples — 자체 ML 학습용 통합 샘플(모든 엔진 추천을 피처+결과로 누적)
    #     추천 시점엔 종목만 기록 → 매일 새벽 추적 job이 과거 데이터로 판단시점 지표+d1/d3/d7+라벨 채움.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS ml_training_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,              -- 'pattern' | 'scenario' | 'ai_rec'
            ticker TEXT,
            name TEXT,
            market TEXT,
            decided_at TEXT,          -- YYYY-MM-DD (추천일)
            entry_price REAL,
            rsi REAL, ma_aligned INTEGER, pos_52w REAL, vol_ratio REAL,
            d1_return REAL, d3_return REAL, d7_return REAL, d20_return REAL,
            label INTEGER,            -- 1 상승 / 0 하락 (d7 기준, 하위호환)
            outcome_checked_at TEXT,
            UNIQUE(source, ticker, decided_at)
        )
    """)

    # 29. portfolio_snapshots — 보유 종목 일별 스냅샷(특정일 보유 상태 복원용)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS portfolio_snapshots (
            snapshot_date TEXT,
            owner TEXT,
            ticker TEXT,
            name TEXT,
            quantity REAL,
            buy_price REAL,
            price REAL,
            eval_pct REAL,
            created_at TEXT,
            UNIQUE(snapshot_date, owner, ticker)
        )
    """)

    # 30. catalyst_verdicts — 촉매 강도 판정 이력 (v3.149.0)
    # [왜] 판정 결과는 ai_cache(cat_str_*)에 TTL 12시간으로만 남는데, load_ai_cache는
    # 만료된 키를 '읽는 순간 삭제'한다. 그래서 어제 무엇을 판정했고 뭐라 나왔는지가
    # 하루 만에 증발한다 — 실제로 9/4에 매수한 CEG·NVDA·INTC의 판정 기록이 이미 없다.
    # V10(섀도우 G/H)은 "같은 모멘텀인데 촉매가 갈랐는가"를 보는 검증이라, 판정했지만
    # 사지 않은 종목(= 대조군)이 분모다. 그 분모가 사라지면 검증 자체가 불가능해진다.
    # 캐시와 별개로 영구 기록한다(비용 0 — 이미 부른 판정을 한 줄 더 적을 뿐).
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS catalyst_verdicts (
            verdict_date TEXT,        -- YYYY-MM-DD (판정일)
            ticker TEXT,
            name TEXT,
            market TEXT,              -- '국내' | '미국'
            mom_5 REAL,               -- 판정 시점 5일 모멘텀 % (모멘텀 게이트 통과분만 판정됨)
            found INTEGER,            -- 검색으로 실제 확인됐는지 (0이면 판정 실패·근거 없음)
            strength TEXT,            -- 강/중/약/없음
            catalyst TEXT,
            catalyst_type TEXT,
            theme TEXT,
            source TEXT,              -- 'shadow_gh' | 'agent_daytrade'
            bought_by TEXT,           -- 실제 매수까지 간 주체(콤마 구분). 빈 값 = 대조군
            created_at TEXT,
            UNIQUE(verdict_date, ticker)
        )
    """)

    # 컬럼 마이그레이션 — 이미 존재하면 무시
    for migration in [
        # AI추천 사후 성과 추적(적중률) — logged_time 기준 d1/d3/d7 수익률
        "ALTER TABLE ai_recommendations ADD COLUMN rec_price REAL",       # 추적 job이 채우는 기준가(추천일 종가)
        "ALTER TABLE ai_recommendations ADD COLUMN d1_return REAL",
        "ALTER TABLE ai_recommendations ADD COLUMN d3_return REAL",
        "ALTER TABLE ai_recommendations ADD COLUMN d7_return REAL",
        "ALTER TABLE ai_recommendations ADD COLUMN outcome_checked_at TEXT",
        # [v3.140.0] 종목분석 이력의 사후 성과 추적.
        # 이력 테이블이 둘로 갈라져 정확히 엇갈려 있었다 — ai_recommendations에는 추적 기계가
        # 있는데 0행(POST /api/ai-log를 부르는 프론트 코드가 없음), analysis_history에는
        # 데이터가 들어오는데 결과 컬럼이 없어 적중률을 영원히 낼 수 없는 상태였다.
        # 데이터가 실제로 쌓이는 analysis_history 쪽에 추적을 붙인다.
        "ALTER TABLE analysis_history ADD COLUMN base_price REAL",   # 분석일 종가(기준가)
        "ALTER TABLE analysis_history ADD COLUMN d1_return REAL",
        "ALTER TABLE analysis_history ADD COLUMN d3_return REAL",
        "ALTER TABLE analysis_history ADD COLUMN d7_return REAL",
        "ALTER TABLE analysis_history ADD COLUMN outcome_checked_at TEXT",
        # [v3.191.0] 추매(분할 진입) 기록. buy_price는 평단이 되므로, 첫 진입가와
        # 회차를 따로 남겨야 "1회차가 나았나 2회차가 나았나"를 사후에 잴 수 있다.
        # 이게 없으면 또 근거 없이 규칙을 정하게 된다(V15의 교훈).
        "ALTER TABLE portfolio ADD COLUMN add_count INTEGER DEFAULT 0",
        "ALTER TABLE portfolio ADD COLUMN first_buy_price REAL",
        "ALTER TABLE portfolio ADD COLUMN add_log TEXT",
        # [v3.236.0] 섀도우 T(학습형 트레이더) 추적 익절용 — 산 뒤 본 최고가.
        "ALTER TABLE portfolio ADD COLUMN peak_price REAL",
        "ALTER TABLE trade_history ADD COLUMN add_count INTEGER DEFAULT 0",
        "ALTER TABLE trade_history ADD COLUMN first_buy_price REAL",
        "ALTER TABLE trade_history ADD COLUMN add_log TEXT",
        "ALTER TABLE portfolio ADD COLUMN trade_source TEXT DEFAULT '개인'",
        "ALTER TABLE portfolio ADD COLUMN trade_type TEXT DEFAULT '실매매'",
        "ALTER TABLE trade_history ADD COLUMN trade_source TEXT DEFAULT '개인'",
        "ALTER TABLE trade_history ADD COLUMN trade_type TEXT DEFAULT '실매매'",
        "ALTER TABLE trade_history ADD COLUMN buy_date TEXT DEFAULT ''",
        "ALTER TABLE trade_history ADD COLUMN screener_matched INTEGER DEFAULT 0",
        "ALTER TABLE screener_picks ADD COLUMN market TEXT DEFAULT 'kr'",
        "ALTER TABLE screener_picks ADD COLUMN price REAL",  # 추천 당시가(교차검증용)
        "ALTER TABLE screener_picks ADD COLUMN hsh_label TEXT",  # 하승훈式 시그널 라벨(교차검증 표시용)
        "ALTER TABLE realtime_picks ADD COLUMN price_warning TEXT",  # _sanity_check_picks 경고(타점이 현재가와 어긋남)
        # [v3.190.0] 포착 시점의 당일 5분봉 상태. 이걸 남겨야 나중에
        # "당일 패턴점수가 높은 픽이 실제로 이겼나"를 측정할 수 있다 —
        # 안 남기면 기준을 또 근거 없이 정하게 된다(V15의 교훈).
        "ALTER TABLE realtime_picks ADD COLUMN intraday_score INTEGER",
        "ALTER TABLE realtime_picks ADD COLUMN intraday_label TEXT",
        "ALTER TABLE realtime_picks ADD COLUMN day_low REAL",
        "ALTER TABLE realtime_picks ADD COLUMN day_high REAL",
        "ALTER TABLE realtime_picks ADD COLUMN vwap REAL",
        "ALTER TABLE ml_training_samples ADD COLUMN d20_return REAL",  # 중장기(약 1개월) 라벨용
        "ALTER TABLE ml_training_samples ADD COLUMN pred_d3 REAL",   # 추천 시점 ML 예측확률(%) — 사후검증용
        "ALTER TABLE ml_training_samples ADD COLUMN pred_d7 REAL",
        "ALTER TABLE ml_training_samples ADD COLUMN pred_d20 REAL",
        "ALTER TABLE screener_backtest_results ADD COLUMN market TEXT DEFAULT 'kr'",
        "ALTER TABLE scenario_stocks ADD COLUMN horizon TEXT",
        # [v3.192.0] 같은 구간 시장 수익률(벤치마크). 종목과 **동일한 거래일 오프셋**으로
        # 잰다 — 국내는 KOSPI, 미국은 S&P500.
        # [왜] 승률을 0% 기준으로 재면 "시장이 빠져서 진 것"과 "종목을 잘못 골라서 진 것"이
        # 섞인다. 실측(2026-09-23): 현행 37.2% vs 시장 대비 46.8% — 9.6%p가 시장 탓이었다.
        # 집계 함수(_aggregate_scenario_stats)는 네트워크 호출 0이 전제라, 기준선은
        # 네트워크를 이미 쓰는 추적기가 채워 둔다.
        "ALTER TABLE scenario_stocks ADD COLUMN bench_d1_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN bench_d3_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN bench_d7_return REAL",
        # [v3.193.0] 장기 창. d7(7거래일)만으로는 "급등 직후 7일"밖에 못 본다 —
        # 급등이 대세 상승의 초입이었는지는 구조적으로 관측 불가였다.
        # 사용자 지적: "+10%여도 앞으로의 모멘트가 텐베거일 수 있다".
        # 실제로 d7 기준으로는 급등 구간이 명백히 나쁘지만(초과 -3.68%p), 그건
        # 7거래일에 대한 답이지 대세 상승 여부에 대한 답이 아니다. 그래서 잘라내기
        # 전에 먼저 잰다.
        "ALTER TABLE scenario_stocks ADD COLUMN d20_price REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN d60_price REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN d20_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN d60_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN bench_d20_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN bench_d60_return REAL",
        # [확률 보정 v3.134.0] 이 종목을 낳은 시나리오의 확률/분기를 함께 남긴다.
        # 이게 없어서 "73% 시나리오가 실제로 73% 맞았는지"를 단 한 번도 검증할 수 없었다
        # (제목 조인 시도 6,576건 중 매칭 0건 — agent_scenarios는 최근 20건만 보존).
        "ALTER TABLE scenario_stocks ADD COLUMN probability_pct INTEGER",
        "ALTER TABLE scenario_stocks ADD COLUMN scenario_label TEXT",
        # [테마 이름표 v3.194.0] 이슈를 재사용 가능한 식별자로 접는다.
        # scenario_keyword는 AI가 매번 새로 쓴 자유문장이라 6,816종 중 4,407종이 1회성이었고,
        # 40건 이상 쌓인 키워드가 0개였다 — "이 흐름은 전에도 봤다"를 누적할 축이 없었던 것.
        # theme_id = theme_taxonomy.classify_theme() 결과, sector = 종목 섹터(이슈가 미분류여도
        # 남는 축). 둘 다 규칙 기반이라 과금 0원이고 소급 적용이 가능하다.
        "ALTER TABLE scenario_stocks ADD COLUMN theme_id TEXT",
        "ALTER TABLE scenario_stocks ADD COLUMN sector TEXT",
        # [뒷북 진단 v3.195.0] 포착 직전 5거래일 수익률(%). V17('급등 후 편입을 제외할지')의
        # 판정에 이 값이 필요한데 DB에 없어서 매번 네트워크로 다시 재고 있었다.
        # 추적 job이 이미 포착일 전후 봉을 받으므로 여기서 같이 계산하면 추가 비용이 0이다.
        "ALTER TABLE scenario_stocks ADD COLUMN mom5_at_capture REAL",
        # 조회 시도 횟수 — 상장폐지·비상장·FDR 미수록 종목을 영원히 재시도하지 않기 위함.
        # (실측: 미적재 927티커 중 상당수가 AI가 지어낸 '미상장'·'비상장'·'000000' 같은 값이다)
        "ALTER TABLE scenario_stocks ADD COLUMN mom5_attempts INTEGER DEFAULT 0",
        # 사후 가격 추적 시도 횟수 — 조회가 원리적으로 불가능한 행(비상장 자리표시자,
        # 해외 OTC/독일 상장 ADR 등)을 매일 다시 두드리지 않기 위함.
        "ALTER TABLE scenario_stocks ADD COLUMN track_attempts INTEGER DEFAULT 0",
        # [진입 기준가 v3.203.0] 종전에는 '등장일 종가'에 샀다고 쳤다 — 등장 순간 실제로
        # 살 수 있던 가격이 아니다(장중 등장은 등장 뒤 오른 만큼 비싸게, 마감 뒤 등장은
        # 등장 전에 정해진 가격으로 산 셈). quote_price = 저장 순간 시세(토스),
        # entry_basis = 실제로 쓴 진입가의 종류(quote/open/next_open/close).
        "ALTER TABLE scenario_stocks ADD COLUMN quote_price REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN quote_at TEXT",
        # 그 시세의 마지막 체결 시각(토스 timestamp). 프리·애프터마켓에 받은 값이
        # 실제 넥스트레이드 체결가인지, 전날 종가가 남은 것인지 가른다.
        "ALTER TABLE scenario_stocks ADD COLUMN quote_ts TEXT",
        "ALTER TABLE scenario_stocks ADD COLUMN entry_basis TEXT",
        "ALTER TABLE scenario_stocks ADD COLUMN rebase_attempts INTEGER DEFAULT 0",
        # 종가 기준 시절 값 — 재계산 때 덮어쓰기 직전에 한 번 떠 둔다(전후 비교용).
        "ALTER TABLE scenario_stocks ADD COLUMN legacy_d7_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN legacy_bench_d7_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN legacy_d20_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN legacy_bench_d20_return REAL",
        "ALTER TABLE scenario_stocks ADD COLUMN legacy_mom5 REAL",
        # [실측 적중률 v3.212.0] 이 종목을 낳은 시나리오의 시장 방향(강세/약세/혼조).
        # 10-27 분해: AI 확률은 적중과 무관했고, 갈린 축은 방향이었다 — 강세 시나리오 수혜주
        # d7 39% vs 약세 시나리오 수혜주 57%. A/B 라벨은 순서일 뿐이라 방향을 따로 남긴다.
        "ALTER TABLE scenario_stocks ADD COLUMN market_direction TEXT",
        # [v3.214.0] 스크리너·에이전트도 시나리오처럼 '시장 대비'로 채점하려고 같은 기간 지수 수익률을 남긴다.
        "ALTER TABLE screener_backtest_results ADD COLUMN bench_d1_return REAL",
        "ALTER TABLE screener_backtest_results ADD COLUMN bench_d3_return REAL",
        "ALTER TABLE screener_backtest_results ADD COLUMN bench_d7_return REAL",
        "ALTER TABLE trade_history ADD COLUMN bench_return REAL",
        "ALTER TABLE portfolio ADD COLUMN buy_reason TEXT DEFAULT ''",
        "ALTER TABLE trade_history ADD COLUMN buy_reason TEXT DEFAULT ''",
        "ALTER TABLE agent_decisions ADD COLUMN is_realized INTEGER DEFAULT 0",
        "ALTER TABLE favorites ADD COLUMN memo TEXT DEFAULT ''",
        "ALTER TABLE favorites ADD COLUMN sector TEXT DEFAULT ''",
    ]:
        try:
            cursor.execute(migration)
        except Exception:
            pass

    # 기존 데이터 티커 6자리 제로패딩 정규화 (숫자 종목코드만)
    for fix_sql in [
        """UPDATE trade_history
           SET ticker = substr('000000', 1, 6 - length(trim(ticker))) || trim(ticker)
           WHERE trim(ticker) NOT GLOB '*[^0-9]*' AND length(trim(ticker)) < 6""",
        """UPDATE portfolio
           SET ticker = substr('000000', 1, 6 - length(trim(ticker))) || trim(ticker)
           WHERE trim(ticker) NOT GLOB '*[^0-9]*' AND length(trim(ticker)) < 6""",
    ]:
        try:
            cursor.execute(fix_sql)
        except Exception:
            pass

    conn.commit()
    conn.close()

def seed_sync_from_gsheet():
    """로컬 데이터베이스가 비어있고 구글 시트 접근이 가능할 때 구글 시트 데이터를 로컬로 마이그레이션합니다."""
    def run_sync():
        try:
            conn = get_db_conn()
            cursor = conn.cursor()
            
            # 동기화가 필요한 테이블이 하나라도 비어있는지 체크
            cursor.execute("SELECT COUNT(*) FROM favorites")
            fav_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM portfolio")
            port_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM trade_history")
            trade_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM virtual_balances")
            bal_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM ai_portfolio")
            ai_port_count = cursor.fetchone()[0]
            
            if fav_count > 0 and port_count > 0 and trade_count > 0 and bal_count > 0 and ai_port_count > 0:
                conn.close()
                return

            # 스프레드시트 단 한번만 호출
            sh, _ = _get_spreadsheet()
            if not sh:
                conn.close()
                return
            
            # 1. 즐겨찾기 동기화
            if fav_count == 0:
                try:
                    ws = sh.worksheet("즐겨찾기")
                    records = safe_get_all_records(ws)
                    for r in records:
                        cursor.execute(
                            "INSERT OR IGNORE INTO favorites (ticker, name, market_type, added_time) VALUES (?, ?, ?, ?)",
                            (str(r.get("티커", "")), str(r.get("종목명", "")), str(r.get("시장", "")), str(r.get("추가시간", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))))
                        )
                except Exception:
                    pass
                        
            # 2. 현재포트폴리오 동기화
            if port_count == 0:
                try:
                    ws = sh.worksheet("현재포트폴리오")
                    records = safe_get_all_records(ws)
                    for r in records:
                        cursor.execute(
                            "INSERT OR IGNORE INTO portfolio (owner, ticker, name, quantity, buy_price, rating, updated_time) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (str(r.get("소유자", "USER")).upper(), str(r.get("티커", "")), str(r.get("종목명", "")),
                             float(r.get("수량", 0) or 0), float(r.get("매수가($)", 0) or 0), str(r.get("등급", "-")), str(r.get("저장시간", "")))
                        )
                except Exception:
                    pass

            # 3. 거래내역 동기화
            if trade_count == 0:
                try:
                    ws = sh.worksheet("거래내역")
                    records = safe_get_all_records(ws)
                    for r in records:
                        cursor.execute(
                            "INSERT OR IGNORE INTO trade_history (owner, sell_date, ticker, name, quantity, buy_price, sell_price, profit, profit_pct, result, learning_point) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (str(r.get("소유자", "USER")).upper(), str(r.get("매도시간", "")), str(r.get("티커", "")), str(r.get("종목명", "")),
                             float(r.get("수량", 0) or 0), float(r.get("매수가($)", 0) or 0), float(r.get("매도가($)", 0) or 0),
                             float(r.get("수익금($)", 0) or 0), float(r.get("수익률(%)", 0) or 0), str(r.get("결과", "")), str(r.get("학습포인트", "")))
                        )
                except Exception:
                    pass

            # 4. 모의계좌 잔고 동기화
            if bal_count == 0:
                try:
                    ws = sh.worksheet("모의투자계좌")
                    records = safe_get_all_records(ws)
                    for r in records:
                        cursor.execute(
                            "INSERT OR IGNORE INTO virtual_balances (owner, balance, updated_time) VALUES (?, ?, ?)",
                            (str(r.get("소유자", "")).upper(), float(r.get("잔고(₩)", 10000000)), str(r.get("최근업데이트", "")))
                        )
                except Exception:
                    pass

            # 5. AI추천포트폴리오 동기화
            if ai_port_count == 0:
                try:
                    ws = sh.worksheet("AI추천포트폴리오")
                    records = safe_get_all_records(ws)
                    for r in records:
                        cursor.execute(
                            "INSERT OR IGNORE INTO ai_portfolio (ticker, name, quantity, buy_price, rating, updated_time) VALUES (?, ?, ?, ?, ?, ?)",
                            (str(r.get("티커", "")), str(r.get("종목명", "")), float(r.get("수량", 0) or 0), float(r.get("매수가($)", 0) or 0),
                             str(r.get("등급", "-")), str(r.get("저장시간", "")))
                        )
                except Exception:
                    pass

            conn.commit()
            conn.close()
        except Exception as e:
            print(f"Seed sync failed: {e}")

    threading.Thread(target=run_sync, daemon=True).start()

def safe_get_all_records(ws) -> list[dict]:
    """gspread의 ws.get_all_records()가 헤더 중복 예외 등으로 터지는 것을 방지하는 안전한 조회 헬퍼입니다."""
    try:
        return ws.get_all_records()
    except Exception as e:
        try:
            rows = ws.get_all_values()
            if not rows:
                return []
            headers = rows[0]
            seen = {}
            unique_headers = []
            for h in headers:
                h_str = str(h).strip()
                if not h_str:
                    h_str = "empty_column"
                if h_str in seen:
                    seen[h_str] += 1
                    unique_headers.append(f"{h_str}_{seen[h_str]}")
                else:
                    seen[h_str] = 0
                    unique_headers.append(h_str)

            records = []
            for r in rows[1:]:
                row_vals = r + [""] * (len(unique_headers) - len(r))
                row_vals = row_vals[:len(unique_headers)]
                records.append(dict(zip(unique_headers, row_vals)))
            return records
        except Exception as inner_e:
            print(f"Failed safe_get_all_records fallback: {inner_e}")
            return []

def run_background_backup(target_func, *args, **kwargs):
    """지정한 동기화용 백업 함수를 백그라운드 스레드에서 안정적으로 실행합니다."""
    def worker():
        try:
            target_func(*args, **kwargs)
        except Exception as e:
            print(f"Background backup failed for {target_func.__name__}: {e}")
    threading.Thread(target=worker, daemon=True).start()


def _rebuild_pattern_profile_bg():
    """거래 기록 변경 후 패턴 프로파일(전체/개인/리딩방)을 백그라운드에서 자동 재빌드합니다."""
    try:
        from ai_engine import build_pattern_profile
        build_pattern_profile('all')
        build_pattern_profile('personal')
        build_pattern_profile('leading')
        print("[pattern] 패턴 프로파일 자동 갱신 완료")
    except Exception as e:
        print(f"[pattern] 패턴 프로파일 자동 갱신 실패: {e}")

# 모듈 로드 시 데이터베이스 및 시드 설정 가동
init_local_db()
seed_sync_from_gsheet()

@st.cache_resource
def get_gsheet_client():
    """Google Sheets 클라이언트를 초기화하고 캐싱합니다."""
    try:
        creds_json = os.getenv("GSPREAD_CREDENTIALS", "")
        creds_dict = _json.loads(creds_json) if creds_json else {}

        if "private_key" in creds_dict:
            creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")

        gc = gspread.service_account_from_dict(creds_dict)
        return gc
    except Exception as e:
        return None

def _get_spreadsheet():
    gc = get_gsheet_client()
    if not gc:
        return None, "구글 시트 인증 실패. .env의 GSPREAD_CREDENTIALS 설정을 확인해주세요."
    try:
        # 환경변수에 spreadsheet_id가 있으면 직접 지정 (빠르고 안정적)
        sheet_id = os.getenv("GSPREAD_SPREADSHEET_ID", "")
        if sheet_id:
            return gc.open_by_key(sheet_id), "성공"
        # fallback: 공유된 첫 번째 시트 사용
        spreadsheets = gc.openall()
        if not spreadsheets:
            return None, "봇 계정에 공유된 스프레드시트가 없습니다. 구글 시트를 만들고 봇 이메일을 공유에 추가하거나, secrets에 spreadsheet_id를 추가해주세요."
        return spreadsheets[0], "성공"
    except Exception as e:
        return None, f"스프레드시트 접근 오류: {e}"

def _get_or_create_worksheet(sh, title, headers):
    try:
        ws = sh.worksheet(title)
        # 만약 탭은 존재하지만 내용이 완전히 비어있다면 헤더를 써줍니다
        first_row = ws.row_values(1)
        if not first_row:
            ws.update("A1", [headers])
        return ws
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=title, rows=1000, cols=20)
        ws.update("A1", [headers])
        return ws

def _gsheet_backup_portfolio(portfolio_list, current_prices_df=None, owner="USER"):
    """[구글 시트 백업 전용] 현재 포트폴리오 스냅샷을 '현재포트폴리오' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        headers = ["소유자", "저장시간", "티커", "종목명", "수량", "매수가($)", "현재가($)", "수익금($)", "수익률(%)", "등급"]
        ws = _get_or_create_worksheet(sh, "현재포트폴리오", headers)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # SQLite에서 모든 소유자 데이터를 읽어 전체 재구성 (구글 시트 read 제거)
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT owner, ticker, name, quantity, buy_price, rating FROM portfolio")
        all_rows = cursor.fetchall()
        conn.close()

        ws.clear()
        ws.append_row(headers)
        rows_to_add = []
        for r in all_rows:
            o = str(r["owner"]).upper()
            tk = str(r["ticker"])
            bp = float(r["buy_price"] or 0)
            qty = float(r["quantity"] or 0)
            cp = bp
            profit, profit_pct = 0.0, 0.0
            if o == owner.upper() and current_prices_df is not None and not current_prices_df.empty:
                if tk in current_prices_df["심볼"].values:
                    cp = current_prices_df[current_prices_df["심볼"] == tk].iloc[0]["현재가($)"]
                    invested = bp * qty
                    profit = (cp * qty) - invested
                    profit_pct = (profit / invested * 100) if invested > 0 else 0
            rows_to_add.append([o, now, tk, str(r["name"]), qty,
                                 round(bp, 2), round(cp, 2),
                                 round(profit, 2), round(profit_pct, 2), str(r["rating"] or "-")])
        if rows_to_add:
            ws.append_rows(rows_to_add)
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup portfolio to Google Sheets: {e}")
        return False, str(e)

def save_portfolio_to_gsheet(portfolio_list, current_prices_df=None, owner="USER"):
    """현재 포트폴리오 목록을 로컬 SQLite에 즉시 저장하고, 백그라운드 스레드로 구글 시트에 업데이트합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        
        # 기존 DB의 포트폴리오 종목별 최초 매수 시각(updated_time)·매수 근거 조회하여 백업
        existing_times = {}
        existing_reasons = {}
        cursor.execute("SELECT ticker, updated_time, buy_reason FROM portfolio WHERE UPPER(owner) = ?", (owner.upper(),))
        for r in cursor.fetchall():
            existing_times[str(r["ticker"])] = str(r["updated_time"])
            existing_reasons[str(r["ticker"])] = str(r["buy_reason"] or "")

        # 해당 owner의 기존 포트폴리오를 지우고 새로 채움
        cursor.execute("DELETE FROM portfolio WHERE UPPER(owner) = ?", (owner.upper(),))

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 같은 티커가 여러 번 들어오면(예: 추가매수) 평단가 가중평균·수량 합산으로 병합.
        # PK가 (owner, ticker)라 병합하지 않으면 INSERT OR REPLACE 로 마지막 항목이
        # 기존 보유분을 덮어써 평단/수량이 사라진다.
        merged = {}
        order = []
        for item in portfolio_list:
            tkey = _pad_kr_ticker(item["ticker"])
            q = float(item.get("quantity") or 0)
            p = float(item.get("buy_price") or 0)
            if tkey not in merged:
                m = dict(item)
                m["quantity"] = q
                m["buy_price"] = p
                merged[tkey] = m
                order.append(tkey)
            else:
                m = merged[tkey]
                tot_q = m["quantity"] + q
                m["buy_price"] = ((m["buy_price"] * m["quantity"]) + (p * q)) / tot_q if tot_q > 0 else p
                m["quantity"] = tot_q
                # 매수 근거 누적(새 항목에 근거가 있으면 줄바꿈으로 덧붙임)
                r_new = item.get("buy_reason")
                if r_new:
                    r_old = str(m.get("buy_reason") or "").strip()
                    m["buy_reason"] = (r_old + "\n" + str(r_new).strip()).strip() if r_old else str(r_new).strip()

        for tkey in order:
            item = merged[tkey]
            ticker = tkey
            buy_time = item.get("buy_date") or item.get("updated_time") or existing_times.get(ticker) or now
            # 매수 근거: 들어온 값 우선, 없으면 기존 값 보존
            buy_reason = item.get("buy_reason")
            if buy_reason is None:
                buy_reason = existing_reasons.get(ticker, "")

            cursor.execute(
                "INSERT OR REPLACE INTO portfolio (owner, ticker, name, quantity, buy_price, rating, updated_time, trade_source, trade_type, buy_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (owner.upper(), ticker, str(item.get("name", item["ticker"])), float(item["quantity"]), float(item["buy_price"]), str(item.get("rating", "-")), buy_time,
                 str(item.get("trade_source", "개인")), str(item.get("trade_type", "실매매")), str(buy_reason or ""))
            )
        conn.commit()
        conn.close()
        
        # 구글 시트에 비동기 백업 구동
        run_background_backup(_gsheet_backup_portfolio, portfolio_list, current_prices_df, owner)
        
        return True, f"로컬 데이터베이스 및 구글 시트 백업 요청 완료! ({len(portfolio_list)}개 종목)"
    except Exception as e:
        return False, f"로컬 저장 오류: {e}"

def load_portfolio_from_gsheet(owner="USER"):
    """로컬 SQLite에서 포트폴리오 목록을 불러옵니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ticker, name, buy_price, quantity, updated_time as buy_date, rating, owner, trade_source, trade_type, buy_reason FROM portfolio WHERE UPPER(owner) = ?",
            (owner.upper(),)
        )
        rows = cursor.fetchall()
        conn.close()

        portfolio_list = []
        for r in rows:
            ticker = str(r["ticker"])
            if ticker.isdigit() and len(ticker) < 6:
                ticker = ticker.zfill(6)
            portfolio_list.append({
                "ticker": ticker,
                "name": str(r["name"]),
                "buy_price": float(r["buy_price"] or 0),
                "quantity": float(r["quantity"] or 0),
                "buy_date": str(r["buy_date"] or ""),
                "rating": str(r["rating"] or "-"),
                "owner": str(r["owner"]).upper(),
                "trade_source": str(r["trade_source"] or "개인"),
                "trade_type": str(r["trade_type"] or "실매매"),
                "buy_reason": str(r["buy_reason"] or ""),
            })
        return portfolio_list
    except Exception as e:
        print(f"Error loading portfolio from SQLite: {e}")
        return []

def _gsheet_backup_ai_portfolio(portfolio_list):
    """[구글 시트 백업 전용] AI 자동 추천 종목 목록을 'AI추천포트폴리오' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        headers = ["저장시간", "티커", "종목명", "수량", "매수가($)", "등급"]
        ws = _get_or_create_worksheet(sh, "AI추천포트폴리오", headers)
        ws.clear()
        ws.append_row(headers)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for item in portfolio_list:
            ws.append_row([
                now,
                item["ticker"],
                item.get("name", item["ticker"]),
                item.get("quantity", 0),
                round(float(item.get("buy_price", 0)), 2),
                item.get("rating", "-"),
            ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup AI portfolio to Google Sheets: {e}")
        return False, str(e)

def save_ai_portfolio_to_gsheet(portfolio_list):
    """AI 자동 추천 종목 목록을 로컬 SQLite에 즉시 저장하고, 백그라운드 스레드로 구글 시트에 백업합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ai_portfolio")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for item in portfolio_list:
            cursor.execute(
                "INSERT OR REPLACE INTO ai_portfolio (ticker, name, quantity, buy_price, rating, updated_time) VALUES (?, ?, ?, ?, ?, ?)",
                (str(item["ticker"]), str(item.get("name", item["ticker"])), float(item.get("quantity", 0)), float(item.get("buy_price", 0)), str(item.get("rating", "-")), now)
            )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_ai_portfolio, portfolio_list)
        return True, f"AI 추천 포트폴리오 {len(portfolio_list)}개 저장 및 백업 요청 완료!"
    except Exception as e:
        return False, f"로컬 저장 오류: {e}"

def load_ai_portfolio_from_gsheet():
    """로컬 SQLite에서 AI 자동 추천 포트폴리오 목록을 불러옵니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT ticker, name, buy_price, quantity, updated_time as buy_date, rating FROM ai_portfolio")
        rows = cursor.fetchall()
        conn.close()
        
        result = []
        for r in rows:
            ticker = str(r["ticker"])
            if ticker.isdigit() and len(ticker) < 6:
                ticker = ticker.zfill(6)
            result.append({
                "ticker":    ticker,
                "name":      str(r["name"]),
                "buy_price": float(r["buy_price"] or 0),
                "quantity":  int(r["quantity"] or 0),
                "buy_date":  str(r["buy_date"] or ""),
                "rating":    str(r["rating"] or "-"),
            })
        return result
    except Exception as e:
        print(f"Error loading AI portfolio from SQLite: {e}")
        return []

def _gsheet_backup_save_trade(trade, owner="USER"):
    """[구글 시트 백업 전용] 완료된 거래 1건을 '거래내역' 탭에 기록합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        headers = ["소유자", "매도시간", "티커", "종목명", "수량", "매수가($)", "매도가($)", "수익금($)", "수익률(%)", "결과", "학습포인트"]
        ws = _get_or_create_worksheet(sh, "거래내역", headers)
        ws.append_row([
            owner.upper(),
            trade.get("sell_date", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            trade.get("ticker", ""),
            trade.get("name", ""),
            trade.get("quantity", 0),
            round(float(trade.get("buy_price", 0)), 2),
            round(float(trade.get("sell_price", 0)), 2),
            round(float(trade.get("profit", 0)), 2),
            round(float(trade.get("profit_pct", 0)), 2),
            trade.get("result", ""),
            trade.get("learning_point", "")
        ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup trade record to Google Sheets: {e}")
        return False, str(e)

def save_trade_record(trade, owner="USER"):
    """완료된 거래 1건을 로컬 SQLite에 즉시 저장하고, 백그라운드로 구글 시트에 업데이트합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        
        sell_date = trade.get("sell_date") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        buy_date  = trade.get("buy_date") or ""
        ticker    = _pad_kr_ticker(trade.get("ticker", ""))
        cursor.execute(
            "INSERT OR REPLACE INTO trade_history (owner, sell_date, ticker, name, quantity, buy_price, sell_price, profit, profit_pct, result, learning_point, trade_source, trade_type, buy_date, buy_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (owner.upper(), sell_date, ticker, str(trade.get("name", "")),
             float(trade.get("quantity", 0)), float(trade.get("buy_price", 0)), float(trade.get("sell_price", 0)),
             float(trade.get("profit", 0)), float(trade.get("profit_pct", 0)), str(trade.get("result", "")), str(trade.get("learning_point", "")),
             str(trade.get("trade_source", "개인")), str(trade.get("trade_type", "실매매")), buy_date, str(trade.get("buy_reason", "")))
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_save_trade, trade, owner)
        run_background_backup(_rebuild_pattern_profile_bg)
        return True, "거래 내역이 로컬 DB에 기록되었으며 백업을 요청했습니다."
    except Exception as e:
        return False, f"로컬 기록 오류: {e}"

def _gsheet_backup_delete_trade(ticker, sell_date):
    """[구글 시트 백업 전용] '거래내역' 탭에서 ticker + sell_date가 일치하는 행을 삭제합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        ws = sh.worksheet("거래내역")
        rows = ws.get_all_values()
        for i in range(len(rows) - 1, 0, -1):
            row = rows[i]
            if len(row) >= 3 and str(row[1]).strip() == str(sell_date).strip() and str(row[2]).strip() == str(ticker).strip():
                ws.delete_rows(i + 1)
                return True, "구글 시트에서 삭제 완료"
        return False, "구글 시트에서 행을 찾지 못함"
    except Exception as e:
        print(f"Failed to delete trade from Google Sheets: {e}")
        return False, str(e)

def delete_trade_from_gsheet(ticker: str, sell_date: str, owner=None):
    """로컬 SQLite에서 특정 거래 정보를 즉시 삭제하고, 백그라운드 스레드로 구글 시트에서 지웁니다.
    owner 가 주어지면 해당 소유자의 행만 삭제(멀티유저 격리)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        sql = "DELETE FROM trade_history WHERE TRIM(sell_date) = TRIM(?) AND TRIM(ticker) = TRIM(?)"
        params = [sell_date, ticker]
        if owner:
            sql += " AND UPPER(owner) = UPPER(?)"
            params.append(owner)
        cursor.execute(sql, params)
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_delete_trade, ticker, sell_date)
        run_background_backup(_rebuild_pattern_profile_bg)
        return True, "로컬 DB에서 삭제되었으며 구글 시트 삭제 요청을 보냈습니다."
    except Exception as e:
        return False, f"로컬 삭제 오류: {e}"

def _gsheet_backup_update_learning_point(ticker, sell_date, learning_point):
    """[구글 시트 백업 전용] '거래내역' 탭에서 특정 거래의 '학습포인트' 열을 업데이트합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        ws = sh.worksheet("거래내역")
        rows = ws.get_all_values()
        headers = rows[0]
        try:
            lp_col_idx = headers.index("학습포인트") + 1
            for i in range(len(rows) - 1, 0, -1):
                row = rows[i]
                if len(row) >= 3 and str(row[1]).strip() == str(sell_date).strip() and str(row[2]).strip() == str(ticker).strip():
                    ws.update_cell(i + 1, lp_col_idx, learning_point)
                    return True, "학습포인트 구글 시트 저장 완료"
        except ValueError:
            pass
        return False, "구글 시트에서 찾지 못함"
    except Exception as e:
        print(f"Failed to update learning point in Google Sheets: {e}")
        return False, str(e)

def update_trade_source_type(ticker: str, sell_date: str, trade_source: str, trade_type: str, owner=None):
    """로컬 SQLite에서 특정 거래의 출처/유형을 즉시 갱신하고, 백그라운드 스레드로 구글 시트에 동기화합니다.
    owner 가 주어지면 해당 소유자의 행만 갱신(멀티유저 격리)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        # 티커: 제로패딩 정규화 (DB에 '96770', 프론트에서 '096770' 올 수 있음)
        # sell_date: T/공백 구분자 혼재 정규화
        sql = """UPDATE trade_history
               SET trade_source = ?, trade_type = ?
               WHERE LTRIM(TRIM(ticker), '0') = LTRIM(TRIM(?), '0')
                 AND REPLACE(TRIM(sell_date), 'T', ' ') = REPLACE(TRIM(?), 'T', ' ')"""
        params = [trade_source, trade_type, ticker, sell_date]
        if owner:
            sql += " AND UPPER(owner) = UPPER(?)"
            params.append(owner)
        cursor.execute(sql, params)
        conn.commit()
        conn.close()
        run_background_backup(_gsheet_backup_update_trade_source_type, ticker, sell_date, trade_source, trade_type)
        run_background_backup(_rebuild_pattern_profile_bg)
        return True, "출처/유형 업데이트 완료!"
    except Exception as e:
        return False, f"로컬 업데이트 오류: {e}"


def update_trade_buy_date(ticker: str, sell_date: str, buy_date: str, owner=None):
    """거래내역의 매수 시각(buy_date)을 수정하고 패턴 프로파일을 재빌드합니다.
    (시세창에서 즉시 매수해 매수 시각이 누락/부정확한 경우 보정용). owner 주어지면 해당 소유자 행만."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        sql = """UPDATE trade_history
               SET buy_date = ?
               WHERE LTRIM(TRIM(ticker), '0') = LTRIM(TRIM(?), '0')
                 AND REPLACE(TRIM(sell_date), 'T', ' ') = REPLACE(TRIM(?), 'T', ' ')"""
        params = [buy_date, ticker, sell_date]
        if owner:
            sql += " AND UPPER(owner) = UPPER(?)"
            params.append(owner)
        cursor.execute(sql, params)
        n = cursor.rowcount
        conn.commit()
        conn.close()
        if n:
            run_background_backup(_gsheet_backup_update_trade_buy_date, ticker, sell_date, buy_date)
            run_background_backup(_rebuild_pattern_profile_bg)
            return True, "매수 시각 업데이트 완료!"
        return False, "해당 거래를 찾을 수 없습니다."
    except Exception as e:
        return False, f"로컬 업데이트 오류: {e}"


def _gsheet_backup_update_trade_buy_date(ticker, sell_date, buy_date):
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        ws = sh.worksheet("거래내역")
        rows = ws.get_all_values()
        headers = rows[0]
        col_idx = None
        for col_name in ("매수시간", "매수일", "buy_date"):
            if col_name in headers:
                col_idx = headers.index(col_name) + 1
                break
        if col_idx:
            for i in range(len(rows) - 1, 0, -1):
                row = rows[i]
                if len(row) >= 3 and str(row[1]).strip() == str(sell_date).strip() and str(row[2]).strip() == str(ticker).strip():
                    ws.update_cell(i + 1, col_idx, buy_date)
                    break
    except Exception:
        pass
    return True, "ok"


def update_trade_buy_reason(ticker: str, sell_date: str, buy_reason: str, owner=None):
    """거래내역의 매수 근거(리딩방이 왜 사라고 했는지 등)를 수정합니다. owner 주어지면 해당 소유자 행만."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        sql = """UPDATE trade_history
               SET buy_reason = ?
               WHERE LTRIM(TRIM(ticker), '0') = LTRIM(TRIM(?), '0')
                 AND REPLACE(TRIM(sell_date), 'T', ' ') = REPLACE(TRIM(?), 'T', ' ')"""
        params = [buy_reason, ticker, sell_date]
        if owner:
            sql += " AND UPPER(owner) = UPPER(?)"
            params.append(owner)
        cursor.execute(sql, params)
        n = cursor.rowcount
        conn.commit()
        conn.close()
        return (True, "매수 근거 업데이트 완료!") if n else (False, "해당 거래를 찾을 수 없습니다.")
    except Exception as e:
        return False, f"로컬 업데이트 오류: {e}"


def update_portfolio_buy_time(ticker: str, owner: str, buy_time: str):
    """보유종목(portfolio)의 매수 시각(updated_time)을 수정합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """UPDATE portfolio
               SET updated_time = ?
               WHERE LTRIM(TRIM(ticker), '0') = LTRIM(TRIM(?), '0')
                 AND UPPER(owner) = UPPER(?)""",
            (buy_time, ticker, owner)
        )
        n = cursor.rowcount
        conn.commit()
        conn.close()
        if n:
            return True, "보유종목 매수 시각 업데이트 완료!"
        return False, "해당 보유종목을 찾을 수 없습니다."
    except Exception as e:
        return False, f"로컬 업데이트 오류: {e}"

def _gsheet_backup_update_trade_source_type(ticker, sell_date, trade_source, trade_type):
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        ws = sh.worksheet("거래내역")
        rows = ws.get_all_values()
        headers = rows[0]
        for col_name, value in [("출처", trade_source), ("유형", trade_type)]:
            try:
                col_idx = headers.index(col_name) + 1
                for i in range(len(rows) - 1, 0, -1):
                    row = rows[i]
                    if len(row) >= 3 and str(row[1]).strip() == str(sell_date).strip() and str(row[2]).strip() == str(ticker).strip():
                        ws.update_cell(i + 1, col_idx, value)
                        break
            except ValueError:
                pass
        return True, "구글 시트 출처/유형 업데이트 완료"
    except Exception as e:
        print(f"Failed to update trade source/type in Google Sheets: {e}")
        return False, str(e)

def update_trade_learning_point(ticker: str, sell_date: str, learning_point: str, owner=None):
    """로컬 SQLite에서 특정 거래의 학습포인트를 즉시 갱신하고, 백그라운드 스레드로 구글 시트에 동기화합니다.
    owner 주어지면 해당 소유자 행만."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        sql = "UPDATE trade_history SET learning_point = ? WHERE TRIM(sell_date) = TRIM(?) AND TRIM(ticker) = TRIM(?)"
        params = [learning_point, sell_date, ticker]
        if owner:
            sql += " AND UPPER(owner) = UPPER(?)"
            params.append(owner)
        cursor.execute(sql, params)
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_update_learning_point, ticker, sell_date, learning_point)
        return True, "로컬 DB 학습포인트 업데이트 및 백업 완료!"
    except Exception as e:
        return False, f"로컬 업데이트 오류: {e}"

def load_trade_history_from_gsheet(owner="USER"):
    """로컬 SQLite에서 모든 거래 기록을 DataFrame으로 불러옵니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT owner as 소유자, sell_date as 매도시간, buy_date as 매수시간, ticker as 티커, name as 종목명, quantity as 수량, buy_price as `매수가($)`, sell_price as `매도가($)`, profit as `수익금($)`, profit_pct as `수익률(%)`, result as 결과, learning_point as 학습포인트, trade_source as 출처, trade_type as 유형, buy_reason as 매수사유 FROM trade_history WHERE UPPER(owner) = ?",
            (owner.upper(),)
        )
        rows = cursor.fetchall()
        conn.close()

        filtered = []
        for r in rows:
            row_dict = dict(r)
            row_dict["티커"] = _pad_kr_ticker(str(row_dict["티커"]))
            filtered.append(row_dict)
            
        return pd.DataFrame(filtered), "성공"
    except Exception as e:
        print(f"Error loading trade history from SQLite: {e}")
        return None, f"로컬 DB 오류: {e}"

# ── 모의투자 계좌 잔고 관리 ──
def load_virtual_balances():
    """로컬 SQLite에서 소유자별 현금 잔고를 불러옵니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT owner, balance FROM virtual_balances")
        rows = cursor.fetchall()
        conn.close()
        
        balances = {"USER": 10000000.0, "AI": 10000000.0, "AI_AGENT": 10000000.0}
        for r in rows:
            balances[str(r["owner"]).upper()] = float(r["balance"] or 10000000)
        return balances
    except Exception as e:
        print(f"Error loading virtual balances from SQLite: {e}")
        return {"USER": 10000000.0, "AI": 10000000.0, "AI_AGENT": 10000000.0}

def _gsheet_backup_save_balance(owner: str, balance: float):
    """[구글 시트 백업 전용] '모의투자계좌' 탭에 소유자의 현금 잔고를 저장합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False
    try:
        headers = ["소유자", "잔고(₩)", "최근업데이트"]
        ws = _get_or_create_worksheet(sh, "모의투자계좌", headers)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # read 없이 append (시트는 로그 형태 — SQLite가 정본)
        ws.append_row([owner.upper(), balance, now])
        return True
    except Exception as e:
        print(f"Failed to backup virtual balance to Google Sheets: {e}")
        return False

def save_virtual_balance(owner: str, balance: float):
    """로컬 SQLite에 현금 잔고를 저장하고, 백그라운드 스레드로 구글 시트에 업데이트합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT OR REPLACE INTO virtual_balances (owner, balance, updated_time) VALUES (?, ?, ?)",
            (owner.upper(), float(balance), now)
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_save_balance, owner, balance)
        return True
    except Exception as e:
        print(f"Error saving virtual balance: {e}")
        return False

def _gsheet_backup_log_recommendation(rec_type: str, ticker: str, name: str, rating: str,
                                     buy_target: str, sell_target: str, stop_loss: str):
    """[구글 시트 백업 전용] AI 추천 내역을 'AI추천로그' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        headers = ["기록시간", "유형", "티커", "종목명", "등급/추천", "매수가", "목표가", "손절가"]
        ws = _get_or_create_worksheet(sh, "AI추천로그", headers)
        ws.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            rec_type, ticker, name, rating,
            str(buy_target), str(sell_target), str(stop_loss)
        ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup AI recommendation log: {e}")
        return False, str(e)

def log_ai_recommendation(rec_type: str, ticker: str, name: str, rating: str,
                           buy_target: str, sell_target: str, stop_loss: str):
    """AI 추천 내역을 로컬 SQLite에 즉시 기록하고, 백그라운드 스레드로 구글 시트에 백업합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT INTO ai_recommendations (logged_time, rec_type, ticker, name, rating, buy_target, sell_target, stop_loss) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now, rec_type, ticker, name, rating, str(buy_target), str(sell_target), str(stop_loss))
        )
        conn.commit()
        conn.close()

        # 자체 ML 학습 샘플로도 기록 (비추천 등급은 제외 — 매수 관점만)
        if "비추천" not in str(rating or ""):
            try:
                _mkt = "us" if any(c.isalpha() for c in str(ticker)) else "kr"
                log_ml_sample("ai_rec", ticker, name, _mkt, None)
            except Exception:
                pass

        run_background_backup(_gsheet_backup_log_recommendation, rec_type, ticker, name, rating, buy_target, sell_target, stop_loss)
        return True, "AI 추천 로그가 기록되었습니다."
    except Exception as e:
        return False, f"로컬 기록 오류: {e}"


def _gsheet_backup_save_favorite(market_type: str, ticker: str, name: str):
    """[구글 시트 백업 전용] 종목을 '즐겨찾기' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False, msg
    try:
        headers = ["추가시간", "시장", "티커", "종목명"]
        ws = _get_or_create_worksheet(sh, "즐겨찾기", headers)
        # 중복 체크는 SQLite에서 완료됨 — 구글 시트 read 없이 바로 append
        ws.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            market_type, ticker, name
        ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup favorite: {e}")
        return False, str(e)

@st.cache_data(ttl=3600)
def _favorite_sector_lookup() -> dict:
    """ticker → 섹터명 역매핑 (KR 6자리 코드 + US 대문자 티커). 섹터맵 기반, 1시간 캐시."""
    lookup = {}
    try:
        for sec, subs in (load_sector_map() or {}).items():
            for _sub, items in (subs or {}).items():
                for it in (items or []):
                    code = str(it.get("code", "")).zfill(6)
                    if code:
                        lookup[code] = sec
    except Exception:
        pass
    try:
        for sec, subs in (load_us_sector_map() or {}).items():
            for _sub, items in (subs or {}).items():
                for it in (items or []):
                    tk = str(it.get("ticker", "")).upper()
                    if tk:
                        lookup[tk] = sec
    except Exception:
        pass
    return lookup


def _resolve_sector(ticker: str) -> str:
    """티커의 섹터를 역매핑으로 찾는다. 없으면 빈 문자열."""
    t = str(ticker).strip()
    lk = _favorite_sector_lookup()
    return lk.get(t.zfill(6) if t.isdigit() else t.upper(), "")


def save_favorite(market_type: str, ticker: str, name: str, memo: str = "", sector: str = "", owner: str = "admin"):
    """종목을 로컬 SQLite 즐겨찾기에 추가하고, 백그라운드로 구글 시트에 업데이트합니다. (유저별 격리)"""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()

        # 중복 체크 (소유자 기준)
        cursor.execute("SELECT COUNT(*) FROM favorites WHERE ticker = ? AND owner = ?", (ticker, owner))
        if cursor.fetchone()[0] > 0:
            conn.close()
            return True, "이미 즐겨찾기에 등록된 종목입니다."

        if not sector:
            sector = _resolve_sector(ticker)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT INTO favorites (owner, ticker, name, market_type, added_time, memo, sector) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (owner, ticker, name, market_type, now, memo or "", sector or "")
        )
        conn.commit()
        conn.close()

        run_background_backup(_gsheet_backup_save_favorite, market_type, ticker, name)
        return True, f"[{name}] 즐겨찾기에 추가되었습니다."
    except Exception as e:
        return False, f"로컬 저장 오류: {e}"


def update_favorite_memo(ticker: str, memo: str, owner: str = "admin"):
    """즐겨찾기 종목의 메모를 갱신한다. (유저별 격리)"""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("UPDATE favorites SET memo = ? WHERE ticker = ? AND owner = ?", (memo or "", ticker, owner))
        conn.commit()
        conn.close()
        return True, "메모가 저장되었습니다."
    except Exception as e:
        return False, f"메모 저장 오류: {e}"

def _gsheet_backup_remove_favorite(ticker: str):
    """[구글 시트 백업 전용] 종목을 '즐겨찾기' 탭에서 삭제합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False, msg
    try:
        ws = sh.worksheet("즐겨찾기")
        cells = ws.find(ticker)
        if cells:
            ws.delete_rows(cells.row)
            return True, "성공"
        return False, "찾을 수 없음"
    except Exception as e:
        print(f"Failed to delete favorite from Google Sheets: {e}")
        return False, str(e)

def remove_favorite(ticker: str, owner: str = "admin"):
    """로컬 SQLite 즐겨찾기에서 종목을 즉시 삭제하고, 백그라운드 스레드로 구글 시트에서 삭제합니다. (유저별 격리)"""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM favorites WHERE ticker = ? AND owner = ?", (ticker, owner))
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_remove_favorite, ticker)
        return True, "즐겨찾기에서 삭제되었습니다."
    except Exception as e:
        return False, f"로컬 삭제 오류: {e}"

def load_favorites(owner=None):
    """로컬 SQLite에서 즐겨찾기 목록을 불러옵니다. owner 주어지면 해당 소유자만(미지정 시 전체 — 에이전트/워처용)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        base = "SELECT added_time as 추가시간, market_type as 시장, ticker as 티커, name as 종목명, COALESCE(memo,'') as 메모, COALESCE(sector,'') as 섹터 FROM favorites"
        if owner:
            cursor.execute(base + " WHERE owner = ?", (owner,))
        else:
            cursor.execute(base)
        rows = cursor.fetchall()
        conn.close()

        records = []
        for r in rows:
            t = str(r["티커"])
            t_padded = t.zfill(6) if t.isdigit() and len(t) <= 6 else t
            sector = str(r["섹터"] or "") or _resolve_sector(t_padded)
            records.append({
                "추가시간": str(r["추가시간"]),
                "시장": str(r["시장"]),
                "티커": t_padded,
                "종목명": str(r["종목명"]),
                "메모": str(r["메모"] or ""),
                "섹터": sector,
            })
        return records, "성공"
    except Exception as e:
        print(f"Error loading favorites from SQLite: {e}")
        return [], f"로컬 DB 오류: {e}"


def is_favorite(ticker, owner: str = "admin"):
    """특정 종목이 (해당 소유자의) 즐겨찾기에 있는지 확인합니다."""
    favs, _ = load_favorites(owner)
    return any(str(f.get('티커', '')) == str(ticker) for f in favs)


# ── 커스텀 시나리오 (유저별 서버 영속) ──────────────────────────────────────────
def save_custom_scenario(owner: str, keyword: str, title: str, payload: dict,
                         searched_at: str = "", max_keep: int = 10):
    """유저의 커스텀 이슈 시나리오를 저장하고 최신 max_keep개만 유지한다.
    같은 keyword 재검색 시 기존 항목을 갱신(최신으로 끌어올림)한다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("DELETE FROM custom_scenarios WHERE owner = ? AND keyword = ?", (owner, keyword))
        cursor.execute(
            "INSERT INTO custom_scenarios (owner, keyword, title, payload, searched_at, created_time) VALUES (?, ?, ?, ?, ?, ?)",
            (owner, keyword, title or keyword, _json.dumps(payload, ensure_ascii=False), searched_at or now, now),
        )
        new_id = cursor.lastrowid
        # max_keep 초과분(오래된 것)부터 삭제
        cursor.execute(
            """DELETE FROM custom_scenarios WHERE owner = ? AND id NOT IN (
                   SELECT id FROM custom_scenarios WHERE owner = ? ORDER BY id DESC LIMIT ?
               )""",
            (owner, owner, max_keep),
        )
        conn.commit()
        conn.close()
        return True, new_id
    except Exception as e:
        return False, str(e)


def load_custom_scenarios(owner: str):
    """유저의 커스텀 시나리오 목록을 오래된→최신 순으로 반환(프론트 append 순서와 동일)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, keyword, title, payload, searched_at FROM custom_scenarios WHERE owner = ? ORDER BY id ASC",
            (owner,),
        )
        rows = cursor.fetchall()
        conn.close()
        out = []
        for r in rows:
            try:
                data = _json.loads(r["payload"]) if r["payload"] else {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                data = {}
            data["id"] = r["id"]
            data["keyword"] = r["keyword"]
            data["title"] = data.get("title") or r["title"] or r["keyword"]
            data["searchedAt"] = r["searched_at"]
            data["isCustom"] = True
            out.append(data)
        return out
    except Exception:
        return []


def delete_custom_scenario(owner: str, sid: int):
    """유저의 커스텀 시나리오 1건을 id로 삭제한다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM custom_scenarios WHERE owner = ? AND id = ?", (owner, sid))
        conn.commit()
        conn.close()
        return True, "삭제되었습니다."
    except Exception as e:
        return False, str(e)


# ── 최근 검색어 (유저별 서버 영속) ──────────────────────────────────────────────
def save_recent_search(owner: str, keyword: str, max_keep: int = 10):
    """최근 검색어 저장(중복 시 시간만 갱신) 후 최신 max_keep개만 유지."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT OR REPLACE INTO recent_searches (owner, keyword, searched_time) VALUES (?, ?, ?)",
            (owner, keyword, now),
        )
        cursor.execute(
            """DELETE FROM recent_searches WHERE owner = ? AND keyword NOT IN (
                   SELECT keyword FROM recent_searches WHERE owner = ? ORDER BY searched_time DESC LIMIT ?
               )""",
            (owner, owner, max_keep),
        )
        conn.commit()
        conn.close()
        return True, "저장되었습니다."
    except Exception as e:
        return False, str(e)


def load_recent_searches(owner: str, limit: int = 10):
    """유저의 최근 검색어를 최신순으로 반환."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT keyword FROM recent_searches WHERE owner = ? ORDER BY searched_time DESC LIMIT ?",
            (owner, limit),
        )
        rows = cursor.fetchall()
        conn.close()
        return [r["keyword"] for r in rows]
    except Exception:
        return []


def _gsheet_backup_log_agent_scan(ticker: str, name: str, current_price: float, position: str, action: str, confidence: int, reason: str):
    """[구글 시트 백업 전용] AI 자율매매 에이전트의 고민/스캔 이력을 'AI스캔로그' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False
    try:
        headers = ["스캔시간", "티커", "종목명", "현재가", "보유상태", "AI판단", "신뢰도(%)", "판단이유"]
        ws = _get_or_create_worksheet(sh, "AI스캔로그", headers)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ws.append_row([
            now, ticker, name, round(float(current_price), 2),
            position, action, int(confidence), reason
        ])
        
        # 최대 100건만 유지 (구글 시트 성능 최적화)
        rows = ws.get_all_values()
        if len(rows) > 105:
            ws.delete_rows(2, len(rows) - 101)
        return True
    except Exception as e:
        print(f"Failed to backup agent scan log: {e}")
        return False

def log_agent_scan(ticker: str, name: str, current_price: float, position: str, action: str, confidence: int, reason: str):
    """AI 자율매매 에이전트의 고민/스캔 이력을 로컬 SQLite에 즉시 저장하고, 백그라운드 스레드로 구글 시트에 백업합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT INTO ai_scan_logs (scan_time, ticker, name, price, position, action, confidence, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now, ticker, name, float(current_price), position, action, int(confidence), reason)
        )
        
        # 로컬도 최대 200건만 유지 (로컬 DB 파일 비대화 방지)
        cursor.execute("SELECT COUNT(*) FROM ai_scan_logs")
        count = cursor.fetchone()[0]
        if count > 210:
            cursor.execute("DELETE FROM ai_scan_logs WHERE id IN (SELECT id FROM ai_scan_logs ORDER BY id ASC LIMIT ?)", (count - 200,))
            
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_log_agent_scan, ticker, name, current_price, position, action, confidence, reason)
        return True, "성공"
    except Exception as e:
        print(f"Error logging agent scan: {e}")
        return False, f"스캔로그 저장 실패: {e}"

def load_agent_scan_logs_from_gsheet():
    """로컬 SQLite 'ai_scan_logs'에서 에이전트의 스캔 로그 목록을 불러옵니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT scan_time, ticker, name, price, position, action, confidence, reason FROM ai_scan_logs ORDER BY id DESC"
        )
        rows = cursor.fetchall()
        conn.close()
        
        scan_logs = []
        for r in rows:
            ticker = str(r["ticker"])
            if ticker.isdigit() and len(ticker) < 6:
                ticker = ticker.zfill(6)
            scan_logs.append({
                "scan_time": str(r["scan_time"]),
                "ticker": ticker,
                "name": str(r["name"]),
                "price": float(r["price"] or 0),
                "position": str(r["position"] or "NONE"),
                "action": str(r["action"] or "HOLD"),
                "confidence": int(r["confidence"] or 0),
                "reason": str(r["reason"] or "")
            })
        return scan_logs
    except Exception as e:
        print(f"Error loading agent scan logs from SQLite: {e}")
        return []


def _enrich_with_krx(raw_map: dict) -> dict:
    """FinanceDataReader(KRX)로 섹터 맵의 코드·suffix를 자동 보정."""
    try:
        from data_kr import get_kr_name_to_code_map
        name_map = get_kr_name_to_code_map()
    except Exception:
        name_map = {}
    if not name_map:
        return raw_map
    enriched: dict = {}
    for sector, subsectors in raw_map.items():
        enriched[sector] = {}
        for sub, stocks in subsectors.items():
            enriched_stocks = []
            for s in stocks:
                info = name_map.get(s["name"])
                enriched_stocks.append(
                    {"name": s["name"], "code": info["code"], "suffix": info["suffix"]}
                    if info else s.copy()
                )
            enriched[sector][sub] = enriched_stocks
    return enriched


@st.cache_data(ttl=300)
def load_sector_map() -> dict:
    """로컬 sectors_kr.py의 정적 맵을 메인 데이터소스로 사용하고 FDR 업종 데이터로 자동 보강합니다."""
    from sectors_kr import KR_SECTOR_MAP
    raw = KR_SECTOR_MAP

    # ── FDR 전종목 업종 자동 병합 ────────────────────────────────────────
    try:
        from data_kr import get_kr_fdr_sector_map
        fdr_map = get_kr_fdr_sector_map()
        if fdr_map:
            existing_codes: set = {
                s["code"]
                for subs in raw.values()
                for stocks in subs.values()
                for s in stocks
                if isinstance(s, dict) and s.get("code")
            }
            for sector, subs in fdr_map.items():
                for sub, stocks in subs.items():
                    new_stocks = [
                        s for s in stocks
                        if s.get("code") and s["code"] not in existing_codes
                    ]
                    if not new_stocks:
                        continue
                    if sector not in raw:
                        raw[sector] = {}
                    if sub not in raw[sector]:
                        raw[sector][sub] = []
                    raw[sector][sub].extend(new_stocks)
                    existing_codes.update(s["code"] for s in new_stocks)
    except Exception:
        pass

    # ── 키워드 자동 분류 (테마 섹터 보강) ────────────────────────────────
    try:
        from data_kr import get_kr_fdr_sector_map as _fdr_kr
        from sector_auto_classifier import enrich_sector_map_kr
        fdr_all_list: list = []
        fdr_raw = _fdr_kr()
        for _sec, _subs in fdr_raw.items():
            for _sub, _stks in _subs.items():
                for _s in _stks:
                    fdr_all_list.append({**_s, "industry": _sec})
        raw = enrich_sector_map_kr(raw, fdr_all_list)
    except Exception:
        pass

    # ── 상장폐지 종목 제거 — pykrx 현재 거래 종목 기준 필터링 ──────────────
    try:
        from pykrx import stock as _pykrx
        import datetime as _dt
        _today = _dt.date.today().strftime("%Y%m%d")
        _active: set = set()
        for _mkt in ["KOSPI", "KOSDAQ"]:
            try:
                _active.update(_pykrx.get_market_ticker_list(_today, market=_mkt))
            except Exception:
                pass
        if _active:
            for _sec in list(raw.keys()):
                for _sub in list(raw[_sec].keys()):
                    raw[_sec][_sub] = [s for s in raw[_sec][_sub] if s.get("code") in _active]
                    if not raw[_sec][_sub]:
                        del raw[_sec][_sub]
                if not raw[_sec]:
                    del raw[_sec]
    except Exception:
        pass

    return _enrich_with_krx(raw)


# FDR Industry(한국어) → (한국어 섹터, 한국어 서브섹터) 매핑
# FDR StockListing은 Sector 없이 Industry 한국어 텍스트만 제공
_FDR_IND_MAP: dict = {
    # ── AI·반도체 ─────────────────────────────────────────────
    "반도체":                               ("AI·반도체",           "반도체"),
    "반도체 장비 및 테스트":               ("AI·반도체",           "반도체 장비·소재"),
    "전자 장비 및 부품":                   ("AI·반도체",           "전자부품"),
    "전화 및 소형 장치":                   ("AI·반도체",           "전자부품"),
    "컴퓨터 및 전자 제품 소매":            ("AI·반도체",           "전자·컴퓨터 유통"),
    # ── 빅테크·AI소프트 ──────────────────────────────────────
    "소프트웨어":                           ("빅테크·AI소프트",     "소프트웨어"),
    "IT 서비스 및 컨설팅":                 ("빅테크·AI소프트",     "IT서비스"),
    "컴퓨터 하드웨어":                     ("빅테크·AI소프트",     "컴퓨터 하드웨어"),
    "온라인 서비스":                        ("빅테크·AI소프트",     "인터넷·콘텐츠"),
    "전문 정보 서비스":                     ("빅테크·AI소프트",     "IT서비스"),
    "통합 하드웨어 및 소프트웨어":         ("빅테크·AI소프트",     "IT서비스"),
    "사무기기":                             ("빅테크·AI소프트",     "컴퓨터 하드웨어"),
    # ── 소셜미디어·디지털광고 ────────────────────────────────
    "광고 및 마케팅":                       ("소셜미디어·디지털광고","광고대행"),
    # ── 바이오·헬스케어 ──────────────────────────────────────
    "생명 공학 및 의학 연구":              ("바이오·헬스케어",     "바이오테크"),
    "제약":                                 ("바이오·헬스케어",     "제약"),
    "첨단 의료 장비 및 기술":              ("바이오·헬스케어",     "의료기기"),
    "의료 장비, 물품 및 유통":             ("바이오·헬스케어",     "의료기기·용품"),
    "의료 시설 및 서비스":                 ("바이오·헬스케어",     "의료시설"),
    "의료 관리":                            ("바이오·헬스케어",     "헬스케어 보험"),
    "의약품 소매":                          ("바이오·헬스케어",     "의약품 소매"),
    # ── 방산·우주 ─────────────────────────────────────────────
    "항공우주 및 방위":                    ("방산·우주",            "항공·방산"),
    # ── 금융·핀테크 ──────────────────────────────────────────
    "은행":                                 ("금융·핀테크",         "종합은행"),
    "생명 및 건강 보험":                   ("금융·핀테크",         "생명보험"),
    "손해보험":                             ("금융·핀테크",         "손해보험"),
    "복합보험 및 중개인":                  ("금융·핀테크",         "복합보험"),
    "재보험":                               ("금융·핀테크",         "재보험"),
    "투자 관리 및 펀드 운영":              ("금융·핀테크",         "자산운용"),
    "투자 은행 및 중개 서비스":            ("금융·핀테크",         "자본시장"),
    "금융, 상품 시장 운영 및 서비스 제공": ("금융·핀테크",         "금융데이터·거래소"),
    "소비자 대출":                          ("금융·핀테크",         "신용서비스"),
    "핀테크":                               ("금융·핀테크",         "핀테크"),
    "기타 핀테크 인프라":                  ("금융·핀테크",         "핀테크 인프라"),
    "기업 금융 서비스":                     ("금융·핀테크",         "자본시장"),
    "다각적 투자 서비스":                  ("금융·핀테크",         "투자서비스"),
    "투자 지주 회사":                       ("금융·핀테크",         "자산운용"),
    "온라인 소액 투자 중개":               ("금융·핀테크",         "핀테크"),
    "블록 체인 및 암호화폐":               ("금융·핀테크",         "암호화폐·블록체인"),
    # ── EV·로봇·자율주행 ─────────────────────────────────────
    "자동차 및 트럭 제조":                 ("EV·로봇·자율주행",    "자동차 제조"),
    "자동차, 트럭 및 오토바이 부품":       ("EV·로봇·자율주행",    "자동차 부품"),
    "자동차 차량, 부품 및 서비스 소매":    ("EV·로봇·자율주행",    "자동차 딜러"),
    "타이어 및 고무 제품":                  ("EV·로봇·자율주행",    "자동차 부품"),
    # ── 소비재·유통 ──────────────────────────────────────────
    "기타 전문 소매":                       ("소비재·유통",         "전문 소매"),
    "의류 및 액세서리":                     ("소비재·유통",         "의류 제조"),
    "의류 및 액세서리 소매":               ("소비재·유통",         "의류 소매"),
    "직물 및 가죽제품":                     ("소비재·유통",         "의류 제조"),
    "제화":                                 ("소비재·유통",         "의류 소매"),
    "백화점":                               ("소비재·유통",         "백화점·유통"),
    "할인점":                               ("소비재·유통",         "할인점"),
    "식품 소매 및 유통":                   ("소비재·유통",         "식료품점"),
    "레스토랑 및 바":                       ("소비재·유통",         "외식업"),
    "가전제품, 도구 및 가정 용품":         ("소비재·유통",         "소비자가전"),
    "가정용 전자 제품":                     ("소비재·유통",         "소비자가전"),
    "가정용 제품":                           ("소비재·유통",         "생활·개인용품"),
    "가정용 가구":                           ("소비재·유통",         "생활·개인용품"),
    "가정용 가구 소매":                     ("소비재·유통",         "생활·개인용품"),
    "개인 생활 필수 용품":                  ("소비재·유통",         "생활·개인용품"),
    "소비재 대기업":                        ("소비재·유통",         "생활·개인용품"),
    "식품 가공":                             ("소비재·유통",         "가공식품"),
    "무알콜 음료":                           ("소비재·유통",         "비알코올음료"),
    "양조업":                               ("소비재·유통",         "주류"),
    "증류주 및 포도주":                     ("소비재·유통",         "주류"),
    "담배":                                 ("소비재·유통",         "담배"),
    "주택 개조 제품 및 서비스 소매":        ("소비재·유통",         "홈인테리어 소매"),
    "개인 서비스":                           ("소비재·유통",         "개인서비스"),
    "기타 교육 서비스 제공":               ("소비재·유통",         "교육·훈련"),
    "전문 및 비즈니스 교육":               ("소비재·유통",         "교육·훈련"),
    "초, 중, 고등 교육기관":               ("소비재·유통",         "교육·훈련"),
    "오락용 제품":                           ("소비재·유통",         "레저"),
    "여가 및 오락시설":                     ("소비재·유통",         "레저"),
    "장난감 및 어린이 제품":               ("소비재·유통",         "레저"),
    # ── 미디어·엔터·게임 ─────────────────────────────────────
    "엔터테인먼트 제작":                    ("미디어·엔터·게임",    "엔터테인먼트"),
    "방송":                                 ("미디어·엔터·게임",    "방송"),
    "소비자 출판":                           ("미디어·엔터·게임",    "출판·미디어"),
    "상업 인쇄 서비스":                     ("미디어·엔터·게임",    "출판·미디어"),
    # ── 통신·네트워크 ────────────────────────────────────────
    "무선 통신 서비스":                     ("통신·네트워크",       "통신서비스"),
    "통합 통신 서비스":                     ("통신·네트워크",       "통신서비스"),
    "통신 및 네트워킹":                     ("통신·네트워크",       "네트워크 장비"),
    # ── 항공·여행·관광 ───────────────────────────────────────
    "항공사":                               ("항공·여행·관광",      "항공사"),
    "호텔, 모텔 및 크루즈 라인":           ("항공·여행·관광",      "호텔·모텔"),
    "지상 및 해상 여객 운송":              ("항공·여행·관광",      "여행서비스"),
    "공항 운영 및 서비스":                  ("항공·여행·관광",      "여행서비스"),
    "카지노 및 도박":                       ("항공·여행·관광",      "리조트·카지노"),
    # ── 에너지·원자력 ────────────────────────────────────────
    "오일 및 가스 시추":                   ("에너지·원자력",       "석유·가스 탐사"),
    "오일, 가스 탐사 및 생산":             ("에너지·원자력",       "석유·가스 탐사"),
    "통합 오일 및 가스":                   ("에너지·원자력",       "석유·가스 통합"),
    "오일, 가스 정제 및 마케팅":           ("에너지·원자력",       "정유·마케팅"),
    "오일 관련 서비스 및 장비":            ("에너지·원자력",       "석유·가스 장비"),
    "오일 및 가스 수송 서비스":            ("에너지·원자력",       "석유·가스 미드스트림"),
    "우라늄":                               ("에너지·원자력",       "우라늄"),
    "재생 가능 에너지 장비 및 서비스":     ("에너지·원자력",       "태양광"),
    "재생 가능 연료":                       ("에너지·원자력",       "태양광"),
    "석탄":                                 ("에너지·원자력",       "석탄"),
    # ── 전력 인프라·그리드 ───────────────────────────────────
    "전력 유틸리티":                        ("전력 인프라·그리드",  "규제 전력"),
    "민자 발전 사업":                       ("전력 인프라·그리드",  "독립발전사"),
    "복합 유틸리티":                        ("전력 인프라·그리드",  "다각화 유틸리티"),
    "수자원 유틸리티":                      ("전력 인프라·그리드",  "규제 수도"),
    "천연가스 유틸리티":                    ("전력 인프라·그리드",  "규제 가스"),
    "전기 부품 및 장비":                   ("전력 인프라·그리드",  "전기장비·부품"),
    "중전기장비":                           ("전력 인프라·그리드",  "전기장비·부품"),
    # ── 리츠·부동산 ──────────────────────────────────────────
    "복합부동산 REITs":                     ("리츠·부동산",         "다각화 리츠"),
    "상업용 REITs":                         ("리츠·부동산",         "오피스 리츠"),
    "주거용 REITs":                         ("리츠·부동산",         "주거 리츠"),
    "특수 REITs":                           ("리츠·부동산",         "특수 리츠"),
    "부동산 서비스":                        ("리츠·부동산",         "부동산 서비스"),
    "부동산 임대, 개발 및 운영":           ("리츠·부동산",         "복합 부동산"),
    # ── 전통 산업·소재 ───────────────────────────────────────
    "산업용 기계 및 장비":                 ("전통 산업·소재",      "산업기계"),
    "중장비 및 차량":                       ("전통 산업·소재",      "농기계·중장비"),
    "건설 및 엔지니어링":                  ("전통 산업·소재",      "엔지니어링·건설"),
    "건설 자재":                             ("전통 산업·소재",      "건설 소재"),
    "건설 자재 및 비품":                   ("전통 산업·소재",      "건설 소재"),
    "주택 건설":                             ("전통 산업·소재",      "건설 소재"),
    "환경 서비스 및 장비":                  ("전통 산업·소재",      "폐기물관리"),
    "고용 서비스":                           ("전통 산업·소재",      "인력파견"),
    "경영 지원 서비스":                     ("전통 산업·소재",      "비즈니스서비스"),
    "다각적 산업용 제품 도매":              ("전통 산업·소재",      "비즈니스서비스"),
    "비즈니스 지원 용품":                   ("전통 산업·소재",      "비즈니스서비스"),
    "지상 화물 및 물류":                   ("전통 산업·소재",      "물류·택배"),
    "배달, 우편, 항공 화물 및 육상 물류": ("전통 산업·소재",      "물류·택배"),
    "해양 화물 및 물류":                   ("전통 산업·소재",      "해운"),
    "항만 운영 및 서비스":                  ("전통 산업·소재",      "해운"),
    "상품 화학":                             ("전통 산업·소재",      "화학"),
    "다각적 화학 산업":                     ("전통 산업·소재",      "화학"),
    "특수 화학제":                           ("전통 산업·소재",      "특수화학"),
    "철 및 강철":                           ("전통 산업·소재",      "철강"),
    "알루미늄":                             ("전통 산업·소재",      "알루미늄"),
    "농화학제":                             ("전통 산업·소재",      "농업 소재"),
    "어업 및 농업":                         ("전통 산업·소재",      "농산물"),
    "용기(종이 제외) 및 포장재":           ("전통 산업·소재",      "포장재"),
    "종이 제품":                             ("전통 산업·소재",      "제지"),
    "종이 포장재":                           ("전통 산업·소재",      "제지"),
    "임업 및 목재 제품":                   ("전통 산업·소재",      "목재"),
    # ── 광업·귀금속·원자재 ───────────────────────────────────
    "금":                                   ("광업·귀금속·원자재",  "금광"),
    "금 제외 귀금속 및 광물":              ("광업·귀금속·원자재",  "귀금속·광물"),
    "다각적 채굴":                           ("광업·귀금속·원자재",  "기타 광업"),
    "특수 채굴 및 금속":                   ("광업·귀금속·원자재",  "기타 광업"),
    "채굴 지원 서비스 및 장비":            ("광업·귀금속·원자재",  "기타 광업"),
}

_US_FDR_REFRESH_LOCK = threading.Lock()
_US_FDR_CACHE_MAX_AGE_H = 12   # 이보다 새 캐시면 기동 시 갱신을 건너뛴다

def refresh_us_fdr_sector_cache(force: bool = False) -> None:
    """FDR에서 미국 전종목 업종 데이터를 가져와 JSON 캐시 파일에 저장한다.
    백그라운드 스레드에서 실행 — 완료까지 수분 소요될 수 있음.

    force=True면 캐시 나이와 무관하게 다시 긁는다.
    """
    # ⚠️ 나이 확인은 락을 잡기 **전에** 한다. 락을 잡은 뒤 return하면 락이 영영 안 풀려
    #    이후의 갱신이 전부 막힌다.
    # [v3.172.4] 기동할 때마다 3,979종목을 다시 긁으면 수 분간 CPU를 점유한다.
    # 하루 한 번 뜨는 평소엔 문제가 아니지만, 장중에 코드를 고쳐 재기동하면 그 비용을
    # 매번 치른다 — 2026-09-11 실측으로 이 갱신을 도는 자식 프로세스가 CPU 300초 이상을
    # 쓰는 동안 백엔드가 60초 넘게 응답하지 못했다. 업종 분류는 하루 사이에 바뀌지 않으므로
    # 캐시가 충분히 새것이면 건너뛴다.
    try:
        if not force:
            import time as _t
            age_h = (_t.time() - os.path.getmtime(_US_FDR_SECTOR_CACHE_PATH)) / 3600.0
            if age_h < _US_FDR_CACHE_MAX_AGE_H:
                print(f"[fdr sector] 캐시가 {age_h:.1f}시간 전 것 — 갱신 건너뜀 "
                      f"(강제하려면 refresh_us_fdr_sector_cache(force=True))")
                return
    except OSError:
        pass      # 캐시 파일이 없으면 아래로 내려가 새로 만든다
    except Exception as _e:
        print(f"[fdr sector] 캐시 나이 확인 실패({_e}) — 그냥 갱신한다")

    if not _US_FDR_REFRESH_LOCK.acquire(blocking=False):
        return  # 이미 다른 스레드가 갱신 중
    try:
        import FinanceDataReader as _fdr
        import pandas as _pd
        frames = []
        for mkt, exch in [("NASDAQ", "NASDAQ"), ("NYSE", "NYSE"), ("AMEX", "AMEX")]:
            try:
                df = _fdr.StockListing(mkt).copy()
                df["_exchange"] = exch
                frames.append(df)
            except Exception:
                continue
        if not frames:
            return
        all_df = _pd.concat(frames, ignore_index=True)
        all_df.columns = [str(c).strip() for c in all_df.columns]
        cols = {c.lower(): c for c in all_df.columns}
        sym  = cols.get("symbol",   cols.get("code",     cols.get("ticker")))
        name = cols.get("name",     cols.get("longname", cols.get("shortname")))
        ind  = cols.get("industry", cols.get("industrycode"))
        if not sym or not ind:
            return
        cache: dict = {}
        for _, row in all_df.iterrows():
            ticker = str(row.get(sym, "")).strip().upper()
            if not ticker or not (1 <= len(ticker) <= 5) or not ticker.isalpha():
                continue
            industry = str(row.get(ind, "")).strip()
            mapping  = _FDR_IND_MAP.get(industry)
            if not mapping:
                continue
            kr_sec, kr_sub = mapping
            sname = str(row.get(name, ticker) if name else ticker).strip()
            exch2 = str(row.get("_exchange", "NASDAQ"))
            cache[ticker] = {"name": sname, "sector": kr_sec, "subsector": kr_sub, "exchange": exch2}
        with open(_US_FDR_SECTOR_CACHE_PATH, "w", encoding="utf-8") as f:
            _json.dump(cache, f, ensure_ascii=False)
        # 캐시 갱신 후 in-memory 캐시 초기화
        load_us_sector_map.clear()
    except Exception:
        pass
    finally:
        _US_FDR_REFRESH_LOCK.release()


@st.cache_data(ttl=43200)
def load_us_sector_map() -> dict:
    """정적 sectors_us.py 맵 + JSON 캐시(FDR 업종)를 병합한 미국 섹터 맵을 반환합니다."""
    import copy
    from sectors_us import US_SECTOR_MAP
    raw = copy.deepcopy(US_SECTOR_MAP)
    existing = {s["ticker"] for subs in raw.values() for stks in subs.values() for s in stks}

    try:
        if os.path.exists(_US_FDR_SECTOR_CACHE_PATH):
            with open(_US_FDR_SECTOR_CACHE_PATH, encoding="utf-8") as f:
                fdr_cache: dict = _json.load(f)
            for ticker, info in fdr_cache.items():
                if ticker in existing:
                    continue
                kr_sec = info.get("sector", "")
                kr_sub = info.get("subsector", "")
                if kr_sec not in raw:
                    continue
                raw[kr_sec].setdefault(kr_sub, []).append(
                    {"name": info.get("name", ticker), "ticker": ticker, "exchange": info.get("exchange", "NASDAQ")}
                )
                existing.add(ticker)
    except Exception:
        pass

    return raw


@st.cache_data(ttl=43200)
def us_ticker_exchange_map() -> dict:
    """US 티커 → 거래소(NASDAQ/NYSE/AMEX) 매핑. KIS 해외시세 EXCD 결정에 사용."""
    m: dict = {}
    try:
        for subs in (load_us_sector_map() or {}).values():
            for items in (subs or {}).values():
                for it in (items or []):
                    tk = str(it.get("ticker", "")).upper()
                    if tk:
                        m[tk] = it.get("exchange", "NASDAQ")
    except Exception:
        pass
    return m


def init_us_sector_sheet():
    """sectors_us.py 기본 데이터를 Google Sheets 섹터DB_US 탭에 업로드 (덮어쓰기)."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        from sectors_us import US_SECTOR_MAP
        headers = ["섹터", "세부섹터", "종목명", "티커", "exchange"]
        ws = _get_or_create_worksheet(sh, "섹터DB_US", headers)
        ws.clear()
        ws.append_row(headers)
        rows_to_add = []
        for sec, subs in US_SECTOR_MAP.items():
            for sub, stocks in subs.items():
                for s in stocks:
                    rows_to_add.append([sec, sub, s["name"], s["ticker"], s["exchange"]])
        if rows_to_add:
            ws.append_rows(rows_to_add)
        load_us_sector_map.clear()
        return True, f"섹터DB_US에 {len(rows_to_add)}개 종목 업로드 완료!"
    except Exception as e:
        return False, f"업로드 오류: {e}"


def init_sector_sheet():
    """sectors_kr.py 기본 데이터를 Google Sheets 섹터DB 탭에 업로드 (덮어쓰기)."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg
    try:
        from sectors_kr import KR_SECTOR_MAP
        headers = ["섹터", "세부섹터", "종목명", "종목코드", "suffix"]
        ws = _get_or_create_worksheet(sh, "섹터DB", headers)
        ws.clear()
        ws.append_row(headers)
        rows_to_add = []
        for sec, subs in KR_SECTOR_MAP.items():
            for sub, stocks in subs.items():
                for s in stocks:
                    rows_to_add.append([sec, sub, s["name"], s["code"], s["suffix"]])
        if rows_to_add:
            ws.append_rows(rows_to_add)
        load_sector_map.clear()
        return True, f"섹터DB에 {len(rows_to_add)}개 종목 업로드 완료!"
    except Exception as e:
        return False, f"업로드 오류: {e}"


def _gsheet_backup_save_trade_analysis_record(trade_data: dict, analysis_result: dict):
    """[구글 시트 백업 전용] AI 거래 분석 결과를 '거래분석DB' 탭에 저장합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False, msg
    try:
        headers = [
            "분석시간", "티커", "종목명", "매도일", "수익률(%)", "결과",
            "섹터", "섹터특성", "사회적요인", "수급요인", "기술적요인",
            "성공이유", "실패이유", "교훈"
        ]
        ws = _get_or_create_worksheet(sh, "거래분석DB", headers)
        ticker = str(trade_data.get("ticker", ""))
        sell_date = str(trade_data.get("sell_date", ""))[:10]
        # 중복 체크는 SQLite에서 완료됨 — 구글 시트 read 없이 바로 append
        trades_list = analysis_result.get("trades", [])
        tr = trades_list[0] if trades_list else {}
        ws.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ticker, str(trade_data.get("name", "")), sell_date,
            round(float(trade_data.get("profit_pct", 0)), 2),
            str(trade_data.get("result", "")), str(tr.get("sector", "")),
            str(tr.get("sector_characteristic", "")), str(tr.get("social_factor", "")),
            str(tr.get("institutional_factor", "")), str(tr.get("technical_factor", "")),
            str(tr.get("success_reason", "")), str(tr.get("failure_reason", "")),
            str(tr.get("lesson", "")),
        ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup trade analysis record: {e}")
        return False, str(e)

def save_trade_analysis_record(trade_data: dict, analysis_result: dict, owner: str = "admin"):
    """AI 거래 분석 결과를 로컬 SQLite 'trade_analysis'에 즉시 저장하고, 백그라운드로 구글 시트에 업데이트합니다. (유저별 키 네임스페이스)"""
    try:
        ticker = str(trade_data.get("ticker", ""))
        sell_date = str(trade_data.get("sell_date", ""))[:10]
        key = f"{owner}::record_{ticker}_{sell_date}"
        
        # trade_data와 analysis_result를 통합하여 JSON 저장
        payload = {
            "trade_data": trade_data,
            "analysis_result": analysis_result,
            "analyzed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO trade_analysis (key_name, analysis_json) VALUES (?, ?)",
            (key, _json.dumps(payload, ensure_ascii=False))
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_save_trade_analysis_record, trade_data, analysis_result)
        return True, "거래 분석이 로컬 DB에 기록되었습니다."
    except Exception as e:
        return False, f"로컬 저장 오류: {e}"

def load_trade_analysis_records(owner: str = "admin"):
    """로컬 SQLite 'trade_analysis' 테이블에서 해당 소유자의 분석 기록을 로드합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT analysis_json FROM trade_analysis WHERE key_name LIKE ?", (f"{owner}::record_%",))
        rows = cursor.fetchall()
        conn.close()
        
        records = []
        for r in rows:
            payload = _json.loads(r["analysis_json"])
            trade_data = payload.get("trade_data", {})
            analysis_result = payload.get("analysis_result", {})
            trades_list = analysis_result.get("trades", [])
            tr = trades_list[0] if trades_list else {}
            
            records.append({
                "분석시간": payload.get("analyzed_at", ""),
                "티커": trade_data.get("ticker", ""),
                "종목명": trade_data.get("name", ""),
                "매도일": trade_data.get("sell_date", "")[:10],
                "수익률(%)": round(float(trade_data.get("profit_pct", 0)), 2),
                "결과": trade_data.get("result", ""),
                "섹터": tr.get("sector", ""),
                "섹터특성": tr.get("sector_characteristic", ""),
                "사회적요인": tr.get("social_factor", ""),
                "수급요인": tr.get("institutional_factor", ""),
                "기술적요인": tr.get("technical_factor", ""),
                "성공이유": tr.get("success_reason", ""),
                "실패이유": tr.get("failure_reason", ""),
                "교훈": tr.get("lesson", "")
            })
        return records, "성공"
    except Exception as e:
        print(f"Error loading trade analysis records: {e}")
        return [], f"로컬 DB 오류: {e}"


def _gsheet_backup_save_trade_analysis(analysis: dict):
    """[구글 시트 백업 전용] AI 거래 분석 결과를 '매매분석일지' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False, msg
    try:
        headers = ["분석시간", "총거래", "승", "패", "승률(%)", "성공패턴", "실패패턴", "핵심인사이트", "향후전략", "종목별분석(JSON)"]
        ws = _get_or_create_worksheet(sh, "매매분석일지", headers)
        summary = analysis.get("summary", {})
        total = summary.get("total", 0)
        wins = summary.get("win_count", 0)
        losses = summary.get("loss_count", 0)
        win_rate = round(wins / total * 100, 1) if total > 0 else 0
        insights = " | ".join(summary.get("key_insights", []))
        trades_json = _json.dumps(analysis.get("trades", []), ensure_ascii=False)
        ws.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            total, wins, losses, win_rate,
            summary.get("win_pattern", ""),
            summary.get("loss_pattern", ""),
            insights,
            summary.get("future_strategy", ""),
            trades_json,
        ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup trade analysis: {e}")
        return False, str(e)

def save_trade_analysis(analysis: dict, owner: str = "admin"):
    """AI 거래 분석 결과를 로컬 SQLite 'trade_analysis'에 저장하고 백그라운드로 구글 시트에 업데이트합니다. (유저별 키 네임스페이스)"""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        summary = analysis.get("summary", {})
        total = summary.get("total", 0)
        wins = summary.get("win_count", 0)
        losses = summary.get("loss_count", 0)
        win_rate = round(wins / total * 100, 1) if total > 0 else 0
        insights = " | ".join(summary.get("key_insights", []))
        
        payload = {
            "analyzed_at": now,
            "analysis": analysis,
            "total": total,
            "win_count": wins,
            "loss_count": losses,
            "win_rate": win_rate,
            "win_pattern": summary.get("win_pattern", ""),
            "loss_pattern": summary.get("loss_pattern", ""),
            "insights": insights,
            "future_strategy": summary.get("future_strategy", "")
        }
        
        cursor.execute(
            "INSERT OR REPLACE INTO trade_analysis (key_name, analysis_json) VALUES (?, ?)",
            (f"{owner}::latest_analysis", _json.dumps(payload, ensure_ascii=False))
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_save_trade_analysis, analysis)
        return True, "매매 분석 결과가 로컬 DB에 저장되었습니다."
    except Exception as e:
        return False, f"로컬 저장 오류: {e}"

def load_trade_analysis(owner: str = "admin"):
    """로컬 SQLite 'trade_analysis'에서 해당 소유자의 가장 최근 분석 결과를 불러옵니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT analysis_json FROM trade_analysis WHERE key_name = ?", (f"{owner}::latest_analysis",))
        row = cursor.fetchone()
        conn.close()
        
        if not row:
            return None, "저장된 분석 결과가 없습니다."
            
        payload = _json.loads(row["analysis_json"])
        analysis = payload.get("analysis", {})
        summary = analysis.get("summary", {})
        
        return {
            "analyzed_at": payload.get("analyzed_at", ""),
            "summary": {
                "total": payload.get("total", 0),
                "win_count": payload.get("win_count", 0),
                "loss_count": payload.get("loss_count", 0),
                "win_rate": payload.get("win_rate", 0),
                "win_pattern": payload.get("win_pattern", ""),
                "loss_pattern": payload.get("loss_pattern", ""),
                "key_insights": summary.get("key_insights", []),
                "future_strategy": payload.get("future_strategy", "")
            },
            "trades": analysis.get("trades", [])
        }, "성공"
    except Exception as e:
        print(f"Error loading trade analysis: {e}")
        return None, f"로컬 DB 오류: {e}"


def test_connection_and_write():
    """연결 테스트용 함수 (하위 호환성 유지)."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False, msg

    try:
        ws = sh.sheet1
        if not ws.get_all_values():
            ws.append_row(["시간", "종목명", "추천가", "목표가", "상태"])
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ws.append_row([now, "연결테스트_OK", "-", "-", "성공"])
        return True, f"연결 성공! '{sh.title}' 시트에 테스트 데이터가 입력되었습니다."
    except Exception as e:
        return False, f"에러 발생: {e}"


def _gsheet_backup_ai_cache(cache_key: str, data_json: str, saved_time: str, expire_time: str):
    """[구글 시트 백업 전용] AI 생성 캐시를 'AI캐시' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False
    try:
        headers = ["캐시키", "저장시간", "만료시간", "데이터"]
        ws = _get_or_create_worksheet(sh, "AI캐시", headers)
        rows = ws.get_all_values()
        for i in range(len(rows) - 1, 0, -1):
            if len(rows[i]) >= 1 and rows[i][0] == cache_key:
                ws.delete_rows(i + 1)
        ws.append_row([
            cache_key,
            saved_time,
            expire_time,
            data_json,
        ])
        return True
    except Exception as e:
        print(f"Failed to backup AI cache to Google Sheets: {e}")
        return False

def save_ai_cache(cache_key: str, data: dict, ttl_hours: int = 12):
    """AI 생성 결과를 로컬 SQLite 'ai_cache'에 즉시 저장하고, 백그라운드 스레드로 구글 시트에 백업합니다."""
    import json as _json
    try:
        now = datetime.now()
        expire = now + timedelta(hours=ttl_hours)
        saved_time_str = now.strftime("%Y-%m-%d %H:%M:%S")
        expire_time_str = expire.strftime("%Y-%m-%d %H:%M:%S")
        data_json = _json.dumps(data, ensure_ascii=False)
        
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO ai_cache (cache_key, saved_time, expire_time, data_json) VALUES (?, ?, ?, ?)",
            (cache_key, saved_time_str, expire_time_str, data_json)
        )
        conn.commit()
        conn.close()
        
        # 구글 시트에 비동기 백업 구동
        run_background_backup(_gsheet_backup_ai_cache, cache_key, data_json, saved_time_str, expire_time_str)
        return True, "캐시 저장 완료"
    except Exception as e:
        return False, f"캐시 저장 오류: {e}"

def load_ai_cache(cache_key: str) -> dict | None:
    """로컬 SQLite 'ai_cache'에서 유효한 캐시를 로드합니다. 만료되었거나 없으면 None을 반환합니다."""
    import json as _json
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT saved_time, expire_time, data_json FROM ai_cache WHERE cache_key = ?",
            (cache_key,)
        )
        row = cursor.fetchone()
        conn.close()
        
        if not row:
            return None
            
        expire_str = str(row["expire_time"] or "")
        if expire_str:
            try:
                expire_dt = datetime.strptime(expire_str, "%Y-%m-%d %H:%M:%S")
                if datetime.now() > expire_dt:
                    # 만료되었으면 로컬 DB에서 삭제
                    delete_ai_cache(cache_key)
                    return None
            except ValueError:
                pass
                
        data_str = str(row["data_json"] or "")
        if data_str:
            return _json.loads(data_str)
        return None
    except Exception as e:
        print(f"Error loading AI cache from SQLite: {e}")
        return None


# ── 역사 누적: 시장 인사이트·시나리오 일별 로그 / 보유 일별 스냅샷 ──────────────────
def save_daily_market_log(kind: str, data: dict):
    """시장 인사이트('commentary')·시나리오('scenarios') 결과를 날짜별로 1건 보관(덮어쓰기 캐시와 별개).
    하루 1건(같은 날 재생성 시 최신본으로 갱신) — 역사적 흐름 추적용."""
    import json as _json
    try:
        log_date = datetime.now().strftime("%Y-%m-%d")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        title = str((data or {}).get("title") or "")[:200]
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO daily_market_log (log_date, kind, title, data_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (log_date, str(kind), title, _json.dumps(data, ensure_ascii=False), now)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"save_daily_market_log error: {e}")
        return False


def ensure_today_scenario_log() -> bool:
    """[v3.208.1] 오늘 만든 메인 시나리오 캐시가 있는데 날짜별 로그가 빠져 있으면 채운다.
    시나리오를 만드는 경로가 셋(서버 시작 보강·에이전트 이슈 분석·아침 보충)인데 아침 보충만
    로그를 남겨서, 앞의 두 경로가 먼저 만든 날은 역사 누적도 그날 시장 판단도 통째로 빠졌다.
    True = 오늘 로그가 있음(원래 있었거나 방금 채움)."""
    import json as _json
    today = datetime.now().strftime("%Y-%m-%d")
    if load_daily_market_log(today, "scenarios"):
        return True
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute("SELECT saved_time, data_json FROM ai_cache WHERE cache_key='market_scenarios_latest'")
        row = cur.fetchone(); conn.close()
    except Exception as e:
        print(f"ensure_today_scenario_log error: {e}")
        return False
    if not row or not str(row["saved_time"] or "").startswith(today):
        return False
    data = _json.loads(str(row["data_json"] or "") or "null")
    if not isinstance(data, dict) or "error" in data or not data.get("issues"):
        return False
    return save_daily_market_log("scenarios", data)


def load_daily_market_log(log_date: str, kind: str) -> dict | None:
    """특정 날짜·종류의 시장 로그 1건 조회."""
    import json as _json
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute("SELECT data_json FROM daily_market_log WHERE log_date=? AND kind=?", (str(log_date), str(kind)))
        row = cur.fetchone(); conn.close()
        if not row:
            return None
        return _json.loads(str(row["data_json"] or "") or "null")
    except Exception as e:
        print(f"load_daily_market_log error: {e}")
        return None


def list_daily_market_log_dates(kind: str | None = None, limit: int = 90) -> list:
    """보관된 시장 로그 날짜 목록(최신순). kind 지정 시 해당 종류만."""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        if kind:
            cur.execute("SELECT log_date, kind, title FROM daily_market_log WHERE kind=? ORDER BY log_date DESC LIMIT ?", (str(kind), int(limit)))
        else:
            cur.execute("SELECT log_date, kind, title FROM daily_market_log ORDER BY log_date DESC LIMIT ?", (int(limit),))
        rows = [dict(r) for r in cur.fetchall()]; conn.close()
        return rows
    except Exception as e:
        print(f"list_daily_market_log_dates error: {e}")
        return []


def save_portfolio_snapshot(price_lookup=None) -> dict:
    """현재 portfolio 테이블 전체(모든 owner)를 오늘자 스냅샷으로 1건씩 저장(특정일 보유 복원용).
    price_lookup(ticker)->현재가 콜백을 주면 평가손익률(eval_pct)도 기록. 같은 날 재실행 시 갱신."""
    try:
        snap_date = datetime.now().strftime("%Y-%m-%d")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute("SELECT owner, ticker, name, quantity, buy_price FROM portfolio")
        holdings = [dict(r) for r in cur.fetchall()]
        rows = []
        for h in holdings:
            buy = float(h.get("buy_price") or 0)
            price = None
            if price_lookup:
                try:
                    price = price_lookup(str(h.get("ticker") or ""))
                except Exception:
                    price = None
            eval_pct = round((price - buy) / buy * 100, 2) if (price and buy > 0) else None
            rows.append((snap_date, str(h.get("owner") or ""), str(h.get("ticker") or ""),
                         str(h.get("name") or ""), float(h.get("quantity") or 0), buy,
                         price, eval_pct, now))
        if rows:
            cur.executemany(
                """INSERT OR REPLACE INTO portfolio_snapshots
                   (snapshot_date, owner, ticker, name, quantity, buy_price, price, eval_pct, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows
            )
            conn.commit()
        conn.close()
        return {"snapshot_date": snap_date, "saved": len(rows)}
    except Exception as e:
        print(f"save_portfolio_snapshot error: {e}")
        return {"snapshot_date": "", "saved": 0, "error": str(e)}


def load_portfolio_snapshot(snapshot_date: str, owner: str | None = None) -> list:
    """특정일 보유 스냅샷 조회. owner 지정 시 해당 유저만."""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        if owner:
            cur.execute("SELECT * FROM portfolio_snapshots WHERE snapshot_date=? AND UPPER(owner)=? ORDER BY ticker",
                        (str(snapshot_date), owner.upper()))
        else:
            cur.execute("SELECT * FROM portfolio_snapshots WHERE snapshot_date=? ORDER BY owner, ticker", (str(snapshot_date),))
        rows = [dict(r) for r in cur.fetchall()]; conn.close()
        return rows
    except Exception as e:
        print(f"load_portfolio_snapshot error: {e}")
        return []


def load_portfolio_snapshot_series(owner: str, days: int = 90) -> list:
    """일별 보유 평가액·원금·평가손익률 추이 (owner). portfolio_snapshots 일자별 집계.
    (US 종목은 스냅샷 시 현재가 미집계라 평가액에서 빠질 수 있음 — KR 중심.)"""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute(
            """SELECT snapshot_date,
                      SUM(COALESCE(price,0)      * COALESCE(quantity,0)) AS eval_amt,
                      SUM(COALESCE(buy_price,0)  * COALESCE(quantity,0)) AS cost_amt,
                      COUNT(*) AS n
               FROM portfolio_snapshots
               WHERE UPPER(owner)=?
               GROUP BY snapshot_date
               ORDER BY snapshot_date DESC LIMIT ?""",
            (owner.upper(), int(days))
        )
        rows = [dict(r) for r in cur.fetchall()]; conn.close()
        out = []
        for r in rows:
            ev = float(r.get("eval_amt") or 0); co = float(r.get("cost_amt") or 0)
            out.append({"date": r["snapshot_date"], "n": r.get("n", 0),
                        "eval_amt": round(ev), "cost_amt": round(co),
                        "eval_pct": round((ev - co) / co * 100, 2) if co > 0 else None})
        out.reverse()  # 오래된→최신
        return out
    except Exception as e:
        print(f"load_portfolio_snapshot_series error: {e}")
        return []


_REC_STATS_CACHE: dict = {"at": 0.0, "data": None}


def load_ai_recommendation_stats() -> dict:
    """AI추천(종목분석 등급) 사후 성과 — 1/3/7일, 같은 기간 시장 대비·비용 차감 (v3.231.0).

    [v3.231.0] 종전엔 ai_recommendations를 봤는데 그 테이블은 기록 경로가 없어 0행이라
    승률 탭 'AI추천' 카드가 영원히 빈칸이었다. v3.140.0부터 성과 추적이 붙은 analysis_history로
    옮기고, 기준도 다른 엔진(v3.214.0)과 같게 맞춘다: 분석일 종가 진입, 같은 거래일 오프셋의
    지수(코스피/S&P500) 수익률을 빼고 비용(국내 0.21%·미국 0.15%)을 넘어야 적중.
    '비추천'은 시나리오 피해 역할처럼 부호를 뒤집는다(시장보다 더 빠져야 적중).
    '분석 오류' 등급은 판단이 아니라서 뺀다. 지수 조회가 있어 6시간 캐시."""
    import time as _time
    now = _time.time()
    if _REC_STATS_CACHE["data"] is not None and now - _REC_STATS_CACHE["at"] < 6 * 3600:
        return _REC_STATS_CACHE["data"]
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute("""SELECT ticker, market, rating, analysis_time, d1_return, d3_return, d7_return
                       FROM analysis_history WHERE d7_return IS NOT NULL""")
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) AS n FROM analysis_history")
        total = dict(cur.fetchone() or {}).get("n", 0)
        conn.close()
        rows = [r for r in rows if "오류" not in str(r.get("rating") or "")]
        if not rows:
            out = {"measured": 0, "total": total, "horizons": [], "basis": "market_excess"}
            _REC_STATS_CACHE.update(at=now, data=out)
            return out

        from ai_engine import _make_bench_lookup
        bench = _make_bench_lookup()
        acc = {k: [] for k in ("d1_return", "d3_return", "d7_return")}
        for r in rows:
            mk_raw = str(r.get("market") or "").strip().upper()
            is_us = (mk_raw == "US") if mk_raw in ("US", "KR") else any(c.isalpha() for c in str(r["ticker"]))
            mk = "us" if is_us else "kr"
            fee = 0.15 if is_us else 0.21
            sign = -1.0 if "비추천" in str(r.get("rating") or "") else 1.0
            try:
                d0 = datetime.fromisoformat(str(r["analysis_time"])[:19]).date()
            except Exception:
                continue
            b1, b3, b7, _, _ = bench(d0, "close", mk)
            for key, b in (("d1_return", b1), ("d3_return", b3), ("d7_return", b7)):
                v = r.get(key)
                if v is None or b is None:
                    continue
                e = sign * (float(v) - b)          # 역할 반영 시장 대비 초과
                acc[key].append((e, e > fee))
        out_h = []
        for label, key in [("1일", "d1_return"), ("3일", "d3_return"), ("7일", "d7_return")]:
            vals = acc[key]
            if not vals:
                continue
            out_h.append({"horizon": label, "n": len(vals),
                          "win_rate": round(sum(1 for _, w in vals if w) / len(vals) * 100, 1),
                          "avg_return": round(sum(e for e, _ in vals) / len(vals), 2)})
        out = {"measured": len(rows), "total": total, "horizons": out_h, "basis": "market_excess"}
        _REC_STATS_CACHE.update(at=now, data=out)
        return out
    except Exception as e:
        print(f"load_ai_recommendation_stats error: {e}")
        return {"measured": 0, "total": 0, "horizons": [], "error": str(e)}


# 매수 사유 키워드 버킷 (자유 텍스트를 의미 그룹으로 분류 → 그룹별 승률 학습)
_BUY_REASON_BUCKETS = [
    ("돌파/신고가",    ["돌파", "신고가", "전고점", "박스권"]),
    ("눌림목/반등",    ["눌림", "조정", "지지", "반등", "낙폭", "저점"]),
    ("실적/밸류",      ["실적", "어닝", "흑자", "펀더", "밸류", "저평가", "per", "pbr", "배당"]),
    ("수급/세력",      ["수급", "외국인", "기관", "세력", "매집", "거래량", "거래대금"]),
    ("테마/모멘텀",    ["테마", "모멘텀", "이슈", "재료", "급등", "순환매"]),
    ("리딩방/추천",    ["리딩", "추천", "방장", "콜"]),
    ("기술적시그널",   ["골든크로스", "macd", "rsi", "정배열", "이평", "차트", "캔들"]),
]


def _write_with_retry(fn, what: str, attempts: int = 3):
    """락 충돌에 한해 재시도하는 베스트에포트 쓰기 (v3.153.0).

    단발 INSERT인데도 'database is locked'로 통째 유실되는 경우가 있어(실측: 스캔마다
    부르는 log_ml_sample) 짧게 물러섰다가 다시 시도한다. 락이 아닌 오류는 바로 포기한다."""
    import time as _t
    for i in range(attempts):
        try:
            fn()
            return True
        except Exception as e:
            if "database is locked" not in str(e).lower() or i == attempts - 1:
                print(f"{what} error: {e}")
                return False
            _t.sleep(0.4 * (2 ** i))       # 0.4s → 0.8s → 1.6s
    return False


def log_ml_sample(source: str, ticker: str, name: str = "", market: str = "", entry_price=None,
                  preds: dict | None = None, cur=None):
    """자체 ML 학습 샘플 기록(추천 시점) — 종목·날짜만. 피처/결과는 추적 job이 사후에 채움.
    (source, ticker, 날짜) 중복은 무시. 어느 엔진이든 추천할 때 호출.
    preds: 추천 시점의 ML 예측확률 {'d3': %, 'd7': %, 'd20': %} — 나중에 실제 결과와 비교(사후검증).

    [v3.156.0] cur을 주면 그 커서로 쓴다(커밋은 호출자 몫).
    ⚠️ 이미 쓰기 트랜잭션이 열린 함수 안에서 부를 때는 **반드시 cur을 넘길 것.**
       별도 커넥션을 열면 자기 자신이 쥔 쓰기 락을 자기가 기다리는 데드락이 된다 —
       SQLite는 writer가 하나뿐이라 절대 풀리지 않고, busy timeout을 다 태운 뒤
       'database is locked'로 실패한다. 그동안 DB 전체의 쓰기가 함께 막힌다."""
    try:
        tk = str(ticker or "").strip()
        if not tk:
            return
        p = preds or {}
        def _pv(k):
            v = p.get(k)
            return float(v) if v is not None else None
        today = datetime.now().strftime("%Y-%m-%d")

        _sql = ("INSERT OR IGNORE INTO ml_training_samples "
                "(source, ticker, name, market, decided_at, entry_price, pred_d3, pred_d7, pred_d20) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)")
        _args = (str(source), tk, str(name or ""), str(market or ""), today,
                 float(entry_price) if entry_price else None,
                 _pv("d3"), _pv("d7"), _pv("d20"))

        if cur is not None:
            cur.execute(_sql, _args)      # 호출자의 트랜잭션에 합류 (커밋도 호출자가)
            return

        def _do():
            conn = get_db_conn(); c2 = conn.cursor()
            try:
                c2.execute(_sql, _args)
                conn.commit()
            finally:
                conn.close()

        _write_with_retry(_do, "log_ml_sample")
    except Exception as e:
        print(f"log_ml_sample error: {e}")


def load_ml_prediction_verification() -> dict:
    """ML 예측 사후검증 — '추천 시점에 저장한 예측확률(pred_dN)'과 '실제 결과(dN_return)'를 대조.
    학습 성능(cv_auc)과 달리 이것은 실전 예측의 실측 성적표(라이브 검증).
    - live_auc: 예측확률이 실제 승/패를 얼마나 구분했나 (순위 기반, sklearn 불필요)
    - buckets: 확률 구간별 실제 승률 — 보정이 잘 됐다면 '55%+ 구간'의 실제 승률이 55%에 근접해야 함."""
    def _rank_auc(pairs):
        import bisect
        pos = sorted(p for p, l in pairs if l == 1)
        neg = [p for p, l in pairs if l == 0]
        if not pos or not neg:
            return None
        wins = 0.0
        for pn in neg:
            hi = bisect.bisect_right(pos, pn)
            lo = bisect.bisect_left(pos, pn)
            wins += (len(pos) - hi) + (hi - lo) * 0.5
        return round(wins / (len(pos) * len(neg)), 3)

    out = {"horizons": {}}
    try:
        conn = get_db_conn(); cur = conn.cursor()
        for h in ("d3", "d7", "d20"):
            cur.execute(
                f"""SELECT pred_{h} AS pred, {h}_return AS ret FROM ml_training_samples
                    WHERE pred_{h} IS NOT NULL AND {h}_return IS NOT NULL"""
            )
            rows = [(float(r["pred"]), 1 if float(r["ret"]) > 0 else 0, float(r["ret"])) for r in cur.fetchall()]
            info = {"n": len(rows), "live_auc": None, "buckets": []}
            if rows:
                info["live_auc"] = _rank_auc([(p, l) for p, l, _ in rows])
                for lo, hi, label in ((0, 40, "40% 미만"), (40, 50, "40~50%"), (50, 55, "50~55%"), (55, 101, "55% 이상")):
                    grp = [(l, ret) for p, l, ret in rows if lo <= p < hi]
                    if grp:
                        info["buckets"].append({
                            "label": label, "n": len(grp),
                            "actual_win_rate": round(sum(l for l, _ in grp) / len(grp) * 100, 1),
                            "avg_return": round(sum(r for _, r in grp) / len(grp), 2),
                        })
            out["horizons"][h] = info
        conn.close()
        out["available"] = any(v["n"] > 0 for v in out["horizons"].values())
        if not out["available"]:
            out["reason"] = "예측 기록이 아직 없습니다 — v3.110.0부터 추천 시점 예측이 자동 저장되며, 결과가 채워지면(3~7일 후) 여기서 실측 성적이 표시됩니다."
        return out
    except Exception as e:
        print(f"load_ml_prediction_verification error: {e}")
        return {"available": False, "error": str(e), "horizons": {}}


# v4.0 승격 게이트 (성과 페이지에 '확정'으로 걸린 기준과 같다).
V4_GATE_MIN_N = 100
V4_GATE_MIN_AUC = 0.6
V4_GATE_MIN_HIGH_WIN = 50.0
# '55%+ 예측' 구간이 2~3건이면 한두 번 맞은 것으로 통과해버린다 — 최소 표본을 둔다.
V4_GATE_MIN_HIGH_N = 10


def check_v4_gate(ver: dict | None = None) -> dict:
    """v4.0 승격 게이트 판정. 한 지평(d3/d7/d20)이라도 세 조건을 모두 채우면 passed.
    버전을 올리지는 않는다 — 알림만 보내고 선언은 사용자가 정한다."""
    ver = ver if ver is not None else load_ml_prediction_verification()
    out = {"passed": False, "passed_horizons": [], "horizons": {}}
    for h, info in (ver.get("horizons") or {}).items():
        high = next((b for b in info.get("buckets", []) if b.get("label") == "55% 이상"), None)
        n_ok = info.get("n", 0) >= V4_GATE_MIN_N
        auc = info.get("live_auc")
        auc_ok = auc is not None and auc >= V4_GATE_MIN_AUC
        high_ok = bool(high and high["n"] >= V4_GATE_MIN_HIGH_N
                       and high["actual_win_rate"] >= V4_GATE_MIN_HIGH_WIN)
        out["horizons"][h] = {
            "n": info.get("n", 0), "live_auc": auc,
            "high_n": high["n"] if high else 0,
            "high_win": high["actual_win_rate"] if high else None,
            "n_ok": n_ok, "auc_ok": auc_ok, "high_ok": high_ok,
        }
        if n_ok and auc_ok and high_ok:
            out["passed_horizons"].append(h)
    out["passed"] = bool(out["passed_horizons"])
    return out


def format_v4_gate_message(gate: dict) -> str:
    HL = {"d3": "단타(3일)", "d7": "스윙(7일)", "d20": "중장기(20일)"}
    mk = lambda ok: "✅" if ok else "❌"
    lines = ["🏁 <b>스톡시 v4.0 승격 게이트 통과</b>",
             f"통과 지평: {', '.join(HL.get(h, h) for h in gate['passed_horizons'])}", ""]
    for h, v in gate["horizons"].items():
        hw = f"{v['high_win']}%" if v["high_win"] is not None else "-"
        lines.append(f"<b>{HL.get(h, h)}</b> 표본 {v['n']}건{mk(v['n_ok'])} · "
                     f"실전 AUC {v['live_auc']}{mk(v['auc_ok'])} · "
                     f"55%+ 구간 {hw}({v['high_n']}건){mk(v['high_ok'])}")
    return "\n".join(lines)


def backfill_ml_samples_from_history() -> dict:
    """기존 과거 추천(시나리오·스크리너)을 ML 통합 학습테이블로 소급 등록.
    피처/라벨은 track_ml_sample_outcomes가 과거 데이터로 사후 채움. (티커,날짜) 중복 무시."""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        # 1) 시나리오 등장 종목(피해=하락기대 제외) — (티커, 등장일) 단위
        cur.execute(
            """INSERT OR IGNORE INTO ml_training_samples (source, ticker, name, market, decided_at)
               SELECT 'scenario', ticker, MAX(name), MAX(market), substr(captured_at,1,10)
               FROM scenario_stocks
               WHERE COALESCE(role,'') != '피해' AND ticker IS NOT NULL AND TRIM(ticker) != ''
               GROUP BY ticker, substr(captured_at,1,10)"""
        )
        n_scn = cur.rowcount
        # 2) 패턴 스크리너 픽
        cur.execute(
            """INSERT OR IGNORE INTO ml_training_samples (source, ticker, name, market, decided_at)
               SELECT 'pattern', ticker, MAX(name), COALESCE(MAX(market), 'kr'), picked_date
               FROM screener_picks
               WHERE ticker IS NOT NULL AND TRIM(ticker) != ''
               GROUP BY ticker, picked_date"""
        )
        n_scr = cur.rowcount
        conn.commit()
        total = cur.execute("SELECT COUNT(*) FROM ml_training_samples").fetchone()[0]
        conn.close()
        return {"scenario_added": n_scn, "screener_added": n_scr, "total_samples": total}
    except Exception as e:
        print(f"backfill_ml_samples_from_history error: {e}")
        return {"error": str(e)}


def load_buy_reason_performance(owner: str | None = None) -> dict:
    """매수 선정이유(buy_reason)별 거래 성과 — 사유 유무·키워드 그룹별 승률/평균수익률.
    완료 거래(trade_history)만 사용. owner 지정 시 해당 유저 거래만(개인 성과). 결정론(무료)."""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        if owner:
            cur.execute("SELECT profit, profit_pct, buy_reason, trade_source FROM trade_history WHERE UPPER(owner) = ?", (owner.upper(),))
        else:
            cur.execute("SELECT profit, profit_pct, buy_reason, trade_source FROM trade_history")
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
    except Exception as e:
        print(f"load_buy_reason_performance error: {e}")
        return {"total": 0, "with_reason": {}, "without_reason": {}, "buckets": [], "by_source": [], "by_engine": [], "error": str(e)}

    def _win(r):
        try:
            return float(r.get("profit") or 0) > 0
        except Exception:
            return False

    def _ret(r):
        try:
            return float(r.get("profit_pct") or 0)
        except Exception:
            return 0.0

    def _stat(subset):
        n = len(subset)
        if n == 0:
            return {"n": 0, "win_rate": None, "avg_return": None}
        wins = sum(1 for r in subset if _win(r))
        return {"n": n, "win_rate": round(wins / n * 100, 1),
                "avg_return": round(sum(_ret(r) for r in subset) / n, 2)}

    with_r = [r for r in rows if str(r.get("buy_reason") or "").strip()]
    without_r = [r for r in rows if not str(r.get("buy_reason") or "").strip()]

    buckets = []
    for label, kws in _BUY_REASON_BUCKETS:
        subset = [r for r in with_r if any(k in str(r.get("buy_reason") or "").lower() for k in kws)]
        if subset:
            st = _stat(subset); st["label"] = label
            buckets.append(st)
    buckets.sort(key=lambda x: (x["win_rate"] if x["win_rate"] is not None else -1), reverse=True)

    # 출처별 성과 — '프로그램 추천이 실제로 맞았나' 피드백.
    # trade_source는 "리딩방"/"개인"/"프로그램추천" 또는 "프로그램추천:시나리오,교차검증"(다중 엔진) 형태.
    src_map: dict = {}   # base 출처별
    eng_map: dict = {}   # 프로그램추천 내 엔진별 (다중 선택 시 거래가 여러 엔진에 중복 집계)
    for r in rows:
        raw = str(r.get("trade_source") or "개인").strip() or "개인"
        base = raw.split(":", 1)[0]
        src_map.setdefault(base, []).append(r)
        if base == "프로그램추천" and ":" in raw:
            for e in raw.split(":", 1)[1].split(","):
                e = e.strip()
                if e:
                    eng_map.setdefault(e, []).append(r)
    by_source = []
    for s, subset in src_map.items():
        st = _stat(subset); st["source"] = s
        by_source.append(st)
    by_source.sort(key=lambda x: (x["n"], x["win_rate"] if x["win_rate"] is not None else -1), reverse=True)
    by_engine = []
    for e, subset in eng_map.items():
        st = _stat(subset); st["engine"] = e
        by_engine.append(st)
    by_engine.sort(key=lambda x: (x["win_rate"] if x["win_rate"] is not None else -1, x["n"]), reverse=True)

    return {
        "total": len(rows),
        "with_reason": _stat(with_r),
        "without_reason": _stat(without_r),
        "buckets": buckets,
        "by_source": by_source,
        "by_engine": by_engine,
    }


def _gsheet_backup_delete_ai_cache(cache_key: str):
    """[구글 시트 백업 전용] 'AI캐시' 탭에서 특정 캐시를 삭제합니다."""
    sh, msg = _get_spreadsheet()
    if not sh:
        return False
    try:
        ws = sh.worksheet("AI캐시")
        rows = ws.get_all_values()
        for i in range(len(rows) - 1, 0, -1):
            if len(rows[i]) >= 1 and rows[i][0] == cache_key:
                ws.delete_rows(i + 1)
        return True
    except Exception as e:
        print(f"Failed to backup delete AI cache: {e}")
        return False

def delete_ai_cache(cache_key: str):
    """로컬 SQLite 'ai_cache'에서 특정 키의 캐시를 즉시 삭제하고, 백그라운드 스레드로 구글 시트에서 비동기 삭제합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM ai_cache WHERE cache_key = ?", (cache_key,))
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_delete_ai_cache, cache_key)
        return True
    except Exception as e:
        print(f"Error deleting AI cache from SQLite: {e}")
        return False


# ── 종목 AI 분석 이력 ──────────────────────────────────────────────────────────

_ANALYSIS_HISTORY_HEADERS = [
    "분석시간", "시장", "티커", "종목명", "현재가",
    "매수구간", "목표가", "손절가", "등급", "중장기등급", "단기전망률", "JSON",
]


def _gsheet_backup_analysis_history(analysis_time: str, market: str, ticker: str, name: str, current_price: str, buy_target: str, sell_target: str, stop_loss: str, rating: str, long_term_rating: str, short_term_view_pct: str, analysis_json: str):
    """[구글 시트 백업 전용] 종목 분석 이력을 '종목분석이력' 탭에 백업합니다."""
    sh, _ = _get_spreadsheet()
    if not sh:
        return False
    try:
        ws = _get_or_create_worksheet(sh, "종목분석이력", _ANALYSIS_HISTORY_HEADERS)
        ws.append_row([
            analysis_time,
            market,
            ticker,
            name,
            current_price,
            buy_target,
            sell_target,
            stop_loss,
            rating,
            long_term_rating,
            short_term_view_pct,
            analysis_json,
        ])
        return True
    except Exception as e:
        print(f"Failed to backup analysis history to Google Sheets: {e}")
        return False

def save_stock_analysis_history(market: str, ticker: str, name: str, current_price, analysis: dict) -> bool:
    """종목 AI 분석 결과를 로컬 SQLite 'analysis_history'에 즉시 추가하고, 백그라운드 스레드로 구글 시트에 백업합니다."""
    try:
        import json as _json
        analysis_time = (datetime.now() + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S")
        curr_price_str = str(current_price) if current_price else ""
        buy_t = str(analysis.get("buy_target", ""))
        sell_t = str(analysis.get("sell_target", ""))
        stop_l = str(analysis.get("stop_loss", ""))
        rat = str(analysis.get("rating", ""))
        lt_rat = str(analysis.get("long_term_rating", ""))
        st_view = str(analysis.get("short_term_view_pct", ""))
        analysis_json = _json.dumps(analysis, ensure_ascii=False)[:6000]
        
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO analysis_history (
                analysis_time, market, ticker, name, current_price,
                buy_target, sell_target, stop_loss, rating, long_term_rating,
                short_term_view_pct, analysis_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (analysis_time, market, ticker, name, curr_price_str,
             buy_t, sell_t, stop_l, rat, lt_rat, st_view, analysis_json)
        )
        conn.commit()
        conn.close()

        # 자체 ML 학습 샘플로도 기록 (비추천 등급 제외 — 매수 관점만).
        # [v3.141.0] 구형 log_ai_recommendation이 하던 일을 이쪽으로 옮긴 것.
        # ⚠️ source="stock_analysis"는 ml_model.EXCLUDED_SOURCES에 넣어 **학습에서 제외**된
        # 상태로 시작한다. scenario 소스가 예측력 0인 채 학습셋의 67%를 잡아먹었던 전례가
        # 있어서, 이 소스만의 예측력을 따로 측정한 뒤에 편입할지 정한다(VERIFY.md V7).
        # 종목분석 표본은 사용자가 검색한 임의 종목이라 스크리너 픽과 선택 편향이 다르다 —
        # 일반화에 도움이 될 수도, 채점용 모델엔 노이즈일 수도 있어 반드시 재보고 넣을 것.
        if "비추천" not in str(rat or ""):
            try:
                _mkt = "us" if str(market or "").strip().upper() == "US" else "kr"
                log_ml_sample("stock_analysis", ticker, name, _mkt, None)
            except Exception as _me:
                print(f"[analysis history] ML 샘플 적재 실패 {ticker}: {_me}")

        # 구글 시트에 비동기 백업
        run_background_backup(
            _gsheet_backup_analysis_history,
            analysis_time, market, ticker, name, curr_price_str,
            buy_t, sell_t, stop_l, rat, lt_rat, st_view, analysis_json
        )
        return True
    except Exception as e:
        print(f"Error saving analysis history to SQLite: {e}")
        return False


def _gsheet_backup_save_alert(market, ticker, name, alert_type, target_price):
    """[구글 시트 백업 전용] 가격 알림을 '알림설정' 탭에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False, msg
    try:
        headers = ["설정시간", "시장", "티커", "종목명", "알림유형", "목표가", "상태"]
        ws = _get_or_create_worksheet(sh, "알림설정", headers)
        existing = safe_get_all_records(ws)
        for i in range(len(existing) - 1, -1, -1):
            r = existing[i]
            if str(r.get("티커")) == str(ticker) and r.get("알림유형") == alert_type:
                ws.delete_rows(i + 2)
                break
        ws.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            market, ticker, name, alert_type,
            round(float(target_price), 4),
            "활성",
        ])
        return True, "성공"
    except Exception as e:
        print(f"Failed to backup price alert: {e}")
        return False, str(e)

def save_price_alert(market: str, ticker: str, name: str,
                     alert_type: str, target_price: float, owner: str = "admin") -> tuple:
    """가격 알림을 로컬 SQLite 'price_alerts'에 저장하고 백그라운드로 구글 시트에 업데이트합니다. (유저별 격리)"""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "INSERT OR REPLACE INTO price_alerts (owner, market, ticker, name, alert_type, target_price, updated_time, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (owner, market, ticker, name, alert_type, float(target_price), now, "활성")
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_save_alert, market, ticker, name, alert_type, target_price)
        return True, f"[{name}] {alert_type} 알림이 설정되었습니다."
    except Exception as e:
        return False, f"알림 저장 오류: {e}"

def load_price_alerts(owner=None) -> list:
    """로컬 SQLite 'price_alerts'에서 활성 알림 목록을 반환합니다. owner 주어지면 해당 소유자만(미지정 시 전체 — 가격체크 루프용)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        if owner:
            cursor.execute(
                "SELECT owner, market, ticker, name, alert_type, target_price FROM price_alerts WHERE status = '활성' AND owner = ?",
                (owner,)
            )
        else:
            cursor.execute(
                "SELECT owner, market, ticker, name, alert_type, target_price FROM price_alerts WHERE status = '활성'"
            )
        rows = cursor.fetchall()
        conn.close()
        
        result = []
        for r in rows:
            ticker = str(r["ticker"])
            if ticker.isdigit() and len(ticker) < 6:
                ticker = ticker.zfill(6)
            result.append({
                "owner":      str(r["owner"] or ""),
                "market":     str(r["market"]),
                "ticker":     ticker,
                "name":       str(r["name"]),
                "alert_type": str(r["alert_type"]),
                "target_price": float(r["target_price"] or 0),
            })
        return result
    except Exception as e:
        print(f"Error loading price alerts from SQLite: {e}")
        return []

def _gsheet_backup_delete_alert(ticker, alert_type):
    """[구글 시트 백업 전용] '알림설정' 탭에서 특정 알림을 삭제합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False, msg
    try:
        ws = sh.worksheet("알림설정")
        records = safe_get_all_records(ws)
        for i in range(len(records) - 1, -1, -1):
            r = records[i]
            if str(r.get("티커")) == str(ticker) and r.get("알림유형") == alert_type:
                ws.delete_rows(i + 2)
                return True, "성공"
        return False, "찾을 수 없음"
    except Exception as e:
        print(f"Failed to backup delete alert: {e}")
        return False, str(e)

def delete_price_alert(ticker: str, alert_type: str, owner: str = "admin") -> tuple:
    """로컬 SQLite 'price_alerts'에서 특정 알림을 즉시 삭제하고, 백그라운드 스레드로 구글 시트에서 삭제합니다. (유저별 격리)"""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM price_alerts WHERE ticker = ? AND alert_type = ? AND owner = ?",
            (ticker, alert_type, owner)
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_delete_alert, ticker, alert_type)
        return True, "알림이 삭제되었습니다."
    except Exception as e:
        return False, f"삭제 오류: {e}"

def _gsheet_backup_update_alert_status(ticker, alert_type, new_status):
    """[구글 시트 백업 전용] 알림 상태를 업데이트합니다."""
    sh, _ = _get_spreadsheet()
    if not sh: return False
    try:
        ws = sh.worksheet("알림설정")
        records = safe_get_all_records(ws)
        for i, r in enumerate(records):
            if str(r.get("티커")) == str(ticker) and r.get("알림유형") == alert_type:
                header = ws.row_values(1)
                status_col = header.index("상태") + 1
                ws.update_cell(i + 2, status_col, new_status)
                return True
        return False
    except Exception as e:
        print(f"Failed to backup update alert status: {e}")
        return False

def update_price_alert_status(ticker: str, alert_type: str, new_status: str, owner=None) -> bool:
    """로컬 SQLite 'price_alerts'에서 알림 상태를 갱신하고, 백그라운드 스레드로 구글 시트에 반영합니다. owner 주어지면 해당 소유자만."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        sql = "UPDATE price_alerts SET status = ? WHERE ticker = ? AND alert_type = ?"
        params = [new_status, ticker, alert_type]
        if owner:
            sql += " AND owner = ?"
            params.append(owner)
        cursor.execute(sql, params)
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_update_alert_status, ticker, alert_type, new_status)
        return True
    except Exception as e:
        print(f"Error updating price alert status: {e}")
        return False



def load_recent_analyses(days: int = 120, limit: int = 300) -> list[dict]:
    """최근 AI 종목분석 이력 전체를 최신순으로. "내가 뭘 분석했었지"에 답하는 목록.

    ⚠️ 키를 영문으로 둔다. 종목별 조회(load_stock_analysis_history)는 한글 키
    ("분석시간"·"등급"…)를 쓰는데, 그건 저장·조회가 이미 그 키로 맞물려 있어 못 바꾼다.
    이 함수는 소비자가 없던 **새 창구**라 영문으로 시작한다 — 둘을 섞어 쓰지 말 것.
    """
    from datetime import datetime as _dt, timedelta as _td
    cutoff = (_dt.now() - _td(days=max(1, days))).strftime("%Y-%m-%d")
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT id, analysis_time, market, ticker, name, current_price,
                      rating, long_term_rating, short_term_view_pct,
                      buy_target, base_price, d1_return, d3_return, d7_return,
                      outcome_checked_at
               FROM analysis_history
               WHERE analysis_time >= ?
               ORDER BY analysis_time DESC
               LIMIT ?""",
            (cutoff, max(1, min(int(limit), 1000))),
        )
        rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[analysis list] 조회 실패: {e}")
        rows = []
    finally:
        conn.close()

    def _f(v):
        try:
            return float(str(v).replace(",", "").strip())
        except (TypeError, ValueError):
            return None

    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "at": str(r["analysis_time"] or "")[:19],
            "market": (str(r["market"] or "").upper() or None),
            "ticker": str(r["ticker"] or ""),
            "name": str(r["name"] or "") or str(r["ticker"] or ""),
            "price_at": _f(r["current_price"]),      # 분석 당시가(문자열로 저장돼 있다)
            "rating": str(r["rating"] or ""),
            "long_rating": str(r["long_term_rating"] or ""),
            "view_pct": str(r["short_term_view_pct"] or ""),
            "buy_target": str(r["buy_target"] or ""),
            "d1": r["d1_return"], "d3": r["d3_return"], "d7": r["d7_return"],
            "checked": bool(r["outcome_checked_at"]),
        })
    return out



def count_analyses(days: int = 120) -> int:
    """기간 내 분석 이력 총 건수. 목록이 limit에 잘렸는지 화면이 알 수 있게 따로 센다.

    [왜 따로 두나] load_recent_analyses의 반환형(list)을 바꾸면 이미 쓰는 쪽이 깨진다.
    세는 일만 하는 함수를 옆에 둔다.
    """
    from datetime import datetime as _dt, timedelta as _td
    cutoff = (_dt.now() - _td(days=max(1, days))).strftime("%Y-%m-%d")
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM analysis_history WHERE analysis_time >= ?", (cutoff,))
        return int(cur.fetchone()[0] or 0)
    except Exception as e:
        print(f"[analysis count] 실패: {e}")
        return 0
    finally:
        conn.close()


def load_stock_analysis_history(ticker: str, limit: int = 10) -> list[dict]:
    """로컬 SQLite 'analysis_history'에서 해당 티커의 최근 분석 기록을 반환합니다 (오래된→최신 순)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT analysis_time, market, ticker, name, current_price,
                   buy_target, sell_target, stop_loss, rating, long_term_rating,
                   short_term_view_pct, analysis_json
            FROM analysis_history
            WHERE ticker = ?
            ORDER BY id ASC
            """,
            (ticker,)
        )
        rows = cursor.fetchall()
        conn.close()
        
        hits = []
        for r in rows:
            hits.append({
                "분석시간": str(r["analysis_time"] or ""),
                "시장": str(r["market"] or ""),
                "티커": str(r["ticker"] or ""),
                "종목명": str(r["name"] or ""),
                "현재가": str(r["current_price"] or ""),
                "매수구간": str(r["buy_target"] or ""),
                "목표가": str(r["sell_target"] or ""),
                "손절가": str(r["stop_loss"] or ""),
                "등급": str(r["rating"] or ""),
                "중장기등급": str(r["long_term_rating"] or ""),
                "단기전망률": str(r["short_term_view_pct"] or ""),
                "JSON": str(r["analysis_json"] or ""),
            })
            
        return hits[-limit:] if len(hits) > limit else hits
    except Exception as e:
        print(f"Error loading analysis history from SQLite: {e}")
        return []


def _gsheet_backup_save_telegram(token, chat_id):
    """[구글 시트 백업 전용] 텔레그램 설정을 구글 시트에 백업합니다."""
    sh, msg = _get_spreadsheet()
    if not sh: return False
    try:
        headers = ["저장시간", "토큰", "챗아이디"]
        ws = _get_or_create_worksheet(sh, "텔레그램설정", headers)
        ws.clear()
        ws.append_row(headers)
        ws.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            token.strip(),
            chat_id.strip()
        ])
        return True
    except Exception as e:
        print(f"Failed to backup telegram config: {e}")
        return False

def save_telegram_config(token: str, chat_id: str) -> tuple[bool, str]:
    """로컬 SQLite 'telegram_config'에 설정을 즉시 저장하고, 백그라운드 스레드로 구글 시트에 백업합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO telegram_config (key, token, chat_id) VALUES (?, ?, ?)",
            ("main", token.strip(), chat_id.strip())
        )
        conn.commit()
        conn.close()
        
        run_background_backup(_gsheet_backup_save_telegram, token, chat_id)
        return True, "텔레그램 설정이 성공적으로 저장 및 백업 요청되었습니다."
    except Exception as e:
        return False, f"텔레그램 설정 저장 중 로컬 오류 발생: {e}"

def load_telegram_config() -> tuple[str, str]:
    """로컬 SQLite에서 저장된 텔레그램 설정을 불러옵니다. 없으면 환경변수 fallback."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT token, chat_id FROM telegram_config WHERE key = 'main'")
        row = cursor.fetchone()
        conn.close()
        
        if row and row["token"] and row["chat_id"]:
            return str(row["token"]).strip(), str(row["chat_id"]).strip()
    except Exception as e:
        print(f"Error loading telegram config from SQLite: {e}")
        
    # 환경변수 fallback
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    return token, chat_id


# ── 패턴 프로파일 저장/로드 ────────────────────────────────────────────────────

def save_pattern_profile(profile: dict, trade_count: int) -> tuple[bool, str]:
    """학습된 매매 패턴 프로파일을 SQLite에 저장합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """INSERT OR REPLACE INTO pattern_profile (id, profile_json, trade_count, updated_time)
               VALUES (1, ?, ?, ?)""",
            (_json.dumps(profile, ensure_ascii=False), trade_count, now)
        )
        conn.commit()
        conn.close()
        return True, "패턴 프로파일 저장 완료"
    except Exception as e:
        return False, f"패턴 프로파일 저장 오류: {e}"


def load_pattern_profile() -> dict | None:
    """저장된 패턴 프로파일을 불러옵니다. 없으면 None."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT profile_json, trade_count, updated_time FROM pattern_profile WHERE id = 1")
        row = cursor.fetchone()
        conn.close()
        if row and row["profile_json"]:
            data = _json.loads(row["profile_json"])
            data["_trade_count"]   = row["trade_count"]
            data["_updated_time"]  = row["updated_time"]
            return data
        return None
    except Exception as e:
        print(f"Error loading pattern profile: {e}")
        return None


def save_pattern_profile_v2(profile: dict, trade_count: int, source: str) -> tuple[bool, str]:
    """source별(personal/leading/all) 패턴 프로파일을 저장합니다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """INSERT OR REPLACE INTO pattern_profile_v2 (source, profile_json, trade_count, updated_time)
               VALUES (?, ?, ?, ?)""",
            (source, _json.dumps(profile, ensure_ascii=False), trade_count, now)
        )
        conn.commit()
        conn.close()
        return True, f"패턴 프로파일({source}) 저장 완료"
    except Exception as e:
        return False, f"패턴 프로파일 저장 오류: {e}"


def load_pattern_profile_v2(source: str) -> dict | None:
    """source별 패턴 프로파일 로드. 없으면 None."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT profile_json, trade_count, updated_time FROM pattern_profile_v2 WHERE source = ?",
            (source,)
        )
        row = cursor.fetchone()
        conn.close()
        if row and row["profile_json"]:
            data = _json.loads(row["profile_json"])
            data["_trade_count"] = row["trade_count"]
            data["_updated_time"] = row["updated_time"]
            return data
        return None
    except Exception as e:
        print(f"Error loading pattern_profile_v2({source}): {e}")
        return None


def save_agent_daily_issues(issues: list):
    """에이전트가 매일 아침 분석한 핫이슈를 저장 (당일 기존 항목 교체). 최근 20일치만 유지."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("DELETE FROM agent_daily_issues WHERE issue_date = ?", (today,))
        for iss in issues:
            tickers = iss.get("related_tickers", [])
            tickers_str = ",".join(str(t) for t in tickers) if isinstance(tickers, list) else str(tickers)
            cursor.execute(
                """INSERT INTO agent_daily_issues
                   (issue_date, title, theme, sentiment, related_tickers, summary, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (today, iss.get("title", ""), iss.get("theme", ""), iss.get("sentiment", ""),
                 tickers_str, iss.get("summary", ""), now)
            )
        # 20일 이전 데이터 정리
        cursor.execute(
            "DELETE FROM agent_daily_issues WHERE issue_date < date('now', '-20 days')"
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"save_agent_daily_issues error: {e}")


def save_agent_scenario(keyword: str, scenario_obj: dict):
    """에이전트가 자동 생성한 시나리오 1건 저장 (당일+키워드 유니크). 20일 이전 정리."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """INSERT OR REPLACE INTO agent_scenarios (scenario_date, keyword, scenario_json, created_at)
               VALUES (?, ?, ?, ?)""",
            (today, keyword, _json.dumps(scenario_obj, ensure_ascii=False), now)
        )
        cursor.execute("DELETE FROM agent_scenarios WHERE scenario_date < date('now', '-20 days')")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"save_agent_scenario error: {e}")


def load_agent_scenarios(days: int = 1) -> list:
    """최근 N일 에이전트 자동 생성 시나리오 로드 (시나리오 탭 표시용)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT scenario_date, keyword, scenario_json FROM agent_scenarios
                WHERE scenario_date >= date('now', '-{int(days)} days')
                ORDER BY scenario_date DESC, id ASC"""
        )
        rows = cursor.fetchall()
        conn.close()
        out = []
        for r in rows:
            try:
                obj = _json.loads(r["scenario_json"])
                obj["_scenario_date"] = r["scenario_date"]
                obj["_keyword"] = r["keyword"]
                out.append(obj)
            except Exception:
                pass
        return out
    except Exception as e:
        print(f"load_agent_scenarios error: {e}")
        return []


def has_today_agent_scenarios() -> bool:
    """오늘 생성된 에이전트 시나리오가 있는지."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        cursor.execute("SELECT COUNT(*) FROM agent_scenarios WHERE scenario_date = ?", (today,))
        n = cursor.fetchone()[0]
        conn.close()
        return n > 0
    except Exception:
        return False


def has_today_agent_issues() -> bool:
    """오늘 날짜로 분석된 에이전트 이슈가 이미 있는지 확인 (서버 재시작 시 중복 분석 방지)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        cursor.execute("SELECT COUNT(*) FROM agent_daily_issues WHERE issue_date = ?", (today,))
        n = cursor.fetchone()[0]
        conn.close()
        return n > 0
    except Exception as e:
        print(f"has_today_agent_issues error: {e}")
        return False


def load_agent_daily_issues(days: int = 3) -> list:
    """최근 N일 에이전트 핫이슈 로드."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            f"""SELECT issue_date, title, theme, sentiment, related_tickers, summary
                FROM agent_daily_issues
                WHERE issue_date >= date('now', '-{int(days)} days')
                ORDER BY issue_date DESC, id ASC"""
        )
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        print(f"load_agent_daily_issues error: {e}")
        return []


def save_agent_decision(d: dict):
    """AI 에이전트의 매수/매도 판단 1건을 지표와 함께 기록 (학습용)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO agent_decisions
               (decided_at, ticker, name, market, action, confidence, entry_price,
                rsi, ma_aligned, pos_52w, vol_ratio, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             d.get("ticker"), d.get("name"), d.get("market"), d.get("action"),
             int(d.get("confidence", 0) or 0), d.get("entry_price"),
             d.get("rsi"), 1 if d.get("ma_aligned") else 0, d.get("pos_52w"),
             d.get("vol_ratio"), d.get("reason"))
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"save_agent_decision error: {e}")


def update_agent_decision_unrealized(ticker: str, unrealized_pct: float):
    """보유 중(미매도) 종목의 가장 최근 BUY 판단에 '잠정(미실현)' 수익률을 기록한다.
    에이전트 스캔이 어차피 현재가를 계산하므로 추가 네트워크 호출 없이 마크투마켓.
    is_realized=0 인 행만 갱신하므로, 매도로 확정된 행은 건드리지 않는다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """UPDATE agent_decisions
               SET outcome_return = ?, outcome_checked_at = ?
               WHERE id = (
                   SELECT id FROM agent_decisions
                   WHERE ticker = ? AND action='BUY' AND COALESCE(is_realized, 0) = 0
                   ORDER BY decided_at DESC LIMIT 1
               )""",
            (float(unrealized_pct), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), ticker)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"update_agent_decision_unrealized error: {e}")


def load_agent_learning_summary() -> dict:
    """에이전트 자기학습 요약 — 결과가 기록된 BUY 판단들의 조건별 승률.
    다른 AI 기능(스크리너/시나리오)에서도 공용으로 참조 가능.
    """
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        # 결과(outcome_return)가 채워진 BUY 판단 — 매도 확정(is_realized=1) + 보유 중 잠정(is_realized=0)
        cursor.execute(
            """SELECT rsi, ma_aligned, pos_52w, vol_ratio, outcome_return,
                      COALESCE(is_realized, 0) AS is_realized
               FROM agent_decisions
               WHERE action='BUY' AND outcome_return IS NOT NULL"""
        )
        rows = [dict(r) for r in cursor.fetchall()]

        # '확정 거래' 승률은 실제 완료된 AI 거래내역(trade_history)에서 직접 집계 —
        # agent_decisions에 매수행이 없는 거래(과거 매수·정리된 행 등)까지 포함해
        # 화면의 '거래내역'과 정확히 일치시킨다.
        rt_n, rt_wins, rt_sum = 0, 0, 0.0
        try:
            for tr in cursor.execute(
                "SELECT profit_pct, result FROM trade_history WHERE owner='AI_AGENT'"
            ).fetchall():
                tr = dict(tr)
                pct = tr.get("profit_pct")
                is_win = (pct is not None and pct > 0) or ("수익" in str(tr.get("result") or ""))
                rt_n += 1
                rt_wins += 1 if is_win else 0
                rt_sum += float(pct or 0)
        except Exception as _te:
            print(f"[learning] trade_history 집계 오류: {_te}")
        conn.close()

        # 보유 중(미매도) 잠정 표본 수 = agent_decisions의 미확정 BUY 판단
        provisional_n = sum(1 for r in rows if r["is_realized"] == 0)

        realized_block = {
            "realized_trades":   rt_n,
            "realized_win_rate": round(rt_wins / rt_n * 100, 1) if rt_n else None,
            "realized_avg_return": round(rt_sum / rt_n, 2) if rt_n else None,
        }

        if not rows:
            return {"sample": 0, "realized_sample": 0, "provisional_sample": 0,
                    "rules": [], **realized_block}

        wins = [r for r in rows if (r["outcome_return"] or 0) > 0]

        rules = []

        # [v3.112.0] 규칙은 '실현 손익(is_realized=1)'에서만 뽑는다 + 최소 표본 10건.
        # 기존엔 보유 중 잠정치(mark-to-market) 포함 + 표본 3건이면 규칙이 생성돼,
        # 하락장에 물린 보유종목의 잠정 손실이 "이 조건 승률 15~33%" 같은 노이즈 규칙을 만들고
        # 그 규칙이 프롬프트에 주입돼 에이전트가 모든 매수를 기각하는 마비(206스캔 전부 HOLD)를 유발했음.
        rule_rows = [r for r in rows if r["is_realized"] == 1]

        def _bucket_winrate(predicate, label):
            subset = [r for r in rule_rows if predicate(r)]
            if len(subset) < 10:
                return None
            w = sum(1 for r in subset if (r["outcome_return"] or 0) > 0)
            avg = sum(r["outcome_return"] or 0 for r in subset) / len(subset)
            return {"label": label, "count": len(subset),
                    "win_rate": round(w / len(subset) * 100, 1),
                    "avg_return": round(avg, 2)}

        # ⚠️ 지표값이 None인 행은 해당 버킷에서 제외 — (x or 0) 으로 처리하면 None이 0으로
        #    둔갑해 "RSI 40 미만" 같은 '미만' 버킷에 RSI 미수집 종목이 잘못 끼는 버그가 생긴다.
        candidates = [
            (lambda r: r["rsi"] is not None and r["rsi"] < 40, "RSI 40 미만 매수"),
            (lambda r: r["rsi"] is not None and 40 <= r["rsi"] < 60, "RSI 40~60 매수"),
            (lambda r: r["rsi"] is not None and r["rsi"] >= 60, "RSI 60 이상 매수"),
            (lambda r: r["ma_aligned"] == 1, "MA 정배열 매수"),
            (lambda r: r["vol_ratio"] is not None and r["vol_ratio"] >= 2, "거래량 2배+ 매수"),
            (lambda r: r["pos_52w"] is not None and r["pos_52w"] >= 80, "52주 고점권 매수"),
        ]
        for pred, label in candidates:
            res = _bucket_winrate(pred, label)
            if res:
                rules.append(res)
        rules.sort(key=lambda x: x["win_rate"], reverse=True)

        return {
            "sample": len(rows),                       # 학습 표본(agent_decisions): 확정학습 + 보유중 잠정
            "provisional_sample": provisional_n,        # 그중 보유중(미실현) 표본 수
            "overall_win_rate": round(len(wins) / len(rows) * 100, 1),
            "overall_avg_return": round(sum(r["outcome_return"] or 0 for r in rows) / len(rows), 2),
            "rules": rules,
            **realized_block,                           # 확정 거래(trade_history) 승률 — 거래내역과 일치
        }
    except Exception as e:
        print(f"load_agent_learning_summary error: {e}")
        return {"sample": 0, "realized_sample": 0, "provisional_sample": 0, "rules": []}


def save_frgn_inst_snapshot(market: str, rows: list) -> int:
    """외국인·기관 순매수 스냅샷을 오늘 날짜로 저장 (세력 자금 흐름 히스토리).
    rows: [{'종목코드','종목명','외국인순매수','기관순매수'}, ...]. 반환: 저장 건수."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        n = 0
        for r in rows:
            code = str(r.get("종목코드", "")).strip()
            if not code:
                continue
            frgn = int(r.get("외국인순매수", 0) or 0)
            orgn = int(r.get("기관순매수", 0) or 0)
            cursor.execute(
                """INSERT OR REPLACE INTO frgn_inst_snapshots
                   (snapshot_date, market, ticker, name, frgn_ntby, orgn_ntby, combined, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (today, market, code, str(r.get("종목명", code)), frgn, orgn, frgn + orgn, now)
            )
            n += 1
        conn.commit()
        conn.close()
        return n
    except Exception as e:
        print(f"save_frgn_inst_snapshot error: {e}")
        return 0


def load_frgn_inst_snapshot_dates(limit: int = 10) -> list:
    """저장된 수급 스냅샷 날짜 목록 (최신순)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT snapshot_date FROM frgn_inst_snapshots ORDER BY snapshot_date DESC LIMIT ?",
            (limit,)
        )
        dates = [r["snapshot_date"] for r in cursor.fetchall()]
        conn.close()
        return dates
    except Exception:
        return []


def load_frgn_inst_snapshot(snapshot_date: str, market: str | None = None) -> list:
    """특정 날짜의 수급 스냅샷 로드 (combined 내림차순)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        if market:
            cursor.execute(
                """SELECT * FROM frgn_inst_snapshots WHERE snapshot_date=? AND market=?
                   ORDER BY combined DESC""", (snapshot_date, market))
        else:
            cursor.execute(
                """SELECT * FROM frgn_inst_snapshots WHERE snapshot_date=?
                   ORDER BY combined DESC""", (snapshot_date,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        print(f"load_frgn_inst_snapshot error: {e}")
        return []


def load_inst_streak(tickers: list, window: int = 5) -> dict:
    """최근 window개 스냅샷일 중 기관 순매수/순매도 일수 (v3.213.0 '기관 꾸준히 매수' 배지).
    10-27 검증: 3일+ 순매수 종목은 10일 뒤 시장 대비 52%(하락 구간 62%), 3일+ 순매도는 42%.
    스냅샷은 외국인 매매 상위 60종목/시장이라 목록에 없는 날은 0으로 본다. 최신 스냅샷이 7일 넘게 묵으면 빈 결과."""
    tks = [str(t).strip() for t in tickers if str(t).strip().isdigit()]
    if not tks:
        return {}
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute("SELECT DISTINCT snapshot_date FROM frgn_inst_snapshots ORDER BY snapshot_date DESC LIMIT ?", (int(window),))
        dates = [r["snapshot_date"] for r in cur.fetchall()]
        if not dates or dates[0] < (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d"):
            conn.close(); return {}
        q = ",".join("?" * len(dates)); qt = ",".join("?" * len(tks))
        cur.execute(f"""SELECT ticker, orgn_ntby FROM frgn_inst_snapshots
                        WHERE snapshot_date IN ({q}) AND ticker IN ({qt})""", dates + tks)
        out: dict = {}
        for r in cur.fetchall():
            o = out.setdefault(r["ticker"], {"buy_days": 0, "sell_days": 0})
            v = r["orgn_ntby"] or 0
            if v > 0: o["buy_days"] += 1
            elif v < 0: o["sell_days"] += 1
        conn.close()
        for o in out.values():
            o["window"] = len(dates); o["latest"] = dates[0]
        return out
    except Exception as e:
        print(f"load_inst_streak error: {e}")
        return {}


def load_cumulative_supply(days: int = 20, market: str | None = None, top_n: int = 15) -> dict:
    """기간 누적 세력(외국인·기관) 매집 TOP — 최근 days일 합산 순매수 + 매집 지속일.
    오늘 하루가 아니라 '일정 기간 동안 꾸준히 사 모은' 종목을 본다."""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")
        where = "WHERE snapshot_date >= ?"
        params = [cutoff]
        if market:
            where += " AND market = ?"; params.append(market)
        cur.execute(
            f"""SELECT ticker, MAX(name) AS name, MAX(market) AS market,
                       SUM(combined)  AS combined_sum,
                       SUM(frgn_ntby) AS frgn_sum,
                       SUM(orgn_ntby) AS orgn_sum,
                       SUM(CASE WHEN combined > 0 THEN 1 ELSE 0 END) AS buy_days,
                       COUNT(*) AS days_seen
                FROM frgn_inst_snapshots
                {where}
                GROUP BY ticker
                HAVING combined_sum > 0
                ORDER BY combined_sum DESC
                LIMIT ?""",
            (*params, int(top_n))
        )
        rows = [dict(r) for r in cur.fetchall()]
        # 실제 데이터가 덮는 날짜 범위
        cur.execute(f"SELECT MIN(snapshot_date) AS s, MAX(snapshot_date) AS e, COUNT(DISTINCT snapshot_date) AS d FROM frgn_inst_snapshots {where}", params)
        rng = dict(cur.fetchone() or {})
        conn.close()
        return {"days": days, "market": market or "ALL", "items": rows,
                "period": f"{rng.get('s','')} ~ {rng.get('e','')}", "trading_days": rng.get("d", 0)}
    except Exception as e:
        print(f"load_cumulative_supply error: {e}")
        return {"days": days, "items": [], "error": str(e)}


def detect_abnormal_supply(lookback_days: int = 20, z_threshold: float = 2.0,
                           min_history: int = 3, top_n: int = 12) -> dict:
    """'제 덩치에 비해 비정상적으로 갑자기 세력이 몰린' 종목 탐지.

    순매수 절대금액 상위(대형주 편중)가 아니라, 각 종목을 자기 자신의 과거 대비 정규화한다.
    - surge(급증): 과거 min_history일 이상 이력이 있고, 오늘 순매수가 자기 평균+표준편차 대비
      z-score>=z_threshold 로 튀어오른 종목. (조용하던 종목에 갑자기 세력 유입)
    - new_entrant(신규 급습): 최근 lookback_days간 상위권에 없다가 오늘 처음 강하게 등장한 종목.
    2거래일 이상 스냅샷이 쌓여야 동작."""
    try:
        import statistics
        conn = get_db_conn(); cur = conn.cursor()
        cutoff = (datetime.now() - timedelta(days=int(lookback_days))).strftime("%Y-%m-%d")
        cur.execute(
            """SELECT snapshot_date, ticker, name, market, combined
               FROM frgn_inst_snapshots
               WHERE snapshot_date >= ?
               ORDER BY snapshot_date ASC""", (cutoff,))
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        if not rows:
            return {"available": False, "reason": "수급 스냅샷 데이터가 없습니다.", "surge": [], "new_entrant": []}
        dates = sorted({r["snapshot_date"] for r in rows})
        if len(dates) < 2:
            return {"available": False, "reason": "스냅샷 2거래일 이상 필요 — 매일 자동 적재 중입니다.",
                    "have_dates": dates, "surge": [], "new_entrant": []}
        today = dates[-1]
        # 종목별 (날짜→combined) 시계열
        series: dict = {}
        meta: dict = {}
        for r in rows:
            tk = r["ticker"]
            series.setdefault(tk, {})[r["snapshot_date"]] = int(r["combined"] or 0)
            meta[tk] = {"name": r["name"], "market": r["market"]}
        surge, new_entrant = [], []
        for tk, by_date in series.items():
            today_val = by_date.get(today)
            if today_val is None or today_val <= 0:
                continue  # 오늘 순매수(유입)만 대상 — 이탈은 별도 기능이 담당
            prior = [v for d, v in by_date.items() if d != today]
            name = meta[tk]["name"]; market = meta[tk]["market"]
            if len(prior) < min_history:
                # 이력이 거의 없는데 오늘 강하게 등장 → 신규 급습 후보
                new_entrant.append({
                    "ticker": tk, "name": name, "market": market,
                    "today": today_val, "days_seen_before": len(prior),
                })
                continue
            mean = statistics.mean(prior)
            sd = statistics.pstdev(prior)
            if sd <= 0:
                continue
            z = (today_val - mean) / sd
            if z >= z_threshold:
                surge.append({
                    "ticker": tk, "name": name, "market": market,
                    "today": today_val, "baseline_avg": round(mean),
                    "zscore": round(z, 1),
                    "multiple": round(today_val / mean, 1) if mean > 0 else None,
                    "days_seen_before": len(prior),
                })
        surge.sort(key=lambda x: x["zscore"], reverse=True)
        new_entrant.sort(key=lambda x: x["today"], reverse=True)
        return {"available": True, "today": today, "lookback_days": lookback_days,
                "trading_days": len(dates), "z_threshold": z_threshold,
                "surge": surge[:top_n], "new_entrant": new_entrant[:top_n]}
    except Exception as e:
        print(f"detect_abnormal_supply error: {e}")
        return {"available": False, "error": str(e), "surge": [], "new_entrant": []}


def save_sector_flow_snapshot(snapshot_date: str, rows: list) -> int:
    """특정 날짜의 섹터별 수급 집계를 저장(교체). rows: [{sector, frgn_sum, orgn_sum, combined_sum, stock_count}]."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("DELETE FROM sector_flow_snapshots WHERE snapshot_date=?", (snapshot_date,))
        n = 0
        for r in rows:
            cursor.execute(
                """INSERT INTO sector_flow_snapshots
                   (snapshot_date, sector, frgn_sum, orgn_sum, combined_sum, stock_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (snapshot_date, str(r.get("sector", "")), int(r.get("frgn_sum", 0) or 0),
                 int(r.get("orgn_sum", 0) or 0), int(r.get("combined_sum", 0) or 0),
                 int(r.get("stock_count", 0) or 0), now)
            )
            n += 1
        conn.commit()
        conn.close()
        return n
    except Exception as e:
        print(f"save_sector_flow_snapshot error: {e}")
        return 0


def load_sector_flow_dates(limit: int = 30) -> list:
    """섹터 흐름 스냅샷 날짜 목록 (최신순)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT snapshot_date FROM sector_flow_snapshots ORDER BY snapshot_date DESC LIMIT ?", (limit,))
        dates = [r["snapshot_date"] for r in cursor.fetchall()]
        conn.close()
        return dates
    except Exception:
        return []


def load_sector_flow_snapshot(snapshot_date: str) -> list:
    """특정 날짜 섹터 흐름 (combined_sum 내림차순)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sector_flow_snapshots WHERE snapshot_date=? ORDER BY combined_sum DESC", (snapshot_date,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        print(f"load_sector_flow_snapshot error: {e}")
        return []


def load_sector_flow_series(sector: str | None = None, limit_days: int = 14) -> list:
    """최근 N일 섹터 흐름 시계열 (날짜 오름차순). sector 지정 시 해당 섹터만."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        dates = [r["snapshot_date"] for r in cursor.execute(
            "SELECT DISTINCT snapshot_date FROM sector_flow_snapshots ORDER BY snapshot_date DESC LIMIT ?", (limit_days,)).fetchall()]
        if not dates:
            conn.close()
            return []
        oldest = min(dates)
        if sector:
            cursor.execute("SELECT * FROM sector_flow_snapshots WHERE snapshot_date>=? AND sector=? ORDER BY snapshot_date ASC", (oldest, sector))
        else:
            cursor.execute("SELECT * FROM sector_flow_snapshots WHERE snapshot_date>=? ORDER BY snapshot_date ASC, combined_sum DESC", (oldest,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        print(f"load_sector_flow_series error: {e}")
        return []


def save_scenario_stocks(scenario_keyword: str, scenario_title: str, stocks: list):
    """시나리오에 등장한 종목들을 DB에 저장 (중복 키워드+티커는 갱신 안 함, 첫 등장만 기록)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 테마 이름표는 이슈 단위다 — 종목 루프 밖에서 한 번만 분류한다.
        try:
            from theme_taxonomy import classify_theme, ticker_sector
            theme_id = classify_theme(scenario_keyword or "", scenario_title or "")
        except Exception:
            theme_id, ticker_sector = None, (lambda _t: None)
        quote_targets: list = []   # (row id, ticker) — 저장 직후 등장 순간 시세를 붙인다
        for s in stocks:
            ticker = str(s.get("ticker") or s.get("code") or "").strip()
            name = str(s.get("name") or ticker).strip()
            role = str(s.get("role") or s.get("type") or "").strip()
            horizon = str(s.get("horizon") or "").strip()
            # 확률 보정용 — 이 종목을 낳은 시나리오의 확률·분기(A/B). 없으면 NULL.
            try:
                prob_pct = int(round(float(s.get("probability_pct")))) if s.get("probability_pct") is not None else None
            except (TypeError, ValueError):
                prob_pct = None
            sc_label = str(s.get("scenario_label") or "").strip() or None
            sc_dir = str(s.get("market_direction") or "").strip() or None
            if not ticker:
                continue
            # [코드 검증 v3.196.0] AI가 종목코드를 틀리게 적는다 — 이름이 상장 목록에 있고
            # 코드가 다른 종목을 가리키면 이름 기준으로 고친다. 소급 교정 1,014행(569종목)의
            # 재발 방지용. 사명 변경(이름이 목록에 없음)은 손대지 않는다. 자세한 근거는
            # `_resolve_kr_ticker` 주석.
            # [미국 v3.198.0] 티커 자리에 종목이 아닌 값이 오면 **기록하지 않는다.**
            #   실측(미국 픽 2,234행): 54종 62행이 '미상장'·'비상장'·'미정'·'없음'·'N/A' 등으로,
            #   AI가 비상장 회사(한화세미텍·에임드바이오·스페이스X·두나무·화웨이)를 픽으로
            #   낸 것이다. 투자도 추적도 원리적으로 불가능한데, 추적기가 매일 이 값으로
            #   yfinance를 두드리고 있었다("['비상장'] possibly delisted" 로그).
            #   분모 보존 원칙의 예외다 — 애초에 종목이 아니라 분모가 될 수 없다.
            if _is_non_ticker(ticker):
                print(f"[scenario] 비상장·자리표시자 픽 제외: {name} (티커 자리='{ticker}')")
                continue
            # 시장 판정은 정규화 뒤에 한다 [v3.199.0] — 접미사(.T·.HK)까지 보고
            # 'kr'/'us'/'jp'/'hk'... 를 돌려준다. 종전 한 줄 규칙("영문 포함이면 us")은
            # 해외 상장을 전부 미국으로 만들어 S&P500을 기준선으로 쓰게 했다.
            market = "kr" if str(ticker).strip().isdigit() else "us"
            try:
                if market == "kr":
                    fixed = _resolve_kr_ticker(name, ticker)
                else:
                    fixed = _normalize_us_ticker(ticker)   # BRK.B → BRK-B 등 표기만
                if fixed:
                    print(f"[scenario] 종목코드 교정: {name} {ticker} → {fixed}")
                    ticker = fixed
            except Exception:
                pass
            market = resolve_market(ticker)
            if market == "unknown":
                print(f"[scenario] 시장 판정 불가 픽 제외: {name} (티커='{ticker}')")
                continue
            # 국내로 판정됐는데 접미사가 붙어 있으면 뗀다 — AI가 `005930.KS`로 적는 경우가 있고,
            # 그대로 두면 시장은 kr로 맞는데 FDR 조회가 `005930.KS`로 나가 실패한다.
            if market == "kr" and "." in ticker:
                ticker = ticker.split(".", 1)[0].zfill(6)
            cursor.execute(
                """SELECT id FROM scenario_stocks WHERE scenario_keyword=? AND ticker=?""",
                (scenario_keyword, ticker)
            )
            if cursor.fetchone():
                continue
            cursor.execute(
                """INSERT INTO scenario_stocks
                   (scenario_keyword, scenario_title, ticker, name, market, role, horizon, captured_at, updated_at,
                    probability_pct, scenario_label, theme_id, sector, market_direction)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (scenario_keyword, scenario_title, ticker, name, market, role, horizon, now, now,
                 prob_pct, sc_label, theme_id, ticker_sector(ticker), sc_dir)
            )
            if market in ("kr", "us"):
                quote_targets.append((cursor.lastrowid, ticker))
                # 상황 기록(v3.233.0) — 등장 순간의 공시·뉴스·토론방 분위기. 메모리 큐만, DB는 나중에 별도 연결.
                try:
                    import situation_log as _sl
                    _sl.enqueue("scenario", ticker, name, market, ref=f"{role}·{scenario_title}")
                except Exception:
                    pass
            # 자체 ML 학습 샘플로도 기록 (피해=하락기대는 제외, 상승 기대 종목만)
            # ⚠️ cursor를 넘겨야 한다 — 여기는 이미 INSERT로 쓰기 트랜잭션이 열린 지점이라
            #    별도 커넥션을 열면 자기 락을 자기가 기다리는 데드락이 된다(v3.156.0).
            #    실측: 리서치 워처가 15건 등록할 때 log_ml_sample이 14건 연속 실패했고,
            #    그 동안 DB 전체 쓰기가 막혀 즐겨찾기 추가까지 실패했다.
            if role != "피해":
                try:
                    log_ml_sample("scenario", ticker, name, market, None, cur=cursor)
                except Exception:
                    pass
        conn.commit()
        conn.close()
        if quote_targets:
            # 시세 조회는 네트워크라 저장 트랜잭션 밖, 별도 스레드에서 한다 — 시나리오 생성을
            # 기다리게 하지 않는다. 몇 초 늦어도 '등장 순간'으로 충분히 가깝다.
            threading.Thread(target=_capture_scenario_quotes, args=(quote_targets,),
                             daemon=True).start()
    except Exception as e:
        print(f"save_scenario_stocks error: {e}")


def _capture_scenario_quotes(targets: list) -> None:
    """[v3.203.0] 시나리오 등장 순간의 시세를 `quote_price`에 남긴다.

    추적 job이 '장중 등장' 행의 진입가로 쓴다(ai_engine._scenario_entry). 장이 닫혀 있을 때
    받은 시세는 직전 종가일 뿐이라 거기서 쓰지 않는다 — 그런 행은 시가 기준으로 간다.
    실패하면 남기지 않는다. 그 행은 종전처럼 그날 종가 기준(basis='close')이 된다.
    """
    try:
        from toss_api import get_quotes
        syms = sorted({tk for _, tk in targets})
        px: dict = {}
        for i in range(0, len(syms), 200):   # 토스 한 번에 최대 200종목
            px.update(get_quotes(syms[i:i + 200]))
        at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ups = [(px[tk][0], at, px[tk][1] or None, rid) for rid, tk in targets if px.get(tk)]
        if not ups:
            return
        conn = get_db_conn()
        conn.executemany(
            "UPDATE scenario_stocks SET quote_price = ?, quote_at = ?, quote_ts = ? "
            "WHERE id = ? AND quote_price IS NULL", ups)
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[scenario] 등장 시세 저장 실패: {e}")


def _resolve_kr_ticker(name: str, ticker: str) -> str | None:
    """종목명으로 올바른 국내 종목코드를 찾는다. 교정이 필요 없으면 None.

    [왜 필요한가 — v3.196.0] AI가 종목코드를 틀리게 적는다. 실측(2026-09-29, 국내 픽 9,682행):
      · 존재하지 않는 코드 701행(7.2%) → 시세 조회 실패 → 승률 통계에서 조용히 탈락
      · **다른 회사의 코드 493행(5.1%)** → 그중 335행은 이미 엉뚱한 종목 주가로 승률이 계산됨

    실제 사례: '고려아연'에 005490(POSCO홀딩스) · 'LS'에 006220(제주은행) ·
    'LG씨엔에스'에 032830(삼성생명) · '동국씨엠'에 000720(현대건설).
    측정만 망치는 게 아니라 `load_scenario_stocks_set`의 재료도 오염된다 —
    제주은행이 'LS' 재료를 갖게 되고, 그 상태로 매수 게이트를 통과할 수 있다.

    ⚠️ 사명 변경은 교정하지 않는다(439행). POSCO홀딩스/포스코홀딩스, NAVER/네이버,
       LIG넥스원→LIG디펜스앤에어로스페이스는 **같은 회사**다. 이름이 목록에 없으면
       손대지 않는 것이 그 구분이다 — 목록에 있는 이름이 다른 코드를 가리킬 때만 고친다.
    """
    nm = str(name or "").strip()
    tk = str(ticker or "").strip()
    if not nm or not tk or any(c.isalpha() for c in tk):
        return None                      # 미국 종목·빈 값은 대상이 아니다
    try:
        from data_kr import get_kr_name_to_code_map
        n2c = get_kr_name_to_code_map() or {}
    except Exception:
        return None
    hit = n2c.get(nm) or n2c.get(nm.replace(" ", ""))
    if not hit:
        return None                      # 목록에 없는 이름 = 사명 변경·비상장 → 그대로 둔다
    correct = str(hit.get("code") or "").zfill(6)
    return correct if (correct and correct != tk.zfill(6)) else None


# 티커 자리에 들어온 '종목이 아닌 값' — AI가 비상장 회사를 픽으로 낼 때 쓰는 표현들.
# 실측(2026-09-29, 미국 픽 2,234행): 54종 62행. 한화세미텍(18행)·에임드바이오(17)·
# 에이로봇(9)·레메디(5)·두나무·화웨이·스페이스X — **전부 비상장이라 추적이 원리적으로 불가능**하다.
# 추적기가 매일 이 값으로 yfinance를 두드리고 있었다("['비상장'] possibly delisted" 로그).
_NON_TICKER_VALUES = {
    "N/A", "NA", "NONE", "TBD", "-", "--", "?", "UNKNOWN", "PRIVATE", "UNLISTED",
}


def _is_non_ticker(ticker: str) -> bool:
    """티커 자리 값이 종목 식별자가 아닌가 (한글·자리표시자·문장)."""
    tk = str(ticker or "").strip()
    if not tk:
        return True
    if any("가" <= ch <= "힣" for ch in tk):   # 한글이 섞이면 티커가 아니다
        return True
    if tk.upper() in _NON_TICKER_VALUES:
        return True
    # 환율·선물 심볼은 주식이 아니다 — 'EUR/USD'·'JPY/USD'·'GC=F'(금 선물) 실측.
    # 사거나 팔 수 있는 종목이 아니라 픽으로서 의미가 없고, 벤치마크 비교도 성립하지 않는다.
    if "/" in tk or "=" in tk:
        return True
    # 공백이 있으면 문장이다. 길이 상한은 12 — 거래소 접미사가 붙으면 9자가 된다
    # (`005930.KS`·`000001.SS`). 8자로 두면 멀쩡한 해외·국내 접미사 표기가 잘려나간다.
    return bool(" " in tk) or len(tk) > 12


def _normalize_us_ticker(ticker: str) -> str | None:
    """미국 티커 표기 정규화. 바꿀 게 없으면 None.

    [왜] 클래스주를 AI는 `BRK.B`로 적는데 yfinance는 `BRK-B`만 받는다 — 실측으로
    `BRK.B`는 빈 결과, `BRK-B`는 정상이다. 점 하나 때문에 추적이 통째로 실패하고 있었다.

    ⚠️ 상장 목록으로 유효성을 판정하지 말 것. FDR의 미국 리스팅(7,082종)에는 ETF와 ADR이
       빠져 있어 SPY·GLD·BRK-B·RHHBY가 전부 '없는 종목'으로 나온다(실측). 실제 시세 조회가
       유일한 판정 수단이고, 조회 실패는 `mom5_attempts`로 접는다.
    ⚠️ 이름→티커 자동 교정도 하지 말 것. `us_kr_names.US_KR_NAME_MAP`은 커버리지가
       108/548종인데다 그 자체에 오류가 있었다(`"Eaton"`이 티커 자리에 들어가 ETN을
       'EATON'으로 교정하려 했다 — v3.198.0에서 그 항목을 고쳤다). 맵을 믿고 자동 교정하면
       멀쩡한 티커를 깨뜨린다.
    ⚠️ 점을 무조건 하이픈으로 바꾸면 **해외 거래소 표기를 깨뜨린다.** yfinance에서
       `8035.T`(도쿄일렉트론)·`1211.HK`(BYD)·`2222.SR`(아람코)는 점이 맞는 형태다.
       그래서 '영문 1~4자 + 점 + 한 글자'(미국 클래스주)만 고친다 — 숫자로 시작하는
       해외 상장이나 두 글자 접미사(.HK·.TO)는 손대지 않는다.
    """
    import re as _re
    tk = str(ticker or "").strip().upper()
    if not tk or _is_non_ticker(tk):
        return None
    if _re.fullmatch(r"[A-Z]{1,4}\.[A-Z]", tk):
        fixed = tk.replace(".", "-")
        return fixed if fixed != str(ticker or "").strip() else None
    return tk if tk != str(ticker or "").strip() else None   # 대문자화만 필요한 경우


# ── 시장 판정 (v3.199.0) ────────────────────────────────────────────────────
# [왜] 종전 규칙은 `market = "us" if 영문 포함 else "kr"` 한 줄이었다. 그래서 AI가 낸
# 해외 상장 심볼이 전부 미국으로 분류됐다 — `8035.T`(도쿄일렉트론)·`1211.HK`(BYD)·
# `2222.SR`(사우디 아람코)가 **S&P500을 기준선으로** 평가되고 있었다(실측 5행).
# 왕복 비용도 어긋났다: 승률 판정의 `_FEE`가 `ticker GLOB '[0-9]*'`로 국내를 가리는데
# `8035.T`는 숫자로 시작해 **국내 수수료 0.21%**가 매겨졌다.
#
# ⚠️ 영향 범위는 지금 5행뿐이다. 과장하지 말 것 — 이걸 고치는 이유는 규모가 아니라
#    AI가 해외 심볼을 계속 낼 것이고, 틀린 기준선은 조용히 틀리기 때문이다.
_SUFFIX_MARKET = {
    "T": "jp", "JP": "jp",            # 도쿄
    "HK": "hk",                        # 홍콩
    "SR": "sa",                        # 사우디(타다울)
    "SS": "cn", "SZ": "cn",            # 상하이·선전
    "DE": "de", "F": "de",             # 독일
    "L": "uk",                         # 런던
    "TO": "ca", "V": "ca",             # 토론토
    "AX": "au",                        # 호주
    "PA": "fr", "AS": "nl", "MI": "it", "MC": "es", "SW": "ch",
    "TW": "tw", "TWO": "tw",
    "KS": "kr", "KQ": "kr",            # 국내 (접미사가 붙어 들어오는 경우)
}

# 시장별 왕복 비용(%) — 국내 0.21(수수료+거래세), 그 외는 0.15를 기본값으로 둔다.
# 해외 각국의 실제 비용을 따로 조사하지 않았다. 0.15는 미국 기준의 유용한 근사치이고,
# 이 값이 승률 판정의 문턱이 되므로 나중에 시장별로 정교화할 여지가 있다.
_MARKET_FEE = {"kr": 0.21}
_DEFAULT_FEE = 0.15


def resolve_market(ticker: str) -> str:
    """티커에서 시장 코드를 판정한다 — 'kr' | 'us' | 'jp' | 'hk' | ... | 'unknown'.

    판정 순서: 거래소 접미사(.T·.HK) → 6자리 숫자(국내) → 영문 티커(미국).
    종목이 아닌 값은 'unknown'을 돌려준다(환율·선물·자리표시자).
    """
    tk = str(ticker or "").strip().upper()
    if not tk or _is_non_ticker(tk):
        return "unknown"
    if "." in tk:
        suffix = tk.rsplit(".", 1)[-1]
        # 미국 클래스주(BRK.B)는 접미사가 한 글자 알파벳인데 시장 접미사와 겹친다
        # (.T=도쿄, .V=토론토, .F=독일). 앞부분이 숫자면 해외 상장, 영문이면 미국 클래스주로 본다.
        base = tk.rsplit(".", 1)[0]
        if len(suffix) == 1 and not base.isdigit():
            return "us"
        return _SUFFIX_MARKET.get(suffix, "unknown")
    if tk.isdigit():
        return "kr" if len(tk) <= 6 else "unknown"
    return "us"


def normalize_ticker(ticker: str) -> str:
    """시장에 맞는 표준 표기로 정규화한다 — 국내는 6자리 숫자, 그 외는 대문자.

    `005930.KS` → `005930` (국내는 접미사를 떼야 FDR 조회가 된다),
    `brk.b` → `BRK-B`, `8035.t` → `8035.T`.
    """
    tk = str(ticker or "").strip()
    mkt = resolve_market(tk)
    if mkt == "kr":
        base = tk.split(".", 1)[0]
        return base.zfill(6) if base.isdigit() else base.upper()
    return (_normalize_us_ticker(tk) or tk.strip().upper())


def market_fee(market: str) -> float:
    """시장별 왕복 비용(%)."""
    return _MARKET_FEE.get(str(market or "").lower(), _DEFAULT_FEE)


def repair_scenario_tickers(dry_run: bool = True) -> dict:
    """[v3.196.0] 잘못된 종목코드를 이름 기준으로 교정한다.

    측정값(가격·수익률·벤치마크·mom5)은 **NULL로 되돌린다.** 엉뚱한 종목 주가로 계산된
    값을 남겨두면 승률이 계속 오염된다 — 지우면 추적 job이 올바른 종목으로 다시 잰다.

    dry_run=True(기본)면 무엇을 바꿀지만 돌려준다.
    """
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        cur.execute("""SELECT id, ticker, name, d7_return FROM scenario_stocks""")
        rows = [dict(r) for r in cur.fetchall()]
        cache: dict[tuple, str | None] = {}
        fixes, samples, had_measure = [], {}, 0
        for r in rows:
            key = (r.get("name") or "", r.get("ticker") or "")
            if key not in cache:
                # 국내는 이름으로 코드를 재해결하고, 미국은 표기만 정규화한다(BRK.B → BRK-B).
                # 미국은 신뢰할 이름→티커 맵이 없어 재해결을 하지 않는다 — 상세는
                # `_normalize_us_ticker` 주석.
                cache[key] = (_resolve_kr_ticker(key[0], key[1])
                              if str(key[1]).strip().isdigit()
                              else _normalize_us_ticker(key[1]))
            correct = cache[key]
            if not correct:
                continue
            fixes.append((correct, r["id"]))
            if r.get("d7_return") is not None:
                had_measure += 1
            samples.setdefault(key, [0, correct])
            samples[key][0] += 1

        out = {
            "rows_to_fix": len(fixes),
            "tickers_to_fix": len(samples),
            "measured_rows_reset": had_measure,
            "samples": [{"name": k[0], "wrong": k[1], "correct": v[1], "rows": v[0]}
                        for k, v in sorted(samples.items(), key=lambda x: -x[1][0])[:15]],
            "dry_run": dry_run,
        }
        # 종목이 아닌 값(비상장 자리표시자)은 추적 대상에서 즉시 뺀다 — 실패 5회를
        # 기다릴 이유가 없다. 행은 남긴다(AI가 비상장을 픽으로 내는 빈도의 기록이다).
        # 교정 대상이 없어도 이 정리는 실행돼야 하므로 조기 반환보다 앞에 둔다.
        _RETIRE_SQL = (
            "UPDATE scenario_stocks SET track_attempts = 99, mom5_attempts = 99 "
            "WHERE COALESCE(track_attempts, 0) < 99 AND ("
            "  ticker IS NULL OR trim(ticker) = '' OR ticker LIKE '% %'"
            "  OR length(ticker) > 12 OR upper(trim(ticker)) IN ('N/A','NA','NONE','TBD','-','--','?')"
            "  OR ticker LIKE '%/%' OR ticker LIKE '%=%'"
            "  OR ticker GLOB '*[가-힣]*')"
        )
        if dry_run:
            cur.execute(_RETIRE_SQL.replace(
                "UPDATE scenario_stocks SET track_attempts = 99, mom5_attempts = 99 ",
                "SELECT COUNT(*) FROM scenario_stocks "))
            out["non_ticker_to_retire"] = (cur.fetchone() or [0])[0]
            return out
        cur.execute(_RETIRE_SQL)
        out["non_ticker_retired"] = cur.rowcount or 0
        conn.commit()

        # market 컬럼 재계산 [v3.199.0] — 과거 값은 "영문 포함이면 us" 규칙으로 쓰여
        # 8035.T(도쿄)·1211.HK(홍콩)가 미국으로 들어가 있다. 기준선·비용이 여기서 갈린다.
        cur.execute("SELECT DISTINCT ticker, market FROM scenario_stocks")
        mk_fixes = []
        for r in cur.fetchall():
            want = resolve_market(r["ticker"])
            if want != "unknown" and want != str(r["market"] or ""):
                mk_fixes.append((want, r["ticker"]))
        if mk_fixes:
            cur.executemany("UPDATE scenario_stocks SET market = ? WHERE ticker = ?", mk_fixes)
            conn.commit()
        out["market_relabeled"] = len(mk_fixes)

        if not fixes:
            return out

        cur.executemany(
            """UPDATE scenario_stocks
               SET ticker = ?,
                   captured_price = NULL,
                   d1_price = NULL, d3_price = NULL, d7_price = NULL,
                   d20_price = NULL, d60_price = NULL,
                   d1_return = NULL, d3_return = NULL, d7_return = NULL,
                   d20_return = NULL, d60_return = NULL,
                   bench_d1_return = NULL, bench_d3_return = NULL, bench_d7_return = NULL,
                   bench_d20_return = NULL, bench_d60_return = NULL,
                   mom5_at_capture = NULL, mom5_attempts = 0,
                   sector = NULL
               WHERE id = ?""",
            fixes,
        )
        conn.commit()
        out["applied"] = len(fixes)
        return out
    except Exception as e:
        return {"error": str(e)}
    finally:
        conn.close()


def backfill_scenario_themes(force: bool = False) -> dict:
    """[테마 이름표 v3.194.0] 기존 scenario_stocks 행에 theme_id·sector를 소급 적용한다.

    규칙 기반 분류라 과금 0원이고, 사전을 손볼 때마다 force=True로 다시 돌리면 된다.
    이걸 돌려야 이미 쌓인 1만여 건이 학습 재료가 된다 — 새 데이터를 기다릴 필요가 없다.

    force=False: theme_id가 비어 있는 행만 (매일 돌려도 싼 경로)
    force=True : 전량 재분류 (사전을 고친 직후 한 번)
    """
    try:
        from theme_taxonomy import classify_theme, ticker_sector
    except Exception as e:
        return {"ok": False, "error": f"theme_taxonomy 로드 실패: {e}"}

    conn = get_db_conn()
    cur = conn.cursor()
    try:
        where = "" if force else " WHERE theme_id IS NULL OR sector IS NULL"
        cur.execute(f"SELECT id, scenario_keyword, scenario_title, ticker FROM scenario_stocks{where}")
        rows = [dict(r) for r in cur.fetchall()]

        # 같은 이슈 문장이 수십 행에 걸쳐 반복되므로 분류 결과를 문장 단위로 캐시한다.
        cache: dict[tuple, str | None] = {}
        updates, matched = [], 0
        for r in rows:
            key = (r.get("scenario_keyword") or "", r.get("scenario_title") or "")
            if key not in cache:
                cache[key] = classify_theme(key[0], key[1])
            tid = cache[key]
            if tid:
                matched += 1
            updates.append((tid, ticker_sector(r.get("ticker")), r["id"]))

        cur.executemany("UPDATE scenario_stocks SET theme_id = ?, sector = ? WHERE id = ?", updates)
        conn.commit()

        cur.execute("SELECT COUNT(*), COUNT(theme_id), COUNT(sector) FROM scenario_stocks")
        tot, with_theme, with_sector = cur.fetchone()[:3]
        return {
            "ok": True,
            "scanned": len(rows),
            "issues": len(cache),
            "matched": matched,
            "total_rows": tot,
            "theme_coverage_pct": round((with_theme or 0) / tot * 100, 1) if tot else 0,
            "sector_coverage_pct": round((with_sector or 0) / tot * 100, 1) if tot else 0,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        conn.close()


def backfill_scenario_directions() -> dict:
    """[실측 적중률 v3.212.0] market_direction이 빈 메인 시나리오 행을 날짜별 시나리오 로그로 채운다.

    종목 행에는 라벨(A/B)만 있고 방향은 없었다. 로그의 이슈 제목·라벨로 되짚는다 —
    저장 키가 `[메인] {이슈 제목}`이라 같은 규칙으로 맞춘다. 과금 0원, 매일 돌려도 싸다.
    로그가 없는 날(캐시만 쓴 날)은 못 채운다 — 모르는 방향을 지어내지 않는다."""
    import json as _json
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        dmap: dict[tuple, str] = {}
        cur.execute("SELECT data_json FROM daily_market_log WHERE kind='scenarios'")
        blobs = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT data_json FROM ai_cache WHERE cache_key='market_scenarios_latest'")
        blobs += [r[0] for r in cur.fetchall()]
        for js in blobs:
            try:
                o = _json.loads(js) if isinstance(js, str) else (js or {})
            except Exception:
                continue
            for iss in (o.get("issues") or []) if isinstance(o, dict) else []:
                title = str(iss.get("title") or "메인시나리오").strip()
                for sc in iss.get("scenarios") or []:
                    lab = str(sc.get("label") or "").strip()
                    d = str(sc.get("market_direction") or "").strip()
                    if lab and d:
                        dmap[(f"[메인] {title}", lab)] = d
        cur.execute("""SELECT id, scenario_keyword, scenario_label FROM scenario_stocks
                       WHERE market_direction IS NULL AND scenario_label IS NOT NULL""")
        updates = [(dmap[(r[1], r[2])], r[0]) for r in cur.fetchall() if (r[1], r[2]) in dmap]
        cur.executemany("UPDATE scenario_stocks SET market_direction = ? WHERE id = ?", updates)
        conn.commit()
        return {"ok": True, "filled": len(updates), "known_scenarios": len(dmap)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        conn.close()


def scenario_probability_calibration(days: int = 365) -> dict:
    """[확률 보정 v3.134.0] 시나리오가 말한 확률이 실제로 맞았는지 측정한다.

    확률대(50%미만/50-64/65-79/80+)별로 '수혜'로 지목된 종목의 실제 d7 상승 비율을 낸다.
    확률이 보정돼 있다면 확률대가 높을수록 상승 비율도 높아야 한다(단조 증가).
    probability_pct는 v3.134.0부터 기록되므로, 그 이전 데이터는 표본에 잡히지 않는다
    (sample=0이면 아직 축적 중이라는 뜻이지 오류가 아니다)."""
    try:
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute(
            """SELECT probability_pct AS p, role, d7_return AS r
               FROM scenario_stocks
               WHERE probability_pct IS NOT NULL AND d7_return IS NOT NULL
                 AND captured_at >= date('now', ?)""",
            (f"-{int(days)} day",)
        )
        rows = [dict(x) for x in cur.fetchall()]
        conn.close()
    except Exception as e:
        print(f"scenario_probability_calibration error: {e}")
        return {"sample": 0, "error": str(e)}

    if not rows:
        return {"sample": 0, "note": "probability_pct 기록 이후 데이터가 아직 없습니다 (v3.134.0부터 수집)."}

    buckets = {"50%미만": [], "50-64%": [], "65-79%": [], "80%+": []}
    for r in rows:
        if "수혜" not in str(r.get("role") or ""):
            continue          # 상승 기대 종목만 — '피해'는 방향이 반대라 같은 축에서 못 본다
        p = r["p"]
        k = "80%+" if p >= 80 else "65-79%" if p >= 65 else "50-64%" if p >= 50 else "50%미만"
        buckets[k].append(r["r"])

    out = []
    for k, v in buckets.items():
        if not v:
            continue
        wins = sum(1 for x in v if x > 0)
        out.append({
            "bucket": k, "n": len(v),
            "actual_up_rate_pct": round(wins / len(v) * 100, 1),
            "avg_return_pct": round(sum(v) / len(v), 2),
        })
    return {"sample": sum(b["n"] for b in out), "buckets": out}


def log_catalyst_verdict(ticker: str, name: str, market: str, mom5,
                         verdict: dict, source: str = "shadow_gh", cur=None) -> bool:
    """[V10 분모 보존 v3.149.0] 촉매 강도 판정을 영구 기록한다.

    ai_cache의 cat_str_* 키는 TTL 12시간이고 load_ai_cache가 만료분을 읽는 즉시 지우므로
    판정 이력이 남지 않는다. 여기 남겨야 "판정했지만 사지 않은 종목"(대조군)을 셀 수 있다.
    같은 날 같은 종목은 판정이 캐시로 고정되므로 INSERT OR IGNORE로 첫 기록만 남긴다
    (뒤이어 붙는 bought_by를 덮어쓰지 않기 위함).

    [v3.152.0] cur을 주면 그 커서로 쓴다(커밋은 호출자 몫). 섀도우 사이클은 자기 커넥션에
    쓰기 트랜잭션을 길게 열어두므로, 별도 커넥션으로 쓰면 WAL에서도 단일 writer 제약에
    걸려 'database is locked'로 통째 유실된다(실측: 9/7 KR 판정 9건 전부 빈 값으로 기록됨).

    ⚠️ 판정 자체가 실패한 결과({})는 기록하지 않는다. 기록해버리면 INSERT OR IGNORE 때문에
       그날의 실패가 고정되고, 나중 사이클의 성공 판정이 영원히 무시된다."""
    tk = str(ticker or "").strip()
    if not tk or not isinstance(verdict, dict) or not verdict:
        return False
    if not verdict.get("found") and not str(verdict.get("strength") or "").strip():
        return False          # 검색 실패·파싱 실패 — 판정 결과가 아니라 오류다
    try:
        now = datetime.now()
        conn = None
        if cur is not None:
            cursor = cur
        else:
            conn = get_db_conn()
            cursor = conn.cursor()
        cursor.execute(
            """INSERT OR IGNORE INTO catalyst_verdicts
               (verdict_date, ticker, name, market, mom_5, found, strength,
                catalyst, catalyst_type, theme, source, bought_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)""",
            (now.strftime("%Y-%m-%d"), tk, str(name or tk), str(market or ""),
             (float(mom5) if mom5 is not None else None),
             1 if verdict.get("found") else 0,
             str(verdict.get("strength") or ""),
             str(verdict.get("catalyst") or "")[:300],
             str(verdict.get("catalyst_type") or ""),
             str(verdict.get("theme") or ""),
             str(source or ""), now.strftime("%Y-%m-%d %H:%M:%S"))
        )
        if conn is not None:
            conn.commit()
            conn.close()
        return True
    except Exception as e:
        print(f"log_catalyst_verdict error {tk}: {e}")
        return False


def mark_catalyst_bought(ticker: str, owner: str, cur=None, verdict: dict | None = None) -> bool:
    """오늘 판정 기록에 '실제 매수까지 갔다'를 표시. bought_by가 빈 행이 대조군이 된다.

    [v3.152.0] cur을 주면 그 커서로 쓴다 — log_catalyst_verdict와 같은 이유(락 회피).

    [v3.158.0] verdict를 주면 판정 내용(강도·촉매)도 함께 확정한다.
    같은 날 같은 종목이 두 번 판정될 수 있는데(캐시 유실 등) 기록은 INSERT OR IGNORE라
    **첫 판정만 남는다.** 실측: 더코디·빛과전자가 '중'으로 기록됐는데 실제로는 '강'
    판정을 받고 매수됐다 — G/H는 '강'일 때만 사기 때문이다. 그대로 두면 V10이
    "'강' 종목의 성과"를 재려 할 때 실제 매수분이 '중'으로 잡혀 분석이 틀어진다.
    매수를 실제로 부른 판정이 그 행의 진실이므로, 표시할 때 함께 덮어쓴다."""
    tk = str(ticker or "").strip()
    if not tk or not owner:
        return False
    try:
        conn = None
        if cur is not None:
            cursor = cur
        else:
            conn = get_db_conn()
            cursor = conn.cursor()
        if isinstance(verdict, dict) and verdict:
            cursor.execute(
                """UPDATE catalyst_verdicts
                      SET found = ?, strength = ?, catalyst = ?, catalyst_type = ?, theme = ?
                    WHERE verdict_date = ? AND ticker = ?""",
                (1 if verdict.get("found") else 0,
                 str(verdict.get("strength") or ""),
                 str(verdict.get("catalyst") or "")[:300],
                 str(verdict.get("catalyst_type") or ""),
                 str(verdict.get("theme") or ""),
                 datetime.now().strftime("%Y-%m-%d"), tk)
            )
        cursor.execute(
            """UPDATE catalyst_verdicts
                  SET bought_by = CASE
                      WHEN bought_by IS NULL OR bought_by = '' THEN ?
                      WHEN ',' || bought_by || ',' LIKE '%,' || ? || ',%' THEN bought_by
                      ELSE bought_by || ',' || ? END
                WHERE verdict_date = ? AND ticker = ?""",
            (owner, owner, owner, datetime.now().strftime("%Y-%m-%d"), tk)
        )
        if conn is not None:
            conn.commit()
            conn.close()
        return True
    except Exception as e:
        print(f"mark_catalyst_bought error {tk}: {e}")
        return False


def load_catalyst_verdicts(days: int = 30) -> dict:
    """[V10 보조] 촉매 판정 퍼널 요약 — 판정 n건 중 '강' 몇 건, 그중 몇 건이 매수됐나.

    rows에는 매수분과 대조군(bought_by='')이 함께 담긴다. 사후에 수익률을 붙여
    '강 vs 중이하'를 같은 날짜·같은 모멘텀 대역에서 비교하는 것이 V10의 본체다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT * FROM catalyst_verdicts
               WHERE verdict_date >= date('now', ?) ORDER BY verdict_date DESC, ticker""",
            (f"-{int(days)} day",)
        )
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
    except Exception as e:
        print(f"load_catalyst_verdicts error: {e}")
        return {"total": 0, "error": str(e)}

    strong = [r for r in rows if str(r.get("strength")) == "강"]
    bought = [r for r in rows if str(r.get("bought_by") or "")]
    by_market = {}
    for r in rows:
        m = str(r.get("market") or "?")
        b = by_market.setdefault(m, {"판정": 0, "강": 0, "매수": 0})
        b["판정"] += 1
        if str(r.get("strength")) == "강":
            b["강"] += 1
        if str(r.get("bought_by") or ""):
            b["매수"] += 1
    return {
        "total": len(rows), "strong": len(strong), "bought": len(bought),
        "strong_rate_pct": round(len(strong) / len(rows) * 100, 1) if rows else None,
        "by_market": by_market, "rows": rows,
    }


def load_scenario_stocks_by_ticker(ticker: str) -> list:
    """특정 티커가 등장한 시나리오 목록 반환."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT scenario_keyword, scenario_title, role, captured_at, d3_return
               FROM scenario_stocks WHERE ticker = ? ORDER BY captured_at DESC LIMIT 5""",
            (ticker,)
        )
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        print(f"load_scenario_stocks_by_ticker error: {e}")
        return []


def get_stock_issues(tickers: list, days: int = 21) -> dict:
    """종목별 '최근 등장 이슈' 맵 — {ticker: [{keyword, title, role, captured_at}]}.
    즐겨찾기 카드에 '왜 오르는지(이슈)' 배지로 쓰며, 최근 days일 내 시나리오만."""
    if not tickers:
        return {}
    try:
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        tk = [str(t).strip() for t in tickers if t and str(t).strip()]
        if not tk:
            return {}
        conn = get_db_conn()
        ph = ",".join("?" * len(tk))
        rows = conn.execute(
            f"""SELECT ticker, scenario_keyword, scenario_title, role, horizon, MAX(captured_at) AS captured_at
                FROM scenario_stocks
                WHERE ticker IN ({ph}) AND captured_at >= ?
                GROUP BY ticker, scenario_keyword
                ORDER BY captured_at DESC""",
            (*tk, cutoff),
        ).fetchall()
        conn.close()

        # 이슈 실제 요약 소스: 라이브 캐시 + 최근 일별 시나리오 로그(영속) 병합 → {title: {summary, category}}
        main_map: dict = {}

        def _ingest(scn):
            for iss in (scn or {}).get("issues", []) or []:
                t = str(iss.get("title") or "").strip()
                if t and t not in main_map:   # 최신 우선(이미 있으면 유지)
                    econ_list = []
                    for a in (iss.get("scenarios") or [])[:2]:   # A·B 시나리오
                        txt = (a or {}).get("economic_analysis", "") or ""
                        if txt:
                            econ_list.append({
                                "label": a.get("label", "?"),
                                "direction": a.get("market_direction", ""),
                                "prob": a.get("probability_pct"),
                                "text": txt.strip(),
                            })
                    main_map[t] = {"summary": iss.get("summary", ""), "category": iss.get("category"),
                                   "economics": econ_list}

        try:
            _ingest(load_ai_cache("market_scenarios_latest"))
        except Exception:
            pass
        try:
            for di in list_daily_market_log_dates("scenarios", 30) or []:
                _ingest(load_daily_market_log(di.get("log_date"), "scenarios"))
        except Exception:
            pass
        ci_cache: dict = {}   # 커스텀 이슈 요약 (keyword → summary), 지연 로드

        out: dict = {}
        for r in rows:
            d = dict(r)
            title = str(d.get("scenario_title") or "").strip()
            keyword = d.get("scenario_keyword")
            info = main_map.get(title) or {}
            summary = info.get("summary") or ""
            if not summary and keyword and not str(keyword).startswith("[메인]"):
                if keyword not in ci_cache:
                    try:
                        ci = load_ai_cache(f"ci_{str(keyword)[:40]}") or {}
                        res = ci.get("result", ci) or {}
                        ci_cache[keyword] = res.get("summary", "")
                    except Exception:
                        ci_cache[keyword] = ""
                summary = ci_cache.get(keyword, "")
            out.setdefault(d["ticker"], [])
            if len(out[d["ticker"]]) < 3:   # 종목당 최대 3개 이슈
                out[d["ticker"]].append({
                    "keyword": keyword,
                    "title": d.get("scenario_title"),
                    "role": d.get("role"),
                    "horizon": d.get("horizon"),
                    "captured_at": (d.get("captured_at") or "")[:10],
                    "summary": summary,
                    "category": info.get("category"),
                    "economics": info.get("economics") or [],
                })
        return out
    except Exception as e:
        print(f"get_stock_issues error: {e}")
        return {}


def get_issue_stocks(keyword: str, exclude_ticker: str = None, limit: int = 12, days: int = 21) -> list:
    """같은 이슈(scenario_keyword)에 등장한 다른 종목들 — 무료·즉시. [{ticker, name, market, role}]."""
    if not keyword:
        return []
    try:
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        conn = get_db_conn()
        rows = conn.execute(
            """SELECT ticker, name, market, role, MAX(captured_at) AS captured_at
               FROM scenario_stocks
               WHERE scenario_keyword = ? AND captured_at >= ?
               GROUP BY ticker
               ORDER BY captured_at DESC""",
            (keyword, cutoff),
        ).fetchall()
        conn.close()
        out = []
        ex = str(exclude_ticker).strip() if exclude_ticker else None
        for r in rows:
            d = dict(r)
            if ex and str(d.get("ticker")).strip() == ex:
                continue
            out.append({"ticker": d.get("ticker"), "name": d.get("name"),
                        "market": d.get("market"), "role": d.get("role")})
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"get_issue_stocks error: {e}")
        return []


def load_scenario_stocks_set(exclude_chase: bool | None = None, min_gap_days: int = 0) -> dict:
    """모든 시나리오 등장 종목의 ticker → 시나리오 개수 맵.

    [뒷북 제외 v3.195.0] `exclude_chase`면 **포착 직전 5거래일 +10% 이상 오른 뒤에 편입된
    행**을 재료로 세지 않는다. V17 판정(2026-09-29):

        급등 편입분   d7 -4.12%p(33.0%) · d20 -4.43%p(35.8%) · d60 -6.32%p(32.6%)
        비급등        d7 -0.76%p(42.4%) · d20 +1.85%p(56.5%) · d60 -0.34%p(47.5%)

    시간을 더 줘도 회복되지 않는다 — 오히려 벌어진다. 그래서 '보유기간 연장'이 아니라
    '제외'가 답이다(사용자의 종전 우려 "+10%여도 텐베거 초입일 수 있다"는 d60까지 재서 기각).

    ⚠️ 효과 범위를 오해하지 말 것. 전체 티커 1,622개 중 이 필터로 재료가 0이 되는 것은
       **1개**다(뒷북으로만 등장한 종목이 거의 없다). 즉 binary `linked`는 거의 그대로고,
       바뀌는 것은 `linked_n`(재료 개수)과 그걸 무게로 쓰는 쪽이다. 같은 날 매수 판단의
       뒷북 차단은 `ai_engine.issue_zone_signal`의 `not_hot`(실시간 5일 모멘텀<5%)이 맡는다.
    ⚠️ mom5_at_capture가 NULL인 행은 **남긴다**. 모르는 것을 뒷북으로 단정하면 표본이
       조용히 사라진다(적재는 일일 작업이 회당 티커 120개씩 채운다).

    [반복 제외 v3.197.0] `min_gap_days`면 **직전 등장이 그 일수 안에 있는 행**을 재료로
    세지 않는다(첫 등장은 남는다). 실측(2026-09-29): 직전 등장이 1~3일 전인 픽은
    d7 -1.49%p·승률 40.8%인데, 15~45일 전이면 +0.68%p·50.1%다. 며칠 연속 시나리오에
    박히는 종목은 그냥 지금 뜨거운 종목이다.
    ⚠️ 기본값 0(끔)이다. 전체 픽의 73%가 '직전 3일 내 반복'이라, 켜면 `linked` 의미가
       통째로 바뀌고 섀도우 C의 실측 근거(국내 승률 70.8%)를 인용할 수 없게 된다.
       그래서 본선이 아니라 짝 전략(SHADOW_C2)에서만 쓴다 — VERIFY.md V19.

    SCENARIO_EXCLUDE_CHASE=0 으로 끌 수 있다.
    """
    if exclude_chase is None:
        exclude_chase = os.environ.get("SCENARIO_EXCLUDE_CHASE", "1") != "0"
    conds = []
    if exclude_chase:
        conds.append("(mom5_at_capture IS NULL OR mom5_at_capture < 10)")
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        if min_gap_days and min_gap_days > 0:
            # ⚠️ 이걸 SQL 상관 서브쿼리(NOT EXISTS)로 쓰면 O(n²)라 **41초** 걸린다(실측).
            #    섀도우 사이클이 매번 부르는 함수라 그 비용은 쓸 수 없다 — 한 번 훑어
            #    파이썬에서 직전 등장 시각만 들고 가며 거른다(0.1초).
            cursor.execute(
                f"""SELECT ticker, scenario_keyword, captured_at
                    FROM scenario_stocks{where} ORDER BY ticker, captured_at"""
            )
            from datetime import datetime as _dtm
            gap = float(min_gap_days)
            seen: dict[str, set] = {}
            last: dict[str, object] = {}
            for row in cursor.fetchall():
                tk = row["ticker"]
                try:
                    at = _dtm.fromisoformat(str(row["captured_at"])[:19])
                except Exception:
                    continue
                prev = last.get(tk)
                last[tk] = at
                # 직전 등장이 gap일 안이면 '반복'이라 재료로 세지 않는다(첫 등장은 남는다).
                if prev is not None and (at - prev).total_seconds() <= gap * 86400:
                    continue
                seen.setdefault(tk, set()).add(row["scenario_keyword"])
            conn.close()
            return {tk: len(v) for tk, v in seen.items()}
        cursor.execute(
            f"""SELECT ticker, COUNT(DISTINCT scenario_keyword) AS n
                FROM scenario_stocks{where} GROUP BY ticker"""
        )
        result = {row["ticker"]: int(row["n"]) for row in cursor.fetchall()}
        conn.close()
        return result
    except Exception as e:
        print(f"load_scenario_stocks_set error: {e}")
        return {}


def save_ev_ebitda_snapshot(ticker: str, ev_ebitda) -> None:
    """EV/EBITDA 일별 스냅 1줄 적재 (ticker+날짜 유니크 — 하루 1점). 자체 밴드 누적용."""
    try:
        v = float(ev_ebitda)
    except (TypeError, ValueError):
        return
    if v <= 0:
        return
    try:
        conn = get_db_conn()
        conn.execute(
            "INSERT OR REPLACE INTO ev_ebitda_snapshots (ticker, snap_date, ev_ebitda) VALUES (?, ?, ?)",
            (str(ticker).strip().upper(), datetime.now().strftime("%Y-%m-%d"), v),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"save_ev_ebitda_snapshot error: {e}")


def load_ev_ebitda_band(ticker: str, min_points: int = 20, max_days: int = 1825) -> dict:
    """누적된 EV/EBITDA 스냅으로 밴드(min/max) 반환. 최근 max_days(기본 5년)만 사용.
    n >= min_points 일 때만 ready=True (점수 산정 가능)."""
    try:
        cutoff = (datetime.now() - timedelta(days=max_days)).strftime("%Y-%m-%d")
        conn = get_db_conn()
        row = conn.execute(
            """SELECT MIN(ev_ebitda) AS lo, MAX(ev_ebitda) AS hi,
                      COUNT(*) AS n, MIN(snap_date) AS first_date
               FROM ev_ebitda_snapshots
               WHERE ticker = ? AND snap_date >= ? AND ev_ebitda > 0""",
            (str(ticker).strip().upper(), cutoff),
        ).fetchone()
        conn.close()
        d = dict(row or {})
        n = int(d.get("n") or 0)
        return {"min": d.get("lo"), "max": d.get("hi"), "n": n,
                "first_date": d.get("first_date"), "ready": n >= min_points,
                "min_points": min_points}
    except Exception as e:
        print(f"load_ev_ebitda_band error: {e}")
        return {"min": None, "max": None, "n": 0, "first_date": None,
                "ready": False, "min_points": min_points}


def save_backtest_result(row: dict):
    """백테스트 1건 저장 (picked_date+ticker 유니크)."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT OR REPLACE INTO screener_backtest_results
               (picked_date, ticker, name, match_score, signal,
                entry_price, d1_price, d3_price, d7_price,
                d1_return, d3_return, d7_return, computed_at, market)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (row.get("picked_date"), row.get("ticker"), row.get("name"),
             row.get("match_score"), row.get("signal"),
             row.get("entry_price"), row.get("d1_price"), row.get("d3_price"), row.get("d7_price"),
             row.get("d1_return"), row.get("d3_return"), row.get("d7_return"),
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"), row.get("market") or "kr")
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"save_backtest_result error: {e}")


def _scr_win(h: int, fee: float = 0.21) -> str:
    """스크리너 승리 판정 SQL — 같은 기간 지수보다 비용 넘게 더 올랐나 (v3.214.0, 시나리오와 같은 잣대).
    국내 코스피·0.21%, 미국 S&P500·0.15%(v3.220.0)."""
    return f"(d{h}_return - COALESCE(bench_d{h}_return, 0) > {fee})"


def _scr_mkt(market: str) -> tuple:
    """스크리너 표 시장 조건과 비용. [v3.220.0] 미국 탭이 생기며 국내 성적에 섞이지 않게 모든 집계를 시장별로."""
    m = "us" if str(market).lower() == "us" else "kr"
    return f"COALESCE(market, 'kr') = '{m}'", (0.15 if m == "us" else 0.21), m


def load_backtest_stats(market: str = "kr") -> dict:
    """백테스트 결과 집계 통계.
    [v3.214.0] 승률·평균을 시장(코스피) 대비·비용 차감으로 바꾸고, 기간별 분모를 그 기간이 찬 행으로.
    종전엔 d7 분모가 d1이 찬 전체(403)라 d7이 안 찬 230행이 전부 '패배'로 세져 7일 승률 15.4%로 보였다."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        _mk, _fee, _m = _scr_mkt(market)
        cursor.execute(
            f"""SELECT COUNT(*) AS n, COUNT(d1_return) AS n1, COUNT(d3_return) AS n3, COUNT(d7_return) AS n7,
                      AVG(d1_return - COALESCE(bench_d1_return, 0)) AS avg_d1,
                      AVG(d3_return - COALESCE(bench_d3_return, 0)) AS avg_d3,
                      AVG(d7_return - COALESCE(bench_d7_return, 0)) AS avg_d7,
                      SUM(CASE WHEN {_scr_win(1, _fee)} THEN 1 ELSE 0 END) AS win_d1,
                      SUM(CASE WHEN {_scr_win(3, _fee)} THEN 1 ELSE 0 END) AS win_d3,
                      SUM(CASE WHEN {_scr_win(7, _fee)} THEN 1 ELSE 0 END) AS win_d7
               FROM screener_backtest_results
               WHERE d1_return IS NOT NULL AND {_mk}"""
        )
        overall = dict(cursor.fetchone() or {})

        # 매칭 점수 구간별 통계
        buckets = []
        for label, min_s, max_s in [("80점 이상", 80, 101), ("60~79점", 60, 80), ("60점 미만", 0, 60)]:
            cursor.execute(
                f"""SELECT COUNT(*) AS n, AVG(d3_return - COALESCE(bench_d3_return, 0)) AS avg_d3,
                          SUM(CASE WHEN {_scr_win(3, _fee)} THEN 1 ELSE 0 END) AS wins
                   FROM screener_backtest_results
                   WHERE d3_return IS NOT NULL AND {_mk} AND match_score >= ? AND match_score < ?""",
                (min_s, max_s)
            )
            r = dict(cursor.fetchone() or {})
            cnt = r.get("n", 0) or 0
            wins = r.get("wins", 0) or 0
            buckets.append({
                "label": label,
                "count": cnt,
                "win_rate": round(wins / cnt * 100, 1) if cnt else 0,
                "avg_return": round(r.get("avg_d3") or 0, 2),
            })

        # 최근 결과 샘플
        cursor.execute(
            f"""SELECT picked_date, ticker, name, match_score,
                      entry_price, d3_price, d3_return
               FROM screener_backtest_results
               WHERE d3_return IS NOT NULL AND {_mk}
               ORDER BY picked_date DESC LIMIT 10"""
        )
        recent = [dict(r) for r in cursor.fetchall()]

        conn.close()
        n = overall.get("n", 0) or 0
        return {
            "total_picks_backtested": n,
            "overall": {
                "avg_d1_return": round(overall.get("avg_d1") or 0, 2),
                "avg_d3_return": round(overall.get("avg_d3") or 0, 2),
                "avg_d7_return": round(overall.get("avg_d7") or 0, 2),
                **{f"win_rate_d{h}": round((overall.get(f"win_d{h}") or 0) / overall[f"n{h}"] * 100, 1)
                   if overall.get(f"n{h}") else 0 for h in (1, 3, 7)},
                "count_d7": overall.get("n7") or 0,
                "basis": "S&P500 대비·비용 0.15% 차감" if _m == "us" else "코스피 대비·비용 0.21% 차감",
            },
            "score_buckets": buckets,
            "recent": recent,
        }
    except Exception as e:
        print(f"load_backtest_stats error: {e}")
        return {"total_picks_backtested": 0, "overall": {}, "score_buckets": [], "recent": []}


def load_agent_trade_performance() -> dict:
    """AI 에이전트 확정 거래(trade_history, owner=AI_AGENT) 성과 — 보유 기간 같은 지수 대비·비용 차감 (v3.214.0).
    승률 탭(엔진별 성과)과 AI 상태 탭(기능별 실적)이 이 함수 하나를 같이 쓴다."""
    try:
        conn = get_db_conn(); cur = conn.cursor()
        cur.execute("""SELECT ticker, profit_pct, bench_return FROM trade_history
                       WHERE UPPER(owner) = 'AI_AGENT' AND profit_pct IS NOT NULL""")
        rows = cur.fetchall(); conn.close()
        if not rows:
            return {"n": 0, "win_rate": None, "avg_return": None, "raw_win_rate": None}
        ex, wins, raw = [], 0, 0
        for r in rows:
            p = float(r["profit_pct"] or 0)
            e = p - float(r["bench_return"] or 0)
            fee = 0.21 if str(r["ticker"]).isdigit() else 0.15
            ex.append(e); wins += e > fee; raw += p > 0
        n = len(rows)
        return {"n": n, "win_rate": round(wins / n * 100, 1), "avg_return": round(sum(ex) / n, 2),
                "raw_win_rate": round(raw / n * 100, 1)}
    except Exception as e:
        print(f"load_agent_trade_performance error: {e}")
        return {"n": 0, "win_rate": None, "avg_return": None, "raw_win_rate": None}


def load_ai_performance_summary() -> dict:
    """AI 기능별 실적 통합 리포트 — 시나리오/패턴스크리너/에이전트의 사후 성과를 한 곳에 모은다.
    각 기능은 사후 검증 기준(horizon)이 달라 metric 라벨로 명시한다. 네트워크 호출 없이 DB 집계만."""
    def _row(cur, sql):
        cur.execute(sql)
        d = dict(cur.fetchone() or {})
        n = d.get("n") or 0
        return {
            "n": n,
            "win_rate":   round((d.get("wins") or 0) / n * 100, 1) if n else 0.0,
            "avg_return": round(d.get("avg") or 0, 2),
        }

    feats = []
    try:
        conn = get_db_conn()
        cur = conn.cursor()

        # 1. AI 시나리오 — d7 시장 대비·비용 차감 적중 (피해=시장보다 더 빠져야 적중)
        # [v3.213.2] 승률 탭(_aggregate_scenario_stats)과 같은 기준으로 맞춤. 종전 0% 기준은
        # 하락장 몫까지 패배로 세서 승률 탭 43%와 달리 36%로 보였다(10-28 사용자 질문).
        # [v3.214.0] 승률 탭과 같은 _rescore_scenarios '전체'를 그대로 쓴다 — 같은 날 같은 종목 중복
        # (13,958행 중 서로 다른 건 ~7천)을 한 번만 세지 않으면 43.0% vs 44.4%로 또 어긋난다.
        from ai_engine import _rescore_scenarios
        _all = next((g for g in _rescore_scenarios(cur)["groups"] if g["label"] == "전체"), {}).get("d7") or {}
        sc = {"n": _all.get("n", 0), "win_rate": _all.get("win_rate", 0.0),
              "avg_return": _all.get("avg_excess", 0.0)}
        feats.append({"key": "scenario", "label": "AI 시나리오",
                      "metric": "7일 시장 대비 적중(비용 차감·중복 제거)", **sc})

        # 2. 패턴 스크리너 — d3 시장 대비·비용 차감 [v3.214.0] (스크리너는 국내 전용 → 0.21%)
        ps = _row(cur, """
            SELECT COUNT(*) AS n, AVG(d3_return - COALESCE(bench_d3_return, 0)) AS avg,
                   SUM(CASE WHEN d3_return - COALESCE(bench_d3_return, 0) > 0.21 THEN 1 ELSE 0 END) AS wins
            FROM screener_backtest_results WHERE d3_return IS NOT NULL AND COALESCE(market, 'kr') = 'kr'""")
        feats.append({"key": "pattern_screener", "label": "패턴 스크리너",
                      "metric": "3일 시장 대비 적중(비용 차감)", **ps})

        # 3. AI 에이전트 — 승률 탭과 같은 확정 거래(trade_history) [v3.214.0]
        # 종전엔 agent_decisions(BUY 판단 52건, 0% 기준 26.9%)를 봐서 승률 탭(확정 거래 58건 34.5%)과 달랐다.
        conn.close()
        ag = load_agent_trade_performance()
        feats.append({"key": "agent", "label": "AI 에이전트",
                      "metric": "매수~매도 시장 대비 적중(비용 차감)",
                      "n": ag["n"], "win_rate": ag["win_rate"] or 0.0, "avg_return": ag["avg_return"] or 0.0})
    except Exception as e:
        print(f"load_ai_performance_summary error: {e}")

    feats_with_data = [f for f in feats if f["n"] > 0]
    best = max(feats_with_data, key=lambda f: f["win_rate"], default=None)
    return {
        "features": feats,
        "best_key": best["key"] if best else None,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ── 시장 레짐 판정 (v3.175.0) ────────────────────────────────────────────────
# 자세(공격적/중립/방어적)는 MA60 기준이라 거의 안 움직인다 — 2026-09-14 실측으로
# 최근 40거래일 동안 국내는 1회, 미국은 2회만 바뀌었다. 그래서 화면만 보면 '멈춘 것'처럼
# 읽힌다. 값을 흔들려고 산식을 민감하게 바꾸면 이 값을 쓰는 픽 선정까지 같이 흔들리므로,
# **산식은 그대로 두고 읽을 거리를 붙인다**: 며칠째 같은 상태인지, MA60에서 얼마나 떨어져
# 있는지, 그리고 추세 라벨과 단기 수익률이 어긋날 때의 단서.
_REGIME_VOL_HIGH = 2.0     # 일간 변동성(%) 이상이면 '고'
_REGIME_VOL_LOW = 1.0      # 미만이면 '저'
_REGIME_DIVERGE_PCT = 5.0  # 추세 라벨과 20일 수익률이 이만큼 어긋나면 단서를 붙인다


def _regime_point(price, ma20, ma60, ret20, vol20) -> dict:
    """한 시점의 레짐. 산식은 v3.174 이전과 동일하다 — 바꾸지 말 것.

    이 값은 배너 표시뿐 아니라 섀도우 리그 진입 컨텍스트에도 쓰인다.
    """
    if price > ma60 and ma20 > ma60:
        trend = "강세추세"
    elif price < ma60 and ma20 < ma60:
        trend = "약세추세"
    else:
        trend = "횡보"
    volb = "고" if vol20 >= _REGIME_VOL_HIGH else ("저" if vol20 < _REGIME_VOL_LOW else "중")
    if trend == "강세추세" and volb != "고":
        posture = "공격적"
    elif trend == "약세추세" or volb == "고":
        posture = "방어적"
    else:
        posture = "중립"
    return {"trend": trend, "vol": volb, "posture": posture}


@st.cache_data(ttl=1800)
def get_market_regime() -> dict:
    """현재 시장 레짐 — KOSPI(KS11)·S&P500(US500) 일봉 기반 추세/변동성/리스크 자세. 30분 캐시.
    승률은 장세에 좌우되므로(추세장 vs 횡보·하락장) 픽 선정/기대치 보정에 활용.

    v3.175.0에서 덧붙인 것(판정 자체는 불변):
    - streak_days : 같은 자세가 며칠째인지(거래일 기준). '안 변하는 것'도 정보가 되게.
    - since       : 그 자세가 시작된 날짜.
    - gap_ma60    : 현재가가 MA60에서 몇 % 떨어져 있는지. 라벨이 안 바뀌어도 이건 매일 움직인다.
    - diverge     : 추세 라벨과 20일 수익률이 어긋날 때의 단서(예: 약세추세인데 20일 +22%).
                    실측으로 국내는 20일 +22%인 날에도 '약세추세·방어적'이었다 — 산식상
                    맞지만(현재가가 MA60 아래) 화면만 보면 모순으로 읽힌다.
    """
    import FinanceDataReader as fdr
    out: dict = {}
    start = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d")
    for key, sym in [("kr", "KS11"), ("us", "US500")]:
        try:
            df = fdr.DataReader(sym, start)
            if df is None or df.empty or "Close" not in df.columns:
                out[key] = None
                continue
            c = df["Close"].dropna()
            if len(c) < 60:
                out[key] = None
                continue

            # 롤링은 한 번만 계산하고 인덱싱으로 과거 시점을 되짚는다(연속일수 산출용).
            ma20s = c.rolling(20).mean()
            ma60s = c.rolling(60).mean()
            ma120s = c.rolling(120).mean() if len(c) >= 120 else ma60s
            ret20s = (c / c.shift(20) - 1) * 100
            vol20s = c.pct_change().rolling(20).std() * 100

            last = len(c) - 1
            price = float(c.iloc[last])
            ma20 = float(ma20s.iloc[last])
            ma60 = float(ma60s.iloc[last])
            ma120 = float(ma120s.iloc[last]) if ma120s.iloc[last] == ma120s.iloc[last] else ma60
            ret20 = float(ret20s.iloc[last]) if ret20s.iloc[last] == ret20s.iloc[last] else 0.0
            vol20 = float(vol20s.iloc[last])

            cur = _regime_point(price, ma20, ma60, ret20, vol20)

            # 같은 자세가 며칠째인가 — 최대 250거래일까지만 거슬러 본다.
            streak, since = 1, str(c.index[last].date())
            for j in range(last - 1, max(last - 250, 58), -1):
                try:
                    if any(x != x for x in (ma20s.iloc[j], ma60s.iloc[j], vol20s.iloc[j])):
                        break   # NaN 구간(시리즈 앞머리)에 닿으면 중단
                    past = _regime_point(float(c.iloc[j]), float(ma20s.iloc[j]), float(ma60s.iloc[j]),
                                         float(ret20s.iloc[j]) if ret20s.iloc[j] == ret20s.iloc[j] else 0.0,
                                         float(vol20s.iloc[j]))
                except Exception:
                    break
                if past["posture"] != cur["posture"]:
                    break
                streak += 1
                since = str(c.index[j].date())

            gap_ma60 = (price / ma60 - 1) * 100 if ma60 else 0.0
            diverge = None
            if cur["trend"] == "약세추세" and ret20 >= _REGIME_DIVERGE_PCT:
                diverge = "단기 반등 중"
            elif cur["trend"] == "강세추세" and ret20 <= -_REGIME_DIVERGE_PCT:
                diverge = "단기 조정 중"

            out[key] = {
                "trend": cur["trend"], "vol": cur["vol"], "vol_pct": round(vol20, 2),
                "posture": cur["posture"], "price": round(price, 2), "ma60": round(ma60, 2),
                "ret20": round(ret20, 2), "above_ma120": bool(price > ma120),
                "streak_days": streak, "since": since,
                "gap_ma60": round(gap_ma60, 2), "diverge": diverge,
                "asof": str(c.index[last].date()),
            }
        except Exception as e:
            print(f"get_market_regime({sym}) error: {e}")
            out[key] = None
    out["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    return out


@st.cache_data(ttl=300)
def _agent_buy_rows() -> list:
    """결과(outcome_return)가 채워진 에이전트 BUY 판단 행 — 학습 규칙 평가용(5분 캐시)."""
    try:
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT rsi, ma_aligned, pos_52w, vol_ratio, outcome_return "
            "FROM agent_decisions WHERE action='BUY' AND outcome_return IS NOT NULL"
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows
    except Exception:
        return []


def evaluate_feature_reliability(rsi=None, ma_aligned=None, vol_ratio=None, pos_52w=None,
                                 min_sample: int = 8, avoid_below: float = 42.0, good_above: float = 58.0) -> dict:
    """종목의 기술적 특성(RSI/MA정배열/거래량비/52주위치)을 과거 에이전트 매매 승률과 대조해
    결정론적 신뢰도 판정을 반환한다. (soft 프롬프트 힌트 → hard 게이트용)
    데이터가 부족하면 neutral(과도한 필터링 방지)."""
    rows = _agent_buy_rows()
    if len(rows) < min_sample:
        return {"verdict": "neutral", "score": 50.0, "win_rate": None, "sample": len(rows), "matched": []}

    preds = []
    if rsi is not None:
        if rsi < 40:
            preds.append(("RSI 40 미만", lambda r: (r["rsi"] or 0) < 40))
        elif rsi < 60:
            preds.append(("RSI 40~60", lambda r: 40 <= (r["rsi"] or 0) < 60))
        else:
            preds.append(("RSI 60 이상", lambda r: (r["rsi"] or 0) >= 60))
    if ma_aligned:
        preds.append(("MA 정배열", lambda r: r["ma_aligned"] == 1))
    if vol_ratio is not None and vol_ratio >= 2:
        preds.append(("거래량 2배+", lambda r: (r["vol_ratio"] or 0) >= 2))
    if pos_52w is not None and pos_52w >= 80:
        preds.append(("52주 고점권", lambda r: (r["pos_52w"] or 0) >= 80))

    matched, rates = [], []
    for label, pred in preds:
        sub = [r for r in rows if pred(r)]
        if len(sub) >= 3:
            w = sum(1 for r in sub if (r["outcome_return"] or 0) > 0)
            wr = round(w / len(sub) * 100, 1)
            matched.append({"label": label, "win_rate": wr, "count": len(sub)})
            rates.append(wr)

    if not rates:
        return {"verdict": "neutral", "score": 50.0, "win_rate": None, "sample": len(rows), "matched": []}

    avg = round(sum(rates) / len(rates), 1)
    verdict = "avoid" if avg < avoid_below else ("good" if avg >= good_above else "neutral")
    return {"verdict": verdict, "score": avg, "win_rate": avg, "sample": len(rows), "matched": matched}



# ── 교차검증 신호 강도 가중치 (v3.173.0, 잠정) ────────────────────────────────
# ⚠️ 이 값들은 **성과 데이터가 없는 상태의 잠정치**다. 근거는 입력 규모 하나뿐이다 —
#    최근 7일 실측으로 시나리오는 400종목/1,265행인데 패턴스크리너는 17종목/30행이라,
#    시나리오 등장은 "겹쳤다"고 부르기엔 변별력이 약하다(국내 상장의 14%가 통과).
#    confluence_log에 사후 수익률이 쌓이면 그 실측으로 다시 정할 것 — VERIFY.md V14.
_W_SCENARIO = 0.30                                   # 통과 폭이 넓어 낮게
_RATING_W = {"추천": 1.0, "중간추천": 0.6}            # analysis_history의 실제 등급값
# AI 타점 포착은 한 번에 3종목만 고르는 좁은 엔진이라 높게 본다. 순위가 곧 확신도다.
_PICK_RANK_W = {1: 1.0, 2: 0.85, 3: 0.7}
# 다만 구글 검색으로 후보군 밖에서 끌어온 픽(from_search)은 사전 시그널 검증을 거치지
# 않았으므로 한 단계 깎는다 — 프롬프트가 그 경우를 따로 표시하게 돼 있다.
_PICK_SEARCH_PENALTY = 0.15
# 타점이 현재가와 어긋난 픽(_sanity_check_picks 경고)은 절반으로 깎는다. 지우지는 않는다 —
# 조용히 사라지면 왜 없어졌는지 알 수 없다(v3.171.0에서 정한 원칙).
_PICK_WARN_PENALTY = 0.5

def load_confluence_picks(days: int = 5, min_engines: int = 2) -> list:
    """교차검증(컨플루언스) 픽 — 여러 AI 엔진이 최근 동시에 잡은 종목을 점수화.
    독립 신호가 겹칠수록(여러 엔진이 동시 추천) 통계적으로 승률이 높다는 가정.
    엔진: 시나리오(scenario_stocks)·패턴스크리너(screener_picks)·에이전트(agent_decisions BUY)·AI추천(ai_recommendations).
    """
    from collections import defaultdict
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

    def _norm(t):
        t = str(t or "").strip()
        return t.zfill(6) if t.isdigit() and len(t) <= 6 else t.upper()

    def _mkt(t, given=None):
        if given:
            return "kr" if str(given).lower() in ("kr", "국내") else "us"
        return "kr" if str(t).isdigit() else "us"

    # dates: 모든 엔진의 포착 시각(최초 포착일 산출용), edates: 엔진별 날짜(교차검증 성립일 산출용),
    # priced: (날짜, 당시가) — 실제 가격이 있는 엔진만
    agg = defaultdict(lambda: {"name": None, "market": None, "engines": set(), "detail": {},
                               "dates": [], "edates": defaultdict(list), "priced": [], "str": {}})

    def _strength(a, eng, w):
        """엔진별 신호 강도(0~1). 같은 엔진이 여러 번 잡으면 가장 센 값을 남긴다."""
        try:
            w = float(w)
        except (TypeError, ValueError):
            return
        a["str"][eng] = max(a["str"].get(eng, 0.0), max(0.0, min(1.0, w)))

    def _add_date(a, eng, d):
        d = str(d or "").strip()
        if d:
            a["dates"].append(d[:10])
            a["edates"][eng].append(d[:10])

    def _add_priced(a, d, p):
        try:
            p = float(p)
        except (TypeError, ValueError):
            return
        if p > 0:
            a["priced"].append((str(d or "")[:10], p))

    try:
        conn = get_db_conn()
        cur = conn.cursor()

        # 1. 시나리오 (당시가: captured_price)
        cur.execute("SELECT ticker, name, market, scenario_keyword, captured_at, captured_price FROM scenario_stocks WHERE captured_at >= ?", (cutoff,))
        for r in cur.fetchall():
            r = dict(r); k = _norm(r["ticker"]); a = agg[k]
            a["name"] = a["name"] or r["name"]; a["market"] = a["market"] or _mkt(k, r.get("market"))
            a["engines"].add("시나리오"); a["detail"].setdefault("시나리오", r.get("scenario_keyword") or "")
            _add_date(a, "시나리오", r.get("captured_at")); _add_priced(a, r.get("captured_at"), r.get("captured_price"))
            _strength(a, "시나리오", _W_SCENARIO)

        # 2. 패턴 스크리너 (당시가: price, 하승훈式 시그널: hsh_label)
        cur.execute("SELECT ticker, name, match_score, signal, picked_date, price, hsh_label FROM screener_picks WHERE picked_date >= ?", (cutoff,))
        for r in cur.fetchall():
            r = dict(r); k = _norm(r["ticker"]); a = agg[k]
            a["name"] = a["name"] or r["name"]; a["market"] = a["market"] or _mkt(k)
            _hsh = str(r.get("hsh_label") or "").strip()
            _det = f"매칭 {r.get('match_score','')}점 {r.get('signal','') or ''}".strip() + (f" · 🎯{_hsh}" if _hsh else "")
            a["engines"].add("패턴스크리너"); a["detail"].setdefault("패턴스크리너", _det)
            _add_date(a, "패턴스크리너", r.get("picked_date")); _add_priced(a, r.get("picked_date"), r.get("price"))
            try:
                _ms = float(r.get("match_score") or 0)
            except (TypeError, ValueError):
                _ms = 0.0
            _strength(a, "패턴스크리너", (_ms / 100.0) if _ms > 0 else 0.5)

        # 3. AI 에이전트 (BUY 판단, 당시가: entry_price)
        cur.execute("SELECT ticker, name, market, confidence, decided_at, entry_price FROM agent_decisions WHERE action='BUY' AND decided_at >= ?", (cutoff,))
        for r in cur.fetchall():
            r = dict(r); k = _norm(r["ticker"]); a = agg[k]
            a["name"] = a["name"] or r["name"]; a["market"] = a["market"] or _mkt(k, r.get("market"))
            a["engines"].add("에이전트"); a["detail"].setdefault("에이전트", f"신뢰도 {r.get('confidence','')}%")
            _add_date(a, "에이전트", r.get("decided_at")); _add_priced(a, r.get("decided_at"), r.get("entry_price"))
            try:
                _cf = float(r.get("confidence") or 0)
            except (TypeError, ValueError):
                _cf = 0.0
            _strength(a, "에이전트", (_cf / 100.0) if _cf > 0 else 0.7)

        # 4. AI 추천(종목분석) — 비추천 등급 제외. 당시가: current_price.
        # [v3.173.0] 원래 ai_recommendations를 봤는데 그 테이블은 0행이다 — v3.140.0에서
        # 종목분석 이력이 analysis_history로 옮겨갔는데 교차검증만 따라가지 않아, 4개 엔진 중
        # 하나가 **구조적으로 절대 안 뜨는** 상태였다(실측: 모든 픽이 ×2, 조합도 전부 동일).
        cur.execute("SELECT ticker, name, market, rating, current_price, analysis_time "
                    "FROM analysis_history WHERE analysis_time >= ?", (cutoff,))
        for r in cur.fetchall():
            r = dict(r); rating = str(r.get("rating") or "")
            if "비추천" in rating:
                continue
            k = _norm(r["ticker"]); a = agg[k]
            a["name"] = a["name"] or r["name"]; a["market"] = a["market"] or _mkt(k, r.get("market"))
            a["engines"].add("AI추천"); a["detail"].setdefault("AI추천", rating or "분석")
            _add_date(a, "AI추천", r.get("analysis_time"))
            # current_price는 TEXT로 저장된다('17680') — _add_priced가 float 변환을 맡는다.
            _add_priced(a, r.get("analysis_time"), r.get("current_price"))
            _strength(a, "AI추천", _RATING_W.get(rating.strip(), 0.6))

        # 5. AI 타점 포착 (v3.174.0) — 당시가: price(포착 시 현재가)
        # 하루 3종목만 고르는 가장 좁은 엔진이라, 겹치면 신호가 세다고 본다.
        try:
            cur.execute("SELECT ticker, name, market, rank, pattern, urgency, price, from_search, "
                        "price_warning, picked_date FROM realtime_picks WHERE picked_date >= ?",
                        (cutoff,))
            for r in cur.fetchall():
                r = dict(r); k = _norm(r["ticker"]); a = agg[k]
                a["name"] = a["name"] or r["name"]; a["market"] = a["market"] or _mkt(k, r.get("market"))
                _rk = r.get("rank") or 0
                _det = " ".join(x for x in (r.get("pattern") or "", r.get("urgency") or "") if x).strip()
                if r.get("price_warning"):
                    _det = (_det + " · ⚠️ 타점 주의").strip()
                a["engines"].add("AI타점포착")
                a["detail"].setdefault("AI타점포착", (f"{_rk}순위 " if _rk else "") + _det)
                _add_date(a, "AI타점포착", r.get("picked_date"))
                _add_priced(a, r.get("picked_date"), r.get("price"))
                _w = _PICK_RANK_W.get(_rk, 0.7)
                if r.get("from_search"):
                    _w -= _PICK_SEARCH_PENALTY
                if r.get("price_warning"):
                    _w *= _PICK_WARN_PENALTY
                _strength(a, "AI타점포착", _w)
        except Exception as e:
            # 테이블이 아직 없을 수 있다(구버전 DB) — 이 엔진만 빠지고 나머지는 살린다.
            print(f"[confluence] AI타점포착 조회 건너뜀: {e}")

        conn.close()
    except Exception as e:
        print(f"load_confluence_picks error: {e}")
        return []

    out = []
    for k, a in agg.items():
        if len(a["engines"]) >= min_engines:
            first_date = min(a["dates"]) if a["dates"] else None
            # 교차검증 성립일: 엔진별 '최초 포착일'을 정렬해 min_engines번째 = 두 번째(이상) 엔진이 합류해
            # 교차검증이 성립한 날. (first_date는 한 엔진의 최초 포착, confluence_date는 겹친 시점)
            engine_firsts = sorted(min(ds) for ds in a["edates"].values() if ds)
            confluence_date = (engine_firsts[min_engines - 1] if len(engine_firsts) >= min_engines
                               else (engine_firsts[-1] if engine_firsts else None))
            # 당시가: '교차검증 성립일' 시점 가격 — 성립일 이하(<=) 중 가장 늦은 가격(=성립 무렵),
            # 없으면 가장 이른 가격으로 폴백. (실제 행동=교차검증 떴을 때 기준이라 더 의미 있음)
            rec_price = None
            if a["priced"]:
                def _dt(s):
                    try:
                        return datetime.strptime(str(s)[:10], "%Y-%m-%d")
                    except Exception:
                        return None
                cd = _dt(confluence_date)
                le = [(d, p) for d, p in a["priced"] if _dt(d) and cd and _dt(d) <= cd]
                rec_price = (max(le, key=lambda x: x[0])[1] if le
                             else min(a["priced"], key=lambda x: x[0])[1])
            strength = round(sum(a["str"].values()), 3)
            out.append({
                "ticker": k,
                "name": a["name"] or k,
                "market": a["market"] or _mkt(k),
                "score": len(a["engines"]),
                "strength": strength,               # 엔진 수가 같을 때의 2차 정렬 키
                "str_detail": {e: round(v, 2) for e, v in sorted(a["str"].items())},
                "engines": sorted(a["engines"]),
                "detail": a["detail"],
                "first_date": first_date,
                "confluence_date": confluence_date,
                "rec_price": rec_price,
            })
    # 엔진 수가 1차, 신호 강도가 2차. 전부 ×2였을 때 가나다순으로 줄 세우던 것을 대체한다.
    out.sort(key=lambda x: (-x["score"], -x["strength"], x["name"] or ""))
    return out




def save_realtime_picks(picks: list, market: str = "KR") -> int:
    """AI 타점 포착 결과를 적재한다. 반환값 = 실제로 새로 들어간 행 수.

    KR은 종목코드가 `code`, US는 `ticker` 키로 온다 — 둘 다 받는다.
    숫자 필드는 AI가 문자열로 줄 때가 있어 전부 _f()로 통과시킨다.
    """
    if not picks:
        return 0
    from datetime import datetime as _dt
    now = _dt.now()
    today = now.strftime("%Y-%m-%d")
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    mk = "kr" if str(market).upper() in ("KR", "국내") else "us"

    def _f(v):
        try:
            f = float(str(v).replace(",", "").strip())
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    payload = []
    for p in picks:
        if not isinstance(p, dict):
            continue
        raw = str(p.get("code") or p.get("ticker") or "").strip()
        if not raw:
            continue
        ticker = raw.zfill(6) if (mk == "kr" and raw.isdigit()) else raw.upper()
        try:
            rank = int(p.get("rank") or 0)
        except (TypeError, ValueError):
            rank = 0
        _it = p.get("intraday") or {}

        def _i(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        payload.append((today, stamp, ticker, p.get("name") or ticker, mk, rank,
                        p.get("pattern") or "", p.get("theme") or "",
                        p.get("urgency") or "", p.get("horizon") or "",
                        _f(p.get("current_price")), _f(p.get("entry")),
                        _f(p.get("target")), _f(p.get("stop")),
                        1 if p.get("from_search") else 0,
                        # _sanity_check_picks가 세운 경고. 버리면 '타점이 현재가와 27% 벌어진'
                        # 픽이 멀쩡한 픽과 같은 무게로 교차검증에 올라간다(2026-09-14 실측:
                        # 3건 중 2건이 경고 대상이었다).
                        (p.get("price_warning") or None),
                        # 포착 시점의 당일 5분봉 상태 — 사후에 "당일 점수가 높은 픽이
                        # 실제로 이겼나"를 재려면 그때 값을 남겨둬야 한다.
                        _i(_it.get("signal_score")), (_it.get("signal_label") or None),
                        _f(_it.get("day_low")), _f(_it.get("day_high")), _f(_it.get("vwap"))))
    if not payload:
        return 0

    conn = get_db_conn(); cur = conn.cursor()
    try:
        before = cur.execute("SELECT COUNT(*) FROM realtime_picks").fetchone()[0]
        cur.executemany(
            """INSERT OR IGNORE INTO realtime_picks
               (picked_date, picked_at, ticker, name, market, rank, pattern, theme,
                urgency, horizon, price, entry, target, stop, from_search, price_warning,
                intraday_score, intraday_label, day_low, day_high, vwap)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", payload)
        conn.commit()
        after = cur.execute("SELECT COUNT(*) FROM realtime_picks").fetchone()[0]
        return after - before
    except Exception as e:
        print(f"[realtime picks] 적재 실패: {e}")
        return 0
    finally:
        conn.close()


def load_realtime_picks(days: int = 7, market: str = None) -> list:
    """최근 적재된 AI 타점 포착 픽."""
    from datetime import datetime as _dt, timedelta as _td
    cutoff = (_dt.now() - _td(days=days)).strftime("%Y-%m-%d")
    conn = get_db_conn(); cur = conn.cursor()
    try:
        if market:
            cur.execute("SELECT * FROM realtime_picks WHERE picked_date >= ? AND market = ? "
                        "ORDER BY picked_date DESC, rank ASC", (cutoff, str(market).lower()))
        else:
            cur.execute("SELECT * FROM realtime_picks WHERE picked_date >= ? "
                        "ORDER BY picked_date DESC, rank ASC", (cutoff,))
        return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print(f"[realtime picks] 조회 실패: {e}")
        return []
    finally:
        conn.close()


def snapshot_confluence_picks(days: int = 7) -> dict:
    """교차검증 픽과 대조군을 confluence_log에 1회씩 적재(일일 작업에서 호출).

    무엇을 대조군으로 두나. '겹친 것이 정말 더 나은가'를 재려면 **겹치지 않은 같은 종류의 픽**이
    필요하다. 여기서는 **좁은 엔진의 단독 픽**(패턴스크리너 / AI타점포착, score=1)을 대조군으로
    쓴다 — 규모가 비슷하고(주당 수십 종목 이하) 겹침 여부만 다르기 때문이다.
    시나리오 단독은 대조군으로 쓰지 않는다(400종목이라 '픽'이라고 부를 수 없다).

    종목당 1회만 남긴다(UNIQUE(ticker, event_date)). 같은 종목이 7일 내내 목록에 떠도
    event_date가 같아 INSERT OR IGNORE로 걸러진다.
    """
    from datetime import datetime as _dt
    rows = load_confluence_picks(days=days, min_engines=1)
    # 대조군에 AI타점포착 단독도 넣는다 — 하루 3종목짜리 좁은 엔진이라 '픽'이라 부를 수 있고,
    # 겹치지 않은 픽이 겹친 픽보다 나쁜지를 재는 데 딱 맞는 표본이다.
    _NARROW = ("패턴스크리너", "AI타점포착")
    keep = [r for r in rows
            if r["score"] >= 2 or any(e in r["engines"] for e in _NARROW)]
    now = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = []
    for r in keep:
        event_date = (r.get("confluence_date") if r["score"] >= 2 else r.get("first_date")) or r.get("first_date")
        if not event_date:
            continue
        payload.append((event_date, r["ticker"], r.get("name"), r.get("market"),
                        r["score"], r.get("strength"), ",".join(r.get("engines") or []),
                        r.get("rec_price"), now))
    inserted = 0
    if payload:
        conn = get_db_conn(); cur = conn.cursor()
        try:
            cur.executemany(
                """INSERT OR IGNORE INTO confluence_log
                   (event_date, ticker, name, market, score, strength, engines, rec_price, logged_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""", payload)
            conn.commit()
            inserted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        except Exception as e:
            print(f"[confluence log] 적재 실패: {e}")
        finally:
            conn.close()
    return {"candidates": len(keep), "inserted": inserted}


def confluence_hit_rate() -> dict:
    """교차검증 픽 vs 대조군(패턴스크리너 단독)의 사후 성과 비교.

    d7은 7거래일이 지나야 채워지므로 초기에는 비어 있다. 그동안도 판을 볼 수 있게
    d1/d3/d7을 **각각의 표본 수와 함께** 따로 낸다 — 기간마다 n이 다르니 섞어 보지 말 것.

    ⚠️ 승률만 보지 말 것. 표본이 적을 때 평균은 한 건에 끌려다닌다 — 중앙값을 같이 본다.
    ⚠️ 이 비교가 성립하려면 대조군과 픽이 **같은 기간**에 쌓여야 한다. 한쪽만 오래된
       구간이 섞이면 시장 방향이 차이를 만든다.
    """
    conn = get_db_conn(); cur = conn.cursor()
    try:
        cur.execute("""SELECT score, event_date, d1_return, d3_return, d7_return
                       FROM confluence_log WHERE d1_return IS NOT NULL OR d3_return IS NOT NULL
                          OR d7_return IS NOT NULL""")
        rows = [dict(r) for r in cur.fetchall()]
    except Exception as e:
        conn.close()
        return {"error": str(e)[:80], "groups": []}
    conn.close()

    def _h(rs, col):
        vals = sorted(float(r[col]) for r in rs if r[col] is not None)
        n = len(vals)
        if not n:
            return {"n": 0}
        wins = sum(1 for v in vals if v > 0)
        mid = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
        return {"n": n, "win_pct": round(wins / n * 100, 1),
                "mean_pct": round(sum(vals) / n, 2), "median_pct": round(mid, 2)}

    def _grp(rs, label):
        dates = [str(r["event_date"])[:10] for r in rs if r.get("event_date")]
        return {"label": label, "n": len(rs),
                "period": (f"{min(dates)}~{max(dates)}" if dates else None),
                "d1": _h(rs, "d1_return"), "d3": _h(rs, "d3_return"), "d7": _h(rs, "d7_return")}

    groups = [
        _grp([r for r in rows if (r["score"] or 0) >= 3], "교차검증 ×3+"),
        _grp([r for r in rows if (r["score"] or 0) == 2], "교차검증 ×2"),
        _grp([r for r in rows if (r["score"] or 0) <= 1], "대조군(단일 엔진 픽)"),
    ]
    return {"total": len(rows), "groups": groups}


def load_exit_guidance() -> dict:
    """청산 가이드 — 백테스트(screener_backtest_results)의 d1/d3/d7 사후 분포로
    최적 보유기간·목표가·손절을 제안. 승률은 진입만큼 청산이 좌우하므로."""
    out = {"samples": 0, "horizons": [], "best": None, "suggest_target": None, "suggest_stop": None}
    try:
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute("SELECT d1_return, d3_return, d7_return FROM screener_backtest_results "
                    "WHERE d1_return IS NOT NULL AND COALESCE(market, 'kr') = 'kr'")
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        if not rows:
            return out
        out["samples"] = len(rows)
        kmap = {"1일": "d1_return", "3일": "d3_return", "7일": "d7_return"}
        for label, key in kmap.items():
            vals = [r[key] for r in rows if r.get(key) is not None]
            if not vals:
                continue
            wins = [v for v in vals if v > 0]
            out["horizons"].append({
                "horizon": label, "n": len(vals),
                "avg": round(sum(vals) / len(vals), 2),
                "win_rate": round(len(wins) / len(vals) * 100, 1),
            })
        if out["horizons"]:
            best = max(out["horizons"], key=lambda h: (h["win_rate"], h["avg"]))
            out["best"] = best["horizon"]
            k = kmap[best["horizon"]]
            wv = [r[k] for r in rows if r.get(k) is not None and r[k] > 0]
            lv = [r[k] for r in rows if r.get(k) is not None and r[k] < 0]
            if wv:
                out["suggest_target"] = round(sum(wv) / len(wv), 1)
            if lv:
                out["suggest_stop"] = round(sum(lv) / len(lv), 1)
        return out
    except Exception as e:
        print(f"load_exit_guidance error: {e}")
        return out


def load_notification_feed() -> list:
    """프론트 벨 알림이 폴링하는 서버측 '완료 이벤트' 목록.
    백엔드 스케줄러가 끝낸 작업(브라우저가 꺼져 있어도 진행되는 것들)을 알림으로 노출한다.
    각 이벤트는 안정적 id를 가져 프론트가 중복 등록을 피한다(notifyDone 멱등)."""
    events = []
    try:
        conn = get_db_conn()
        cursor = conn.cursor()

        # 1. 오늘의 AI 시나리오 자동 생성 (07:50 스케줄러) — ai_cache 저장 시각 기준
        cursor.execute(
            "SELECT saved_time FROM ai_cache WHERE cache_key = 'market_scenarios_latest'"
        )
        row = cursor.fetchone()
        if row and row["saved_time"]:
            d = str(row["saved_time"])[:10]
            events.append({
                "id":    f"scenario-auto-{d}",
                "title": "오늘의 AI 시나리오 준비됨",
                "route": "/scenarios",
                "ts":    str(row["saved_time"]),
            })

        # 2. 트리거된(완료) 가격 알림 — 최근 2일
        cutoff = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            """SELECT market, ticker, name, alert_type, updated_time
               FROM price_alerts
               WHERE status = '완료' AND COALESCE(updated_time, '') >= ?
               ORDER BY updated_time DESC LIMIT 20""",
            (cutoff,)
        )
        for r in cursor.fetchall():
            r = dict(r)
            events.append({
                "id":    f"alert-{r['ticker']}-{r['alert_type']}",
                "title": f"🔔 {r.get('name') or r['ticker']} · {r['alert_type']}",
                "route": "/favorites",
                "ts":    r.get("updated_time"),
            })

        conn.close()
    except Exception as e:
        print(f"load_notification_feed error: {e}")
    return events


def save_screener_picks(picks: list, market: str = "kr"):
    """패턴 스크리너 추천 결과를 DB에 저장합니다. 당일 같은 시장 기록은 덮어씁니다(v3.220.0 시장별)."""
    try:
        _mk, _fee, _m = _scr_mkt(market)
        conn = get_db_conn()
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        cursor.execute(f"DELETE FROM screener_picks WHERE picked_date = ? AND {_mk}", (today,))
        for p in picks:
            cursor.execute(
                """INSERT INTO screener_picks
                   (picked_date, ticker, name, match_score, signal, rsi, vol_ratio, pos_52w, ma_aligned, price, hsh_label, market)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (today, _pad_kr_ticker(p.get("code", "")), p.get("name", ""),
                 p.get("match_score"), p.get("signal"), p.get("rsi"),
                 p.get("vol_ratio"), p.get("pos_52w"),
                 1 if p.get("ma_aligned") else 0, p.get("current_price"), p.get("hsh_label") or "", _m)
            )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"save_screener_picks error: {e}")


def load_latest_screener_picks(days: int = 7, market: str = "kr") -> dict:
    """[v3.136.2] 스케줄러가 매일 저장해둔 패턴 스크리너 픽을 조회한다(무과금).

    화면의 '내 패턴 스크리너'는 버튼을 눌러 그 자리에서 새로 돌리는 SSE 경로라, 매일 자동
    저장된 픽(하루 5건)은 볼 방법이 없었다. 같은 작업을 다시 돌리며 AI 비용을 또 쓰는 대신
    저장분을 바로 보여주기 위한 조회 함수.

    실측 성적도 함께 반환한다 — 이 픽들의 과거 d7 성적은 승률 29.6%·평균 -4.54%(186건)이고
    match_score는 높을수록 좋다는 관계가 확인되지 않았다(70+ 구간이 오히려 승률 20%).
    화면에 픽만 띄우면 '보이니까 사고 싶어지는' 효과가 생기므로 성적을 같이 노출한다.
    """
    try:
        _mk, _fee, _m = _scr_mkt(market)
        conn = get_db_conn()
        cur = conn.cursor()
        cur.execute(
            f"""SELECT picked_date, ticker, name, match_score, signal, rsi, vol_ratio,
                      pos_52w, ma_aligned, market, price, hsh_label
               FROM screener_picks
               WHERE picked_date >= date('now', ?) AND {_mk}
               ORDER BY picked_date DESC, match_score DESC""",
            (f"-{int(days)} day",)
        )
        picks = [dict(r) for r in cur.fetchall()]

        # 실측 성적 — 승률 탭·스크리너 백테스트와 같은 표(screener_backtest_results), 코스피 대비 [v3.214.0]
        # 종전엔 ml_training_samples d7을 0% 기준으로 세서 같은 스크리너가 화면마다 37.5%·15.4%·39.7%로 갈렸다.
        cur.execute(
            f"""SELECT d7_return - COALESCE(bench_d7_return, 0) AS r
               FROM screener_backtest_results WHERE d7_return IS NOT NULL AND {_mk}"""
        )
        rets = [x["r"] for x in cur.fetchall()]
        conn.close()

        track = None
        if rets:
            wins = sum(1 for x in rets if x > _fee)
            track = {
                "n": len(rets),
                "win_rate_pct": round(wins / len(rets) * 100, 1),
                "avg_return_pct": round(sum(rets) / len(rets), 2),
            }

        latest = picks[0]["picked_date"] if picks else None
        return {
            "picks": picks,
            "market": _m,
            "latest_date": latest,
            "days": days,
            "track_record": track,
        }
    except Exception as e:
        print(f"load_latest_screener_picks error: {e}")
        return {"picks": [], "latest_date": None, "days": days, "track_record": None, "error": str(e)}


def load_screener_feedback_stats() -> dict:
    """스크리너 피드백 통계: 추천 이력 + 리딩방 매칭/비매칭 성과 비교."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT COUNT(DISTINCT picked_date) AS days, COUNT(*) AS total FROM screener_picks"
        )
        picks_row = dict(cursor.fetchone() or {})

        cursor.execute(
            """SELECT COALESCE(screener_matched, 0) AS matched,
                      COUNT(*) AS cnt,
                      SUM(CASE WHEN profit > 0 THEN 1 ELSE 0 END) AS wins,
                      AVG(profit_pct) AS avg_pct
               FROM trade_history
               WHERE LOWER(COALESCE(trade_source,'')) LIKE '%리딩방%'
               GROUP BY COALESCE(screener_matched, 0)"""
        )
        groups = {"matched": {"cnt": 0, "wins": 0, "win_rate": 0, "avg_pct": 0},
                  "unmatched": {"cnt": 0, "wins": 0, "win_rate": 0, "avg_pct": 0}}
        for r in cursor.fetchall():
            d = dict(r)
            key = "matched" if d["matched"] == 1 else "unmatched"
            cnt = d["cnt"] or 0
            wins = d["wins"] or 0
            groups[key] = {
                "cnt": cnt,
                "wins": wins,
                "win_rate": round(wins / cnt * 100, 1) if cnt else 0,
                "avg_pct": round(d["avg_pct"] or 0, 2),
            }
        conn.close()
        return {
            "pick_days": picks_row.get("days", 0),
            "total_picks": picks_row.get("total", 0),
            **groups,
        }
    except Exception as e:
        print(f"load_screener_feedback_stats error: {e}")
        return {"pick_days": 0, "total_picks": 0,
                "matched": {"cnt": 0, "wins": 0, "win_rate": 0, "avg_pct": 0},
                "unmatched": {"cnt": 0, "wins": 0, "win_rate": 0, "avg_pct": 0}}


def match_screener_for_trade(ticker: str, sell_date: str) -> bool:
    """매도 종목이 최근 7일 이내 스크리너 추천 종목이면 trade_history에 screener_matched=1 기록."""
    try:
        conn = get_db_conn()
        cursor = conn.cursor()
        padded = _pad_kr_ticker(ticker)
        sell_day = sell_date[:10] if sell_date else datetime.now().strftime("%Y-%m-%d")
        cutoff = (datetime.strptime(sell_day, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
        cursor.execute(
            "SELECT id FROM screener_picks WHERE ticker = ? AND picked_date >= ? AND picked_date <= ?",
            (padded, cutoff, sell_day)
        )
        matched = cursor.fetchone() is not None
        if matched:
            cursor.execute(
                "UPDATE trade_history SET screener_matched = 1 WHERE ticker = ? AND SUBSTR(sell_date, 1, 10) = ? AND LOWER(COALESCE(trade_source,'')) LIKE '%리딩방%'",
                (padded, sell_day)
            )
            conn.commit()
        conn.close()
        return matched
    except Exception as e:
        print(f"match_screener_for_trade error: {e}")
        return False

