"""스톡시 워치독 (v3.227.0) — 컴퓨터만 켜져 있으면 꺼진 서버를 알아서 다시 띄운다.

배경: 12-03 15:09 백엔드·프론트가 꺼진 뒤 12-08 아침까지 5일간 아무도 몰랐다.
서버가 죽으면 서버 안의 실패 알림도 같이 죽으므로, 감시는 반드시 서버 바깥에 있어야 한다.

실행: 윈도우 작업 스케줄러가 3분마다 pythonw로 이 파일을 1회 실행한다(창 없음).
      등록/해제 = 스톡시_워치독_등록.bat / 스톡시_워치독_해제.bat

규칙
- 구성요소 4개(백엔드 8000·프론트 3000·프록시 3500·터널 cloudflared)를 각각 본다.
- 연속 2회(≈6분) 죽어 있어야 손댄다 — --reload 재시작·사용자의 재시작.bat 진행 중을 건드리지 않게.
- 죽은 것만 띄운다(살아 있는 건 그대로). 띄운 뒤 6분은 기다린다(백엔드 기동이 느리다).
- 백엔드가 포트는 잡고 있는데 응답이 없으면(hang) 연속 4회(≈9~12분) 뒤 백엔드만 죽였다 띄운다.
- 1시간에 3번 넘게 살려도 또 죽으면 멈추고 텔레그램으로 "직접 확인" 요청(무한 재시작 방지).
- 스톡시_가동_중단.bat 이 만든 .watchdog_paused 가 있으면 아무것도 안 한다(일부러 끈 것).
  stockcy_silent_run.vbs(재시작.bat 포함)가 실행되면 이 표시를 지운다.
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, ".watchdog_state.json")
PAUSED = os.path.join(ROOT, ".watchdog_paused")
LOG = os.path.join(ROOT, "watchdog.log")
PY = os.path.join(ROOT, "venv", "Scripts", "python.exe")
NODE_PATH = r"C:\Program Files\nodejs"

FAIL_BEFORE_START = 2      # 연속 실패 n회 → 띄움
HANG_BEFORE_KILL = 4       # 포트는 열렸는데 무응답 n회(≈9~12분) → 백엔드 강제 재시작.
                           #   --reload 재기동이 1.5~4분 걸리는 걸 실측(12-08) — 그보다 넉넉히.
COOLDOWN_SEC = 6 * 60      # 띄운 뒤 판단 유예
MAX_RESTARTS_PER_HOUR = 3

# CREATE_NO_WINDOW | NEW_PROCESS_GROUP. DETACHED_PROCESS는 쓰지 않는다 — 콘솔 없는 cmd가 띄운
# python/node가 새 콘솔 창을 만들어 버린다. 숨은 콘솔을 자식이 물려받게 하는 게 맞다.
NO_WINDOW = 0x08000000 | 0x00000200
BREAKAWAY = 0x01000000   # 작업 스케줄러 job에서 분리 — 워치독이 끝나도 띄운 서버가 같이 죽지 않게

# vbs(stockcy_silent_run.vbs)와 같은 명령 — 한쪽을 바꾸면 다른 쪽도 맞출 것
START_CMD = {
    "backend": f'cmd.exe /c cd /d "{ROOT}" && .\\venv\\Scripts\\python.exe -m uvicorn api.main:app --host 0.0.0.0 --port 8000 --reload',
    "frontend": f'cmd.exe /c set PATH=%PATH%;{NODE_PATH}\\ && cd /d "{ROOT}\\frontend" && call npm run start',
    "proxy": f'cmd.exe /c set PATH=%PATH%;{NODE_PATH}\\ && cd /d "{ROOT}" && node scratch\\dev_proxy.js',
    "tunnel": f'cmd.exe /c cd /d "{ROOT}" && .\\venv\\Scripts\\python.exe scratch\\run_cloudflared.py',
}
LABEL = {"backend": "백엔드(8000)", "frontend": "프론트(3000)", "proxy": "프록시(3500)", "tunnel": "터널(cloudflared)"}


def log(msg: str):
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 2_000_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except Exception:
        pass


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return True
    except OSError:
        return False


def http_ok(url: str, timeout: int = 20) -> bool:
    """응답이 오기만 하면 살아 있음(5xx 제외). urlopen은 404 등을 예외(HTTPError)로 던지므로
    따로 받아야 한다 — 안 그러면 멀쩡한 백엔드를 '멈춤'으로 세어 죽인다(12-08 첫 실행에서 발견)."""
    import urllib.error
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:
        return False


def process_running(image: str) -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
                             capture_output=True, text=True, timeout=15,
                             creationflags=0x08000000).stdout
        return image.lower() in out.lower()
    except Exception:
        return True   # 확인 실패 시 '살아 있음'으로 — 오판으로 중복 실행하는 것보다 낫다


def check() -> dict:
    """구성요소별 상태: ok / down / hang"""
    st = {}
    if http_ok("http://127.0.0.1:8000/api/health"):   # async 엔드포인트 — 스레드풀이 막혀도 즉시 응답
        st["backend"] = "ok"
    else:
        st["backend"] = "hang" if port_open(8000) else "down"
    st["frontend"] = "ok" if port_open(3000) else "down"
    st["proxy"] = "ok" if port_open(3500) else "down"
    st["tunnel"] = "ok" if process_running("cloudflared.exe") else "down"
    return st


def kill_backend():
    """재시작.bat STOP 1~3과 같은 대상만 — 백엔드 파이썬(uvicorn/api.main/reload 자식)과 8000 점유자."""
    ps = ("Get-CimInstance Win32_Process | Where-Object { ($_.Name -eq 'python.exe') -and "
          "($_.CommandLine -like '*uvicorn*' -or $_.CommandLine -like '*api.main*' -or "
          "$_.CommandLine -like '*multiprocessing.spawn*' -or $_.CommandLine -like '*spawn_main*') } | "
          "ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }")
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=60, creationflags=0x08000000)
    time.sleep(3)


def start(name: str):
    kw = dict(cwd=ROOT, shell=False, stdin=subprocess.DEVNULL,
              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        subprocess.Popen(START_CMD[name], creationflags=NO_WINDOW | BREAKAWAY, **kw)
    except OSError:   # job이 분리를 허용하지 않으면 그냥 띄운다
        subprocess.Popen(START_CMD[name], creationflags=NO_WINDOW, **kw)


def notify(text: str):
    try:
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        os.chdir(ROOT)
        from telegram_bot import send_message
        send_message(text)
    except Exception as e:
        log(f"텔레그램 실패: {e}")


def load_state() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s: dict):
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False)
    except Exception:
        pass


def main():
    if os.path.exists(PAUSED):
        return   # 사용자가 일부러 끈 상태
    s = load_state()
    now = time.time()
    if now < s.get("cooldown_until", 0):
        return
    if s.get("gave_up_until", 0) > now:
        return

    st = check()
    fails = s.get("fails", {})
    first_seen = s.get("first_seen", {})
    for k, v in st.items():
        if v == "ok":
            fails[k] = 0
            first_seen.pop(k, None)
        else:
            fails[k] = fails.get(k, 0) + 1
            first_seen.setdefault(k, now)

    todo = [k for k, v in st.items() if v == "down" and fails[k] >= FAIL_BEFORE_START]
    hang = st["backend"] == "hang" and fails["backend"] >= HANG_BEFORE_KILL
    if hang:
        todo = ["backend"] + [k for k in todo if k != "backend"]

    if todo:
        hist = [t for t in s.get("restarts", []) if now - t < 3600]
        if len(hist) >= MAX_RESTARTS_PER_HOUR:
            s["gave_up_until"] = now + 3600
            log(f"포기: 1시간 {len(hist)}회 재시작에도 다시 죽음 — {todo}")
            notify("🚨 <b>서버 자동 복구 중단</b>\n\n"
                   f"1시간 동안 {len(hist)}번 다시 띄웠는데 또 꺼졌습니다: "
                   f"{', '.join(LABEL[k] for k in todo)}\n"
                   "코드 오류일 수 있습니다. backend.log 끝부분을 확인하거나 스톡시_재시작.bat 을 실행하세요.\n"
                   "<i>1시간 뒤 워치독이 다시 시도합니다.</i>")
        else:
            if hang:
                log("백엔드 무응답(hang) → 강제 종료")
                kill_backend()
            for k in todo:
                start(k)
                log(f"재시작: {k} (상태 {st[k]}, 연속 {fails[k]}회)")
                fails[k] = 0
            mins = int((now - min(first_seen.get(k, now) for k in todo)) / 60) + 3
            hist.append(now)
            s["restarts"] = hist
            s["cooldown_until"] = now + COOLDOWN_SEC
            for k in todo:
                first_seen.pop(k, None)
            why = "응답 없음(멈춤)" if hang else "꺼져 있음"
            notify("🔧 <b>서버 자동 복구</b>\n\n"
                   f"{why}: <b>{', '.join(LABEL[k] for k in todo)}</b>\n"
                   f"감지 후 약 {mins}분 만에 다시 띄웠습니다. 1~2분 뒤 정상화됩니다.\n"
                   f"<i>최근 1시간 자동 복구 {len(hist)}회</i>")
    s["fails"], s["first_seen"] = fails, first_seen
    s["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    s["last_status"] = st
    save_state(s)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"워치독 오류: {e}")
