import os
import re
import requests

_TG_LIMIT = 4000   # 텔레그램 한도 4096자 — 여유를 둔다. 넘으면 400으로 통째 거절된다.


def _get_credentials() -> tuple[str, str] | tuple[None, None]:
    try:
        from db import load_telegram_config
        token, chat_id = load_telegram_config()
        if token and chat_id:
            return token, chat_id
    except Exception:
        pass
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if token and chat_id:
        return token, chat_id
    return None, None


def esc(s) -> str:
    """parse_mode=HTML 안전 이스케이프 (&, <, > 만 처리)."""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def short_error(e) -> str:
    """API 오류 원문(영어 JSON) 대신 사람이 읽을 한 줄. 메시지에 오류를 실을 땐 반드시 이걸 거친다."""
    s = str(e)
    low = s.lower()
    if ("credit" in low or "insufficient_quota" in low or "402" in s
            or "prepayment" in low or "resource_exhausted" in low):
        return "AI 크레딧 소진 (Gemini·OpenAI 결제 화면에서 충전 필요)"
    if "429" in s or "rate limit" in low:
        return "AI 호출 한도 초과 (잠시 후 자동 재시도)"
    if "timeout" in low or "timed out" in low or "시간이 초과" in s:
        return "AI 응답 시간 초과"
    if "api key" in low or "401" in s or "403" in s:
        return "AI API 키 오류"
    return s.split("\n")[0][:80]


def _md_to_html(text: str) -> str:
    """마크다운 굵게(**x**, *x*)를 HTML <b>로. 호출부가 마크다운으로 써도 별표가 그대로 찍히지 않게."""
    text = re.sub(r"\*\*([^*\n]+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*([^*\n\s][^*\n]*?)\*(?![\w*])", r"<b>\1</b>", text)
    return text


def _strip_tags(text: str) -> str:
    t = re.sub(r"</?(b|i|u|s|code|pre|a)(\s[^>]*)?>", "", text)
    return t.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _chunks(text: str, limit: int = _TG_LIMIT) -> list[str]:
    """한도를 넘으면 빈 줄(단락) 경계로 나눈다. 단락 하나가 너무 길면 줄 단위로."""
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    for para in text.split("\n\n"):
        piece = para if not cur else "\n\n" + para
        if len(cur) + len(piece) <= limit:
            cur += piece
            continue
        if cur:
            out.append(cur)
        cur = ""
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            out.append(para[:cut])
            para = para[cut:].lstrip("\n")
        cur = para
    if cur:
        out.append(cur)
    return out


def _post(token: str, target: str, text: str, html: bool) -> requests.Response | None:
    try:
        payload = {"chat_id": target, "text": text, "disable_web_page_preview": True}
        if html:
            payload["parse_mode"] = "HTML"
        return requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload, timeout=8)
    except Exception:
        return None


def send_message(text: str, chat_id: str | None = None) -> bool:
    """텔레그램 봇으로 메시지를 전송합니다. (공유 봇 토큰 + 대상 chat_id)
    chat_id 를 주면 그 사용자에게, 없으면 전역 기본 챗(관리자)으로 보냅니다.
    봇 토큰이나 대상 챗이 없으면 False.

    - 마크다운 굵게는 HTML로 바꿔 보낸다.
    - 4096자를 넘으면 나눠 보낸다(예전엔 통째로 거절돼 조용히 사라졌다).
    - HTML 파싱 오류(AI 글에 섞인 '<' 등)로 거절되면 태그를 걷어낸 일반 텍스트로 다시 보낸다."""
    token, default_chat = _get_credentials()
    if not token:
        return False
    target = (chat_id or "").strip() or default_chat
    if not target:
        return False
    ok_all = True
    for part in _chunks(_md_to_html(str(text or "").strip())):
        r = _post(token, target, part, html=True)
        if r is not None and r.ok:
            continue
        if r is not None and r.status_code == 400:
            r = _post(token, target, _strip_tags(part), html=False)
            if r is not None and r.ok:
                continue
        ok_all = False
    return ok_all


def send_price_alert(market: str, ticker: str, name: str,
                     alert_type: str, current_price: float, target_price: float,
                     chat_id: str | None = None) -> bool:
    """가격 알림 전용 포맷 메시지를 전송합니다. chat_id 주면 해당 사용자에게 발송."""
    flag = "🇰🇷" if market == "국내" else "🇺🇸"
    currency = "₩" if market == "국내" else "$"

    if market == "국내":
        fmt = lambda p: f"{int(p):,}"
    else:
        fmt = lambda p: f"{p:,.2f}"

    emoji_map = {
        "상승돌파": "🚀",
        "하락돌파": "🔴",
        "매수진입": "🟢",
        "AI매수가 도달": "🟢",
        "AI목표가 도달": "🚀",
        "AI손절가 도달": "🔴",
    }
    emoji = emoji_map.get(alert_type, "🔔")

    gap = (current_price / target_price - 1) * 100 if target_price else 0
    text = (
        f"{emoji} <b>{esc(name)}</b> {flag} {esc(alert_type)}\n"
        f"현재 <b>{currency}{fmt(current_price)}</b> · 목표 {currency}{fmt(target_price)} ({gap:+.1f}%)\n"
        f"<i>{esc(ticker)}</i>"
    )
    return send_message(text, chat_id)


def is_configured() -> bool:
    """환경변수에 텔레그램 설정이 있는지 확인합니다."""
    token, _ = _get_credentials()
    return token is not None
