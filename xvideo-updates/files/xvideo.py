#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
X(트위터) 영상 검색·미리보기·다운로드 — 윈도우 GUI 판 (xvideo.py)  v2.1.0

- 로컬 HTTP 서버(127.0.0.1, 자동 포트)가 화면(ui.html)과 API 를 제공한다.
- Microsoft Edge(또는 Chrome)를 앱 모드(--app=...)로 띄워 독립 윈도우 프로그램처럼 보여 준다.
- 검색은 이 PC 의 Edge/Chrome 전용 프로필(browser_profile)을 CDP 로 조종해
  x.com 검색 결과를 읽는다. (평소에는 headless 로 조용히, 막히면 일반 창으로 대체)
  v2.1 부터는 스크롤 단계마다 DOM 의 <article> 을 즉시 모아 두므로(X 의 가상 스크롤로
  위쪽 글이 화면에서 사라져도) 비팔로우 영상까지 훨씬 많이 모인다.
  검색 모드: combo(통합·기본) / live(최신순 네이티브 동영상) / foryou(추천 피드) / video(인기 동영상)
- X 글 주소를 직접 붙여넣어 목록에 추가할 수 있다.
- 미리보기는 yt-dlp 로 영상 주소를 얻어 HTML5 <video> 로 바로 재생한다.
- 다운로드·예약(다운로드 예약 대기열)은 downloads/<검색어>/<tweet_id>.mp4 로 저장한다.
- 추가 pip 패키지 없이 표준 라이브러리 + yt-dlp / websocket-client / beautifulsoup4 만 쓴다.
- 업그레이드는 사용자 본인의 GitHub Pages(xvideo-updates/version.json)만 본다.
  (v1 처럼 외부의 임의 페이지가 코드를 덮어쓰지 않는다. 파일마다 SHA-256 을 검증한 뒤 교체한다.)
"""

import hashlib
import json
import html
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# --------------------------------------------------------------------------
# 기본 경로·상수
# --------------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
VERSION = "2.1.0"
IS_WIN = os.name == "nt"

# 업데이트 채널 — 사용자 본인 GitHub(bgl730910-dotcom) 의 Pages/raw 만 사용한다.
# (v1 이 쓰던 외부 붙여넣기 페이지는 다시 쓰지 않는다)
UPDATE_MANIFEST_URLS = (
    "https://raw.githubusercontent.com/bgl730910-dotcom/bgl730910-dotcom.github.io/main/xvideo-updates/version.json",
    "https://bgl730910-dotcom.github.io/xvideo-updates/version.json",
)
UPDATE_ALLOWED_HOSTS = (
    "raw.githubusercontent.com",
    "bgl730910-dotcom.github.io",
    "objects.githubusercontent.com",
)
UPDATE_ALLOWED_FILES = ("xvideo.py", "ui.html", "README_사용법.txt")
UPDATE_MAX_FILE_BYTES = 8 * 1024 * 1024
UPDATE_MANIFEST_BYTES = 512 * 1024
UPDATE_DIR = APP_DIR / "update_tmp"

PROFILE_DIR = APP_DIR / "browser_profile"   # X 로그인·검색용 전용 프로필 (CDP)
UI_PROFILE_DIR = APP_DIR / "ui_profile"     # 앱 모드 창 전용 프로필
COOKIE_FILE = APP_DIR / "cookies.txt"
DOWNLOAD_DIR = APP_DIR / "downloads"
ARCHIVE_FILE = DOWNLOAD_DIR / "archive.txt"
SCHEDULE_FILE = APP_DIR / "schedules.json"
RUNTIME_FILE = APP_DIR / "app_runtime.json"
LOG_FILE = APP_DIR / "실행로그.txt"
UI_FILE = APP_DIR / "ui.html"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0

# --------------------------------------------------------------------------
# 로그
# --------------------------------------------------------------------------
_LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    """실행로그.txt 에 남긴다. (pythonw 처럼 콘솔이 없어도 안전)"""
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with _LOG_LOCK:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _redirect_std_streams() -> None:
    """pythonw.exe 로 실행하면 sys.stdout/stderr 가 None 이다 → 로그 파일로 돌린다."""
    try:
        if sys.stdout is None:
            sys.stdout = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        if sys.stderr is None:
            sys.stderr = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    except Exception:
        pass


def show_error_box(text: str) -> None:
    """치명 오류를 윈도우 메시지 상자로 보여 준다. (tkinter 없이 ctypes 만 사용)"""
    if not IS_WIN:
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, str(text)[:1800], "X 영상 검색", 0x10)
    except Exception:
        pass


# --------------------------------------------------------------------------
# 전역 상태
# --------------------------------------------------------------------------
STATE_LOCK = threading.RLock()
BROWSER_LOCK = threading.Lock()   # Edge/Chrome(CDP) 조종은 한 번에 하나만
DL_LOCK = threading.Lock()        # 다운로드(yt-dlp)는 한 번에 하나만
SCHED_LOCK = threading.RLock()    # 예약 대기열
PREVIEW_LOCK = threading.Lock()
UPDATE_LOCK = threading.Lock()    # 업데이트(내려받기·교체)는 한 번에 하나만
ENRICH_LOCK = threading.Lock()    # 직접 추가한 링크의 정보 보강(yt-dlp)은 하나씩

SHUTDOWN_EVENT = threading.Event()
UI_CONNECTED = threading.Event()

# 프로그램이 띄운 자식 프로세스(브라우저·yt-dlp) — 종료할 때 남김없이 정리한다
CHILD_LOCK = threading.Lock()
CHILD_PROCS = {}


def _track_child(proc) -> None:
    try:
        with CHILD_LOCK:
            CHILD_PROCS[proc.pid] = proc
    except Exception:
        pass


def _untrack_child(proc) -> None:
    try:
        with CHILD_LOCK:
            CHILD_PROCS.pop(proc.pid, None)
    except Exception:
        pass


def _kill_proc(proc) -> None:
    try:
        if proc and proc.poll() is None:
            if IS_WIN:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=_CREATE_NO_WINDOW, timeout=8,
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except Exception:
                    proc.kill()
    except Exception:
        pass


def kill_all_children() -> None:
    with CHILD_LOCK:
        procs = list(CHILD_PROCS.values())
        CHILD_PROCS.clear()
    for p in procs:
        _kill_proc(p)

STATE = {
    "login": {"state": "unknown", "message": "X 로그인 상태를 확인하는 중..."},
    "search": {
        "running": False, "keyword": "", "scrolls": 0, "progress": "",
        "error": "", "done": False, "count": 0, "started_at": 0, "finished_at": 0,
        "mode": "combo", "found": 0,
    },
    "items": [],
    "keyword": "",
}

# 업데이트 상태 (UI 에 그대로 전달한다)
UPDATE_STATE = {
    "state": "idle",          # idle | checking | uptodate | available | downloading | done | error
    "current": VERSION,
    "latest": "",
    "notes": "",
    "message": "",
    "has_update": False,
    "checked_at": 0,
    "progress": "",
    "applied": [],
    "released": "",
}
UPDATE_STATE_LOCK = threading.RLock()

# 검색 모드 — 화면(ui.html)과 API 가 같은 값을 쓴다
SEARCH_MODES = ("combo", "live", "foryou", "video")
MODE_LABELS = {
    "combo": "통합 많이 찾기",
    "live": "최신순 영상",
    "foryou": "추천 피드",
    "video": "인기 동영상",
}
SCROLL_WAIT = 1.8                 # 스크롤 후 새 글이 붙을 때까지 기다리는 시간(초)
FOR_YOU_FOLDER = "추천피드"
MANUAL_FOLDER = "직접추가"
MANUAL_TEXT = "(직접 추가한 링크)"

DL_STATES = {}          # tweet_id -> {"state": queued|running|done|failed|exists, "pct": 0~100, "msg": str}
EVENTS = []             # 최근 알림 (토스트용)
_EVENT_SEQ = 0
EVENT_LOCK = threading.Lock()

SCHEDULES = []          # schedules.json 의 예약 목록 (load_schedules 로 채움)
_SCHED_RUNNER = {"thread": None}
LOGIN_THREAD = {"thread": None}

PREVIEW_CACHE = {}      # tweet_url -> (timestamp, video_url)
PREVIEW_TTL = 300.0

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# --------------------------------------------------------------------------
# 알림(이벤트)
# --------------------------------------------------------------------------
def add_event(text: str, kind: str = "info") -> None:
    global _EVENT_SEQ
    with EVENT_LOCK:
        _EVENT_SEQ += 1
        EVENTS.append({"id": _EVENT_SEQ, "text": text, "kind": kind, "time": time.time()})
        if len(EVENTS) > 40:
            del EVENTS[:-40]


def set_login(state: str, message: str) -> None:
    with STATE_LOCK:
        STATE["login"] = {"state": state, "message": message}
    log(f"login -> {state}: {message}")


# --------------------------------------------------------------------------
# 검색 결과 HTML 파싱
# --------------------------------------------------------------------------
_VIDEO_THUMB_HINTS = (
    "amplify_video_thumb",
    "ext_tw_video_thumb",
    "video_thumb",
    "tweet_video_thumb",
)


def _normalize_poster(url: str) -> str:
    """썸네일 URL 을 검증하고 카드에 맞는 해상도(name=medium)로 맞춘다."""
    if not url:
        return ""
    u = html.unescape(url.strip())
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith("http"):
        return ""
    try:
        p = urllib.parse.urlsplit(u)
    except Exception:
        return ""
    host = (p.hostname or "").lower()
    if host != "pbs.twimg.com":
        return ""
    if p.path.lower().endswith((".mp4", ".m3u8")):
        return ""
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if k != "name"]
    q.append(("name", "medium"))
    return urllib.parse.urlunsplit((p.scheme or "https", p.netloc, p.path, urllib.parse.urlencode(q), ""))


def _normalize_avatar(url: str) -> str:
    if not url:
        return ""
    u = html.unescape(url.strip())
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith("http"):
        return ""
    try:
        p = urllib.parse.urlsplit(u)
    except Exception:
        return ""
    if (p.hostname or "").lower() != "pbs.twimg.com":
        return ""
    if "profile_images" not in p.path:
        return ""
    return urllib.parse.urlunsplit((p.scheme or "https", p.netloc, p.path, p.query, ""))


def _meta_from_article_tag(a) -> dict | None:
    """BeautifulSoup article 태그 하나에서 동영상 트윗 정보를 뽑는다."""
    # 대표 링크: <time> 을 감싼 <a href="/user/status/id"> 를 우선 (인용 트윗 오인 방지)
    link = None
    tm = a.find("time")
    if tm is not None:
        link = tm.find_parent("a", href=lambda h: h and "/status/" in h)
    if link is None:
        link = a.find("a", href=lambda h: h and "/status/" in h)
    if link is None:
        return None
    m = re.search(r"/([^/]+)/status/(\d+)", link.get("href", ""))
    if not m:
        return None
    user, tid = m.group(1), m.group(2)

    if not (
        a.find(attrs={"data-testid": "videoPlayer"})
        or a.find(attrs={"data-testid": "videoComponent"})
        or a.find("video")
    ):
        return None

    # 작성자 표시 이름
    nm = a.find(attrs={"data-testid": "User-Name"})
    name = user
    if nm is not None:
        anchors = nm.find_all("a", href=True)
        if anchors:
            txt = anchors[0].get_text(" ", strip=True)
            if txt and not txt.startswith("@"):
                name = txt
        if name == user:
            raw = nm.get_text(" ", strip=True)
            raw = re.sub(r"\s*@\w+", "", raw)
            raw = raw.split("·")[0].strip()
            if raw:
                name = raw

    # 본문
    tx = a.find(attrs={"data-testid": "tweetText"})
    text = tx.get_text(" ", strip=True) if tx is not None else ""

    # 날짜
    when = tm.get("datetime") if tm is not None else ""

    # 아바타
    avatar = ""
    avbox = a.find(attrs={"data-testid": "Tweet-User-Avatar"})
    if avbox is not None:
        img = avbox.find("img")
        if img is not None:
            avatar = _normalize_avatar(img.get("src") or "")
    if not avatar:
        for img in a.find_all("img"):
            src = img.get("src") or ""
            if "profile_images" in src:
                avatar = _normalize_avatar(src)
                if avatar:
                    break

    # 동영상 썸네일 (poster / pbs.twimg.com 썸네일 이미지)
    poster = ""
    for v in a.find_all("video"):
        p = _normalize_poster(v.get("poster") or "")
        if p:
            poster = p
            break
    if not poster:
        for img in a.find_all("img"):
            src = img.get("src") or img.get("data-src") or ""
            if "pbs.twimg.com" in src and any(h in src for h in _VIDEO_THUMB_HINTS):
                p = _normalize_poster(src)
                if p:
                    poster = p
                    break
    if not poster:
        node = a.find(attrs={"data-testid": "videoPlayer"}) or a.find(attrs={"data-testid": "videoComponent"})
        if node is not None:
            for img in node.find_all("img"):
                p = _normalize_poster(img.get("src") or "")
                if p:
                    poster = p
                    break

    return {
        "id": tid,
        "user": user,
        "name": name,
        "when": when,
        "text": text,
        "url": f"https://x.com/{user}/status/{tid}",
        "poster": poster,
        "avatar": avatar,
    }


def parse_search_html(html_text: str) -> list:
    """검색 결과 페이지 HTML 에서 동영상 트윗 목록을 뽑는다."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        return _parse_with_regex(html_text)

    soup = BeautifulSoup(html_text or "", "html.parser")
    out, seen = [], set()
    for a in soup.find_all("article"):
        try:
            meta = _meta_from_article_tag(a)
        except Exception:
            meta = None
        if not meta or meta["id"] in seen:
            continue
        seen.add(meta["id"])
        out.append(meta)
    return out


def parse_article_fragments(fragments) -> list:
    """스크롤 단계마다 긁은 <article> 조각들(outerHTML 문자열)을 영상 트윗 목록으로 바꿈다."""
    out = []
    seen = set()
    for frag in fragments or []:
        s = (frag or "").strip()
        if not s or "status/" not in s:
            continue
        if "videoPlayer" not in s and "videoComponent" not in s and "<video" not in s:
            continue
        try:
            metas = parse_search_html(s)
        except Exception:
            metas = []
        if not metas:
            try:
                metas = _parse_with_regex(s)
            except Exception:
                metas = []
        for m in metas:
            if not m or not m.get("id") or m["id"] in seen:
                continue
            seen.add(m["id"])
            out.append(m)
    return out


class ResultCollector:
    """스크롤 단계마다 발견한 영상을 tweet_id 기준으로 누적한다.

    X 는 가상 스크롤이라 위로 올라간 글을 DOM 에서 지운다. 그래서 마지막에 한 번만
    outerHTML 을 읽으면 위쪽 글을 다 놓친다. 이 누적기가 v2.1 의 검색량 개선 핵심이다.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.items = []
        self.seen = {}

    def add(self, metas) -> int:
        added = 0
        with self._lock:
            for m in metas or []:
                if not m or not m.get("id"):
                    continue
                tid = m["id"]
                if tid in self.seen:
                    # 먼저 본 사본에 빈 값이 있으면 나중 사본에서 보충한다
                    prev = self.seen[tid]
                    for k in ("poster", "avatar", "text", "name", "when"):
                        if not prev.get(k) and m.get(k):
                            prev[k] = m[k]
                    continue
                self.seen[tid] = m
                self.items.append(m)
                added += 1
        return added

    def add_fragments(self, fragments) -> int:
        return self.add(parse_article_fragments(fragments))

    def add_html(self, html_text: str) -> int:
        """한 페이지의 HTML 전체에서도 받을 수 있다(디버깅·오프라인 대체 경로)."""
        return self.add(parse_search_html(html_text or ""))

    def snapshot(self) -> list:
        with self._lock:
            return [dict(x) for x in self.items]

    def __len__(self) -> int:
        with self._lock:
            return len(self.items)


def _parse_with_regex(html_text: str) -> list:
    """beautifulsoup4 가 없을 때를 위한 정규식 대체 파서."""
    out, seen = [], set()
    for p in (html_text or "").split("<article")[1:]:
        if "videoPlayer" not in p and "videoComponent" not in p and "<video" not in p:
            continue
        m = None
        tm = re.search(r'<a[^>]+href="/([^"/]+)/status/(\d+)"[^>]*>\s*<time', p)
        if tm:
            m = tm
        else:
            m = re.search(r'href="/([^"/]+)/status/(\d+)"', p)
        if not m:
            continue
        user, tid = m.group(1), m.group(2)
        if tid in seen:
            continue
        seen.add(tid)
        dm = re.search(r'<time[^>]*datetime="([^"]+)"', p)
        txm = re.search(r'data-testid="tweetText"[^>]*>(.*?)</div>', p, re.S)
        text = html.unescape(re.sub(r"<[^>]+>", " ", txm.group(1))).strip() if txm else ""
        text = re.sub(r"\s+", " ", text)
        poster = ""
        pm = re.search(r'<video[^>]+poster="([^"]+)"', p)
        if pm:
            poster = _normalize_poster(pm.group(1))
        if not poster:
            im = re.search(
                r'<img[^>]+src="(https://pbs\.twimg\.com/(?:amplify_video_thumb|ext_tw_video_thumb)[^"]+)"', p
            )
            if im:
                poster = _normalize_poster(im.group(1))
        av = ""
        avm = re.search(r'<img[^>]+src="(https://pbs\.twimg\.com/profile_images/[^"]+)"', p)
        if avm:
            av = _normalize_avatar(avm.group(1))
        name = user
        nm = re.search(r'data-testid="User-Name"[^>]*>.*?<a[^>]*href="/[^"]+"[^>]*>.*?<span[^>]*>([^<]+)</span>', p, re.S)
        if nm:
            cand = html.unescape(nm.group(1)).strip()
            if cand and not cand.startswith("@"):
                name = cand
        out.append(
            {
                "id": tid,
                "user": user,
                "name": name,
                "when": dm.group(1) if dm else "",
                "text": text,
                "url": f"https://x.com/{user}/status/{tid}",
                "poster": poster,
                "avatar": av,
            }
        )
    return out


# --------------------------------------------------------------------------
# Edge/Chrome 원격 제어 (CDP)
# --------------------------------------------------------------------------
class CDP:
    """브라우저 탭 하나를 websocket 으로 조종하는 최소 도구."""

    def __init__(self, ws_url: str):
        import websocket  # websocket-client

        self.ws = websocket.create_connection(ws_url, timeout=60, suppress_origin=True)
        self.n = 0

    def send(self, method: str, params: dict | None = None, timeout: float = 60):
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            try:
                raw = self.ws.recv()
            except Exception as e:
                raise RuntimeError(f"CDP 수신 실패: {e}")
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP 오류 {method}: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"CDP 응답 없음: {method}")

    def eval(self, expr: str, timeout: float = 60):
        r = self.send(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if r.get("exceptionDetails"):
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return r.get("result", {}).get("value")

    def goto(self, url: str, wait: float = 4.0):
        self.send("Page.navigate", {"url": url})
        time.sleep(wait)

    def cookies(self):
        try:
            return self.send("Storage.getCookies").get("cookies", [])
        except Exception:
            return self.send("Network.getAllCookies").get("cookies", [])

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _find_browser() -> str:
    """설치된 Edge 또는 Chrome 실행 파일 찾기."""
    env = os.environ.get("XV_BROWSER")
    if env and Path(env).exists():
        return env
    cands = []
    if IS_WIN:
        for base in (
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not base:
                continue
            cands += [
                rf"{base}\Microsoft\Edge\Application\msedge.exe",
                rf"{base}\Google\Chrome\Application\chrome.exe",
            ]
    else:
        cands += [
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
            "/usr/bin/microsoft-edge",
        ]
        cache = Path.home() / ".cache/ms-playwright"
        if cache.exists():
            for p in cache.glob("chromium-*/chrome-linux*/chrome"):
                cands.insert(0, str(p))
    for c in cands:
        if c and Path(c).exists():
            return c
    raise RuntimeError(
        "Edge 또는 Chrome 을 찾지 못했습니다. Windows 10/11 이면 Edge 가 기본으로 있습니다."
    )


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _json_api(port: int, path: str, method: str = "GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _browser_env() -> dict:
    """브라우저는 프록시 환경변수 없이 띄운다 (진짜 사용자 PC 처럼)."""
    if os.environ.get("XV_KEEP_PROXY") == "1":
        return dict(os.environ)
    return {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}


class BrowserSession:
    """전용 프로필로 Edge/Chrome 을 띄우고 탭 하나를 잡는다."""

    def __init__(self, headless: bool = True, profile: Path | None = None,
                 window_size: str = "1360,960", extra_args: list | None = None):
        self.browser = _find_browser()
        self.port = _free_port()
        self.proc = None
        self.cdp = None
        self._headless = headless
        self._profile = Path(profile) if profile else PROFILE_DIR
        args = [
            self.browser,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self._profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--remote-allow-origins=*",
            f"--window-size={window_size}",
            "--disable-blink-features=AutomationControlled",
        ]
        if headless:
            args.append("--headless=new")
        if not IS_WIN:
            args.insert(1, "--no-sandbox")
            args.insert(1, "--disable-dev-shm-usage")
        if os.environ.get("XV_IGNORE_CERT") == "1":
            args.insert(1, "--ignore-certificate-errors")
        if extra_args:
            args.extend(extra_args)
        args.append("about:blank")
        try:
            self.proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                env=_browser_env(),
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception as e:
            raise RuntimeError(f"브라우저를 실행하지 못했습니다: {e}")
        _track_child(self.proc)
        target = None
        for _ in range(60):
            if SHUTDOWN_EVENT.is_set():
                break
            time.sleep(0.5)
            if self.proc.poll() is not None:
                break
            v = _json_api(self.port, "/json/version")
            if not v:
                continue
            tabs = _json_api(self.port, "/json/list") or []
            pages = [t for t in tabs if t.get("type") == "page"]
            if pages:
                target = pages[0]
                break
        if not target:
            self.close()
            raise RuntimeError(
                "브라우저 창을 열지 못했습니다. (이전에 켜 둔 검색용 브라우저 창이 남아 있으면 닫아 주세요)"
            )
        try:
            self.cdp = CDP(target["webSocketDebuggerUrl"])
            self.cdp.send("Page.enable")
            self.cdp.send("Runtime.enable")
        except Exception as e:
            self.close()
            raise RuntimeError(f"브라우저 연결에 실패했습니다: {e}")

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self):
        try:
            if self.cdp:
                self.cdp.send("Browser.close", timeout=5)
        except Exception:
            pass
        try:
            if self.proc:
                self.proc.wait(timeout=4)
        except Exception:
            try:
                if self.proc:
                    self.proc.kill()
            except Exception:
                pass
        try:
            if self.cdp:
                self.cdp.close()
        except Exception:
            pass
        if self.proc is not None:
            _untrack_child(self.proc)
        self.cdp = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


def _logged_in(cdp: CDP) -> bool:
    try:
        for c in cdp.cookies():
            if c.get("name") == "auth_token" and c.get("value"):
                return True
    except Exception:
        pass
    return False


def _write_cookies_file(cookies) -> None:
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        dom = c.get("domain", "")
        if "x.com" not in dom and "twitter.com" not in dom:
            continue
        flag = "TRUE" if dom.startswith(".") else "FALSE"
        sec = "TRUE" if c.get("secure") else "FALSE"
        exp = int(c.get("expires") or 0)
        if exp < 0:
            exp = 0
        lines.append(
            "\t".join([dom, flag, c.get("path", "/"), sec, str(exp), c["name"], c["value"]])
        )
    COOKIE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _cookie_file_has_auth() -> bool:
    try:
        if not COOKIE_FILE.exists():
            return False
        for ln in COOKIE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.startswith("#") or not ln.strip():
                continue
            parts = ln.split("\t")
            if len(parts) >= 7 and parts[5] == "auth_token" and parts[6]:
                try:
                    exp = int(parts[4] or 0)
                except Exception:
                    exp = 0
                if exp == 0 or exp > time.time():
                    return True
    except Exception:
        pass
    return False


class LoginRequiredError(Exception):
    pass


def verify_login_headless() -> bool:
    """headless 브라우저로 X 로그인 상태를 확인한다. (호출자가 BROWSER_LOCK 을 잡고 있어야 함)"""
    with BrowserSession(headless=True) as br:
        cdp = br.cdp
        cdp.goto("https://x.com/home", wait=3.5)
        ok = _logged_in(cdp)
        try:
            cookies = cdp.cookies()
            if cookies:
                _write_cookies_file(cookies)
        except Exception:
            pass
        return ok


def initial_login_check() -> None:
    has_cookie = _cookie_file_has_auth()
    if not (PROFILE_DIR.exists() or has_cookie):
        set_login("logged_out", "X 로그인 후 검색할 수 있습니다.")
        return
    acquired = False
    try:
        acquired = BROWSER_LOCK.acquire(timeout=12)
        if not acquired:
            return
        ok = verify_login_headless()
        if ok:
            set_login("logged_in", "X 로그인됨")
        else:
            set_login("logged_out", "X 로그인 후 검색할 수 있습니다.")
    except Exception:
        log("초기 로그인 확인 실패: " + traceback.format_exc().replace("\n", " | "))
        if has_cookie:
            set_login("unknown", "로그인 상태를 확인하지 못했습니다. 검색으로 다시 확인합니다.")
        else:
            set_login("logged_out", "X 로그인 후 검색할 수 있습니다.")
    finally:
        if acquired:
            BROWSER_LOCK.release()


def _recheck_login_thread() -> None:
    acquired = False
    try:
        acquired = BROWSER_LOCK.acquire(timeout=5)
        if not acquired:
            add_event("다른 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요.", "info")
            return
        ok = verify_login_headless()
        if ok:
            set_login("logged_in", "X 로그인됨")
            add_event("X 로그인 상태: 로그인됨 ✓", "ok")
        else:
            set_login("logged_out", "X 로그인 후 검색할 수 있습니다.")
            add_event("X 로그인이 풀려 있습니다. [X 로그인 창 열기]를 눌러 주세요.", "err")
    except Exception as e:
        log("로그인 재확인 실패: " + traceback.format_exc().replace("\n", " | "))
        add_event("로그인 상태를 확인하지 못했습니다: " + str(e)[:120], "err")
    finally:
        if acquired:
            BROWSER_LOCK.release()


def _login_window_thread() -> None:
    acquired = BROWSER_LOCK.acquire(blocking=False)
    if not acquired:
        set_login("unknown", "다른 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요.")
        return
    br = None
    try:
        try:
            br = BrowserSession(headless=False, window_size="620,860")
            cdp = br.cdp
            cdp.goto("https://x.com/i/flow/login", wait=3.0)
        except Exception as e:
            log("로그인 창 열기 실패: " + traceback.format_exc().replace("\n", " | "))
            set_login("logged_out", f"로그인 창을 열지 못했습니다: {str(e)[:120]}")
            return
        deadline = time.time() + 600
        ok = False
        while time.time() < deadline and not SHUTDOWN_EVENT.is_set():
            time.sleep(1.5)
            try:
                cookies = cdp.cookies()
            except Exception:
                break  # 창이 닫혔거나 연결이 끊김
            if any(c.get("name") == "auth_token" and c.get("value") for c in cookies):
                try:
                    _write_cookies_file(cookies)
                except Exception:
                    pass
                ok = True
                break
        if ok:
            set_login("logged_in", "X 로그인됨")
            add_event("X 로그인을 확인했습니다. 이제 영상을 검색할 수 있습니다.", "ok")
            time.sleep(1.2)
            try:
                cdp.send("Browser.close", timeout=5)
            except Exception:
                pass
        else:
            try:
                br.close()
            except Exception:
                pass
            br = None
            verified = False
            try:
                verified = verify_login_headless()
            except Exception:
                pass
            if verified:
                set_login("logged_in", "X 로그인됨")
                add_event("X 로그인을 확인했습니다.", "ok")
            else:
                set_login("logged_out", "로그인이 확인되지 않았습니다. 다시 시도해 주세요.")
    finally:
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        BROWSER_LOCK.release()


def start_login_flow() -> tuple:
    """로그인 아님 → 로그인 창을 띄운다. 이미 로그인됨 → 상태 재확인."""
    with STATE_LOCK:
        cur = STATE["login"]["state"]
    if cur == "logging_in":
        return False, "이미 로그인 창을 열고 있습니다."
    if cur == "logged_in":
        threading.Thread(target=_recheck_login_thread, daemon=True).start()
        return True, "이미 로그인되어 있습니다. 상태를 다시 확인합니다."
    set_login("logging_in", "로그인 창에서 X에 로그인해 주세요. 로그인되면 자동으로 감지합니다.")
    t = threading.Thread(target=_login_window_thread, daemon=True)
    LOGIN_THREAD["thread"] = t
    t.start()
    return True, "로그인 창을 열었습니다. 열린 창에서 X에 로그인해 주세요."


# --------------------------------------------------------------------------
# 검색
# --------------------------------------------------------------------------
_COLLECT_ARTICLES_JS = (
    "(() => { const out = [];"
    " document.querySelectorAll('article').forEach(a => out.push(a.outerHTML));"
    " return out; })()"
)
_COUNT_ARTICLES_JS = "document.querySelectorAll('article').length"


def search_urls(keyword: str, mode: str = "combo") -> list:
    """검색 모드별로 열어야 하는 (이름, 주소) 목록을 돌려준다."""
    kw = (keyword or "").strip()
    q = urllib.parse.quote(kw)
    q_live = urllib.parse.quote((kw + " filter:native_video").strip())
    mode = (mode or "combo").strip().lower()
    if mode not in SEARCH_MODES:
        mode = "combo"
    if mode == "foryou":
        return [("추천 피드", "https://x.com/home")]
    if mode == "live":
        return [("최신순 네이티브 동영상", f"https://x.com/search?q={q_live}&f=live")]
    if mode == "video":
        return [("인기 동영상", f"https://x.com/search?q={q}&f=video")]
    return [
        ("동영상 탭", f"https://x.com/search?q={q}&f=video"),
        ("최신순 네이티브 동영상", f"https://x.com/search?q={q_live}&f=live"),
    ]


def search_folder_name(keyword: str, mode: str = "combo") -> str:
    """저장 폴더 이름. 추천 피드는 검색어가 없을 수 있으므로 '추천피드' 로 둔다."""
    kw = (keyword or "").strip()
    if kw:
        return kw
    return FOR_YOU_FOLDER if (mode or "").lower() == "foryou" else MANUAL_FOLDER


def _search_in_browser(keyword: str, scrolls: int, headless: bool, progress_cb=None,
                       mode: str = "combo") -> list:
    def prog(msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    mode = (mode or "combo").lower()
    if mode not in SEARCH_MODES:
        mode = "combo"
    with BrowserSession(headless=headless) as br:
        cdp = br.cdp
        prog("X 로그인 확인 중...")
        cdp.goto("https://x.com/home", wait=3.5)
        if not _logged_in(cdp):
            raise LoginRequiredError("X 로그인이 필요합니다.")

        collector = ResultCollector()
        urls = search_urls(keyword, mode)
        for idx, (label, url) in enumerate(urls, 1):
            if SHUTDOWN_EVENT.is_set():
                break
            if mode == "foryou":
                prog("추천 피드에서 영상을 모으는 중...")
            else:
                prog(f"'{keyword}' {label}에서 영상을 찾는 중... ({idx}/{len(urls)})")
            cdp.goto(url, wait=5.0)

            # 첫 로드 대기 — 글이 하나라도 붙으면 바로 첫 수집
            for _ in range(18):
                if SHUTDOWN_EVENT.is_set():
                    break
                try:
                    n = cdp.eval(_COUNT_ARTICLES_JS) or 0
                except Exception:
                    n = 0
                if n:
                    break
                time.sleep(1.0)

            # (1) 초기 로드 직후 + (2) 각 스크롤 후 — 매 단계 즉시 모아 둔다
            collector.add_fragments(cdp.eval(_COLLECT_ARTICLES_JS) or [])
            prog(f"현재까지 {len(collector)}개 영상 발견 (스크롤 0/{scrolls})")
            for i in range(scrolls):
                if SHUTDOWN_EVENT.is_set():
                    break
                try:
                    cdp.eval("window.scrollBy(0, Math.max(900, document.body.scrollHeight * 0.8))")
                except Exception:
                    pass
                time.sleep(SCROLL_WAIT)
                try:
                    frags = cdp.eval(_COLLECT_ARTICLES_JS) or []
                except Exception:
                    frags = []
                fresh = collector.add_fragments(frags)
                msg = f"현재까지 {len(collector)}개 영상 발견 (스크롤 {i + 1}/{scrolls})"
                if fresh:
                    msg += f" · 새로 +{fresh}개"
                prog(msg)

        prog("결과를 정리하는 중...")
        try:
            cookies = cdp.cookies()
            if cookies:
                _write_cookies_file(cookies)
        except Exception:
            pass
    return collector.snapshot()


def search_videos(keyword: str, scrolls: int = 10, progress_cb=None, mode: str = "combo") -> list:
    """x.com 검색 결과를 읽어 목록을 돌려준다.
    평소엔 headless 로 조용히 검색하고, 결과가 없거나 실패하면 일반 창으로 한 번 더 시도한다.
    """
    try:
        items = _search_in_browser(keyword, scrolls, headless=True, progress_cb=progress_cb, mode=mode)
        if items:
            return items
    except LoginRequiredError:
        raise
    except Exception:
        log("headless 검색 실패 → 일반 창으로 재시도: " + traceback.format_exc().replace("\n", " | "))
    return _search_in_browser(keyword, scrolls, headless=False, progress_cb=progress_cb, mode=mode)


def run_search(keyword: str, scrolls: int, mode: str = "combo") -> None:
    if not BROWSER_LOCK.acquire(blocking=False):
        msg = "로그인 창이 열려 있거나 다른 검색이 진행 중입니다. 잠시 후 다시 시도해 주세요."
        with STATE_LOCK:
            STATE["search"].update(running=False, error=msg, progress="")
        return
    try:
        def prog(m: str) -> None:
            with STATE_LOCK:
                STATE["search"]["progress"] = m

        items = search_videos(keyword, scrolls, progress_cb=prog, mode=mode)
        with STATE_LOCK:
            STATE["items"] = items
            STATE["keyword"] = search_folder_name(keyword, mode)
            STATE["search"].update(
                running=False, done=True, count=len(items), progress="", error="",
                finished_at=time.time(), mode=mode, found=len(items),
            )
            STATE["login"] = {"state": "logged_in", "message": "X 로그인됨"}
        if not items:
            add_event("검색 결과가 없습니다. 검색 모드를 바꾸거나 다른 검색어로 해 보세요.", "info")
        else:
            add_event(f"'{STATE['keyword']}' 영상 {len(items)}개를 찾았습니다.", "ok")
    except LoginRequiredError:
        set_login("logged_out", "X 로그인 후 검색할 수 있습니다.")
        with STATE_LOCK:
            STATE["search"].update(
                running=False, progress="",
                error="X 로그인이 필요합니다. [X 로그인 창 열기]를 눌러 로그인한 뒤 다시 검색해 주세요.",
            )
    except Exception as e:
        log("검색 오류: " + traceback.format_exc().replace("\n", " | "))
        with STATE_LOCK:
            STATE["search"].update(
                running=False, progress="", error="검색 중 문제가 생겼습니다: " + str(e)[:200]
            )
    finally:
        BROWSER_LOCK.release()


# --------------------------------------------------------------------------
# X 글 주소 직접 추가
# --------------------------------------------------------------------------
_LINK_SPLIT_RE = re.compile(r"[\s,;]+|(?=https?://)")


def parse_tweet_links(text: str) -> list:
    """붙여넣은 글에서 X 글 주소만 골라 정규화·중복제거해 돌려준다."""
    out, seen = [], set()
    for raw in _LINK_SPLIT_RE.split(str(text or "")):
        cand = (raw or "").strip().strip("<>()[]{}'\".,;")
        if not cand:
            continue
        norm = normalize_tweet_url(cand)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
    return out


def item_from_tweet_url(url: str) -> dict | None:
    norm = normalize_tweet_url(url)
    if not norm:
        return None
    m = re.search(r"/([A-Za-z0-9_]{1,30})/status/(\d+)", norm)
    if not m:
        return None
    user, tid = m.group(1), m.group(2)
    return {
        "id": tid,
        "user": user,
        "name": user,
        "when": "",
        "text": MANUAL_TEXT,
        "url": norm,
        "poster": "",
        "avatar": "",
        "manual": True,
    }


def add_items_to_results(links, keyword: str = "") -> dict:
    """목록(STATE['items'])에 직접 추가한 링크를 넣는다. 이미 있는 글은 건너뛴다."""
    urls = links if isinstance(links, list) else parse_tweet_links(links)
    new_items, skipped = [], 0
    with STATE_LOCK:
        have = {it.get("id"): it for it in STATE["items"]}
        for u in urls:
            it = item_from_tweet_url(u)
            if not it:
                continue
            if it["id"] in have:
                skipped += 1
                continue
            STATE["items"].append(it)
            have[it["id"]] = it
            new_items.append(it)
        kw = (keyword or "").strip()
        if kw:
            STATE["keyword"] = kw
        elif not STATE.get("keyword"):
            STATE["keyword"] = MANUAL_FOLDER
        if not STATE["search"].get("keyword"):
            STATE["search"]["keyword"] = STATE["keyword"]
        STATE["search"]["count"] = len(STATE["items"])
        if new_items and not STATE["search"].get("done"):
            STATE["search"]["done"] = True
        total = len(STATE["items"])
    return {
        "added": len(new_items),
        "skipped": skipped,
        "total": total,
        "ids": [it["id"] for it in new_items],
        "keyword": STATE.get("keyword") or "",
    }


def _run_ytdlp_json(url: str, timeout: int = 45):
    """yt-dlp 로 글 정보(작성자·본문·엄네일)만 가져온다. (내려받지 않는다)"""
    _ensure_cookie_file()
    base = [
        sys.executable, "-m", "yt_dlp",
        "--cookies", str(COOKIE_FILE),
        "--no-warnings", "--no-playlist", "--skip-download", "--dump-single-json",
        url,
    ]
    for extra in ([], ["--no-check-certificate"]):
        cmd = base[:3] + extra + base[3:]
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                env=_utf8_env(),
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            continue
        if r.returncode != 0:
            continue
        try:
            j = json.loads((r.stdout or "").strip() or "{}")
        except Exception:
            continue
        if not isinstance(j, dict):
            continue
        if isinstance(j.get("entries"), list) and j["entries"]:
            first = j["entries"][0]
            if isinstance(first, dict):
                j = first
        return j
    return None


def enrich_item_from_meta(item: dict, meta: dict) -> dict:
    """yt-dlp 메타데이터로 카드의 빈 정보를 메운다. (원본 딕셔너리를 고쓰지 않는다)"""
    if not isinstance(item, dict) or not isinstance(meta, dict):
        return item
    orig_user = str(item.get("user") or "")
    user = str(meta.get("uploader_id") or meta.get("uploader") or "").strip().lstrip("@")
    if user and re.fullmatch(r"[A-Za-z0-9_]{1,30}", user):
        item["user"] = user
        item["url"] = f"https://x.com/{user}/status/{item['id']}"
    title = str(meta.get("title") or "").strip()
    desc = str(meta.get("description") or "").strip()
    body = title or desc
    if body and (item.get("text") in ("", None, MANUAL_TEXT)):
        item["text"] = body[:400]
    up = str(meta.get("uploader") or "").strip()
    up = re.sub(r"\s*\(@[A-Za-z0-9_]{1,30}\)\s*$", "", up).lstrip("@").strip()
    if up and (not item.get("name") or item.get("name") in (orig_user, item.get("user"))):
        item["name"] = up[:60]
    thumb = _normalize_poster(str(meta.get("thumbnail") or ""))
    if thumb and not item.get("poster"):
        item["poster"] = thumb
    ts = meta.get("timestamp") or meta.get("release_timestamp")
    if ts and not item.get("when"):
        try:
            item["when"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(float(ts)))
        except Exception:
            pass
    return item


def _enrich_items_thread(ids: list) -> None:
    """직접 추가한 링크들의 카드 정보를 뒤에서 조용히 채운다. (실패해도 그냥 넘어간다)"""
    with ENRICH_LOCK:
        for tid in ids or []:
            if SHUTDOWN_EVENT.is_set():
                break
            with STATE_LOCK:
                it = next((x for x in STATE["items"] if x.get("id") == tid), None)
                url = (it or {}).get("url") or f"https://x.com/i/status/{tid}"
            if it is None:
                continue
            try:
                meta = _run_ytdlp_json(url)
            except Exception:
                meta = None
            if not meta:
                continue
            with STATE_LOCK:
                cur = next((x for x in STATE["items"] if x.get("id") == tid), None)
                if cur is not None:
                    enrich_item_from_meta(cur, meta)


def start_enrichment(ids: list) -> None:
    if not ids:
        return
    threading.Thread(target=_enrich_items_thread, args=(list(ids)[:30],), daemon=True).start()


# --------------------------------------------------------------------------
# 다운로드 (yt-dlp)
# --------------------------------------------------------------------------
def _safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|]', "_", str(s or "")).strip()
    s = s.strip(". ")
    return (s or "검색")[:40]


def _keyword_dir(keyword: str) -> Path:
    return DOWNLOAD_DIR / _safe_name(keyword)


def _read_archive_ids() -> set:
    ids = set()
    try:
        if ARCHIVE_FILE.exists():
            for ln in ARCHIVE_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                parts = ln.split()
                if parts:
                    ids.add(parts[-1])
    except Exception:
        pass
    return ids


def is_saved(keyword: str, tweet_id: str, archive_ids: set | None = None) -> bool:
    if not tweet_id:
        return False
    try:
        d = _keyword_dir(keyword)
        if d.exists():
            for ext in (".mp4", ".webm", ".mkv", ".mov"):
                if (d / f"{tweet_id}{ext}").exists():
                    return True
        if archive_ids is None:
            archive_ids = _read_archive_ids()
        return tweet_id in archive_ids
    except Exception:
        return False


_UTF8_ENV = None


def _utf8_env() -> dict:
    global _UTF8_ENV
    if _UTF8_ENV is None:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        _UTF8_ENV = env
    return _UTF8_ENV


def _ensure_cookie_file() -> None:
    if not COOKIE_FILE.exists():
        try:
            COOKIE_FILE.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        except Exception:
            pass


def download_one(url: str, keyword: str, progress_cb=None) -> tuple:
    """yt-dlp 로 영상 하나를 내려받는다. → (성공?, 메시지)"""
    _ensure_cookie_file()
    outdir = _keyword_dir(keyword)
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return False, f"저장 폴더를 만들지 못했습니다: {e}"
    m = re.search(r"status/(\d+)", url or "")
    tweet_id = m.group(1) if m else None
    out_tpl = str(outdir / (f"{tweet_id}.%(ext)s" if tweet_id else "%(id)s.%(ext)s"))
    base = [
        sys.executable, "-m", "yt_dlp",
        "--cookies", str(COOKIE_FILE),
        "--newline", "--no-warnings", "--no-playlist", "--progress",
        "--download-archive", str(ARCHIVE_FILE),
        "-o", out_tpl,
        "-f", "best[ext=mp4]/best",
        url,
    ]

    def _run(cmd):
        tail = ""
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_utf8_env(),
                creationflags=_CREATE_NO_WINDOW,
            )
            _track_child(proc)
        except Exception as e:
            return 1, f"yt-dlp 실행 실패: {e}"
        try:
            for line in proc.stdout:
                mm = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
                if mm and progress_cb:
                    try:
                        progress_cb(min(99.0, float(mm.group(1))))
                    except Exception:
                        pass
                tail = (tail + line)[-900:]
            rc = proc.wait()
            _untrack_child(proc)
        except Exception as e:
            try:
                proc.kill()
            except Exception:
                pass
            _untrack_child(proc)
            return 1, f"다운로드 중 오류: {e}"
        return rc, tail

    rc, tail = _run(base)
    if rc != 0:
        # 백신·프록시 인증서 문제 대비 한 번 더
        rc2, tail2 = _run(base[:3] + ["--no-check-certificate"] + base[3:])
        if rc2 == 0:
            rc, tail = rc2, tail2
        else:
            tail = tail2 or tail
    if rc == 0:
        if progress_cb:
            try:
                progress_cb(100.0)
            except Exception:
                pass
        return True, "저장 완료"
    return False, (tail or "yt-dlp 오류").strip()[-300:]


def _set_dl_state(tweet_id: str, state: str, pct: float = 0, msg: str = "") -> None:
    with STATE_LOCK:
        DL_STATES[tweet_id] = {"state": state, "pct": round(float(pct), 1), "msg": msg}


def _download_batch(keyword: str, items: list, source: str = "manual") -> dict:
    """items 를 순서대로 다운로드한다. (DL_LOCK 으로 한 번에 하나씩)"""
    done = failed = 0
    results = {}
    with DL_LOCK:
        for it in items:
            if SHUTDOWN_EVENT.is_set():
                break
            tid = it["id"]
            url = it.get("url") or f"https://x.com/i/status/{tid}"
            if is_saved(keyword, tid):
                _set_dl_state(tid, "exists", 100, "이미 저장됨")
                results[tid] = "exists"
                done += 1
                continue
            _set_dl_state(tid, "running", 0, "다운로드 준비 중")

            def cb(p: float, _tid=tid) -> None:
                _set_dl_state(_tid, "running", p, "다운로드 중")

            ok, msg = download_one(url, keyword, cb)
            if ok:
                _set_dl_state(tid, "done", 100, "저장 완료")
                results[tid] = "done"
                done += 1
            else:
                _set_dl_state(tid, "failed", 0, msg[:200])
                results[tid] = "failed"
                failed += 1
                log(f"다운로드 실패 {tid}: {msg[:300]}")
    if source == "manual" and items:
        if failed == 0:
            add_event(f"'{keyword}' 영상 {done}개 다운로드 완료 · 저장 위치: downloads\\{_safe_name(keyword)}", "ok")
        elif done > 0:
            add_event(f"'{keyword}' 영상 {done}개 완료, {failed}개 실패", "info")
        else:
            add_event(f"'{keyword}' 영상 다운로드에 실패했습니다. (실행로그.txt 확인)", "err")
    return {"done": done, "failed": failed, "results": results}


def _manual_download_thread(keyword: str, items: list) -> None:
    for it in items:
        with STATE_LOCK:
            cur = DL_STATES.get(it["id"])
            if not (cur and cur.get("state") in ("running",)):
                DL_STATES[it["id"]] = {"state": "queued", "pct": 0, "msg": "다운로드 대기 중"}
    _download_batch(keyword, items, source="manual")


# --------------------------------------------------------------------------
# 미리보기 (yt-dlp -g → 실제 영상 URL)  + 스트림 프록시
# --------------------------------------------------------------------------
_TWEET_URL_RE = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,30})/status/(\d+)(?:[/?#].*)?$"
)
PREVIEW_FORMATS = [
    "best[ext=mp4][protocol^=http]/best[protocol^=http][ext=mp4]/best",
    "best[ext=mp4]/best",
]


def normalize_tweet_url(url: str) -> str | None:
    m = _TWEET_URL_RE.match((url or "").strip())
    if not m:
        return None
    return f"https://x.com/{m.group(1)}/status/{m.group(2)}"


def _run_ytdlp_get_url(url: str, fmt: str, timeout: int = 75) -> tuple:
    _ensure_cookie_file()
    base = [
        sys.executable, "-m", "yt_dlp",
        "--cookies", str(COOKIE_FILE),
        "--no-warnings", "--no-playlist",
        "-g", "-f", fmt, url,
    ]
    last_err = ""
    for extra in ([], ["--no-check-certificate"]):
        cmd = base[:3] + extra + base[3:]
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                env=_utf8_env(),
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            last_err = "영상 주소를 가져오는 시간이 오래 걸립니다."
            continue
        except Exception as e:
            last_err = f"yt-dlp 실행 실패: {e}"
            continue
        if r.returncode == 0:
            urls = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip().startswith("http")]
            if urls:
                return True, urls, ""
            last_err = "영상 주소가 비어 있습니다."
        else:
            last_err = ((r.stderr or r.stdout or "").strip() or "yt-dlp 오류")[-300:]
    return False, [], last_err


def get_preview_url(tweet_url: str) -> tuple:
    """→ (성공?, 영상 URL, 오류 메시지). 결과는 5분간 기억한다."""
    for fmt in PREVIEW_FORMATS:
        ok, urls, err = _run_ytdlp_get_url(tweet_url, fmt)
        if not ok:
            return False, "", err
        # mp4(progressive) 우선. m3u8 뿐이면 다음 형식으로 한 번 더
        direct = [u for u in urls if ".m3u8" not in u.lower()]
        if direct:
            return True, direct[0], ""
    return False, "", "이 영상은 미리보기를 지원하지 않는 형식입니다. 바로 다운로드해 주세요."


def preview_lookup(url: str) -> tuple:
    norm = normalize_tweet_url(url)
    if not norm:
        return False, "", "올바른 X(트위터) 글 주소가 아닙니다."
    now = time.time()
    with PREVIEW_LOCK:
        hit = PREVIEW_CACHE.get(norm)
        if hit and now - hit[0] < PREVIEW_TTL:
            return True, hit[1], ""
    ok, vurl, err = get_preview_url(norm)
    if ok:
        with PREVIEW_LOCK:
            PREVIEW_CACHE[norm] = (now, vurl)
    return ok, vurl, err


_TWIMG_RE = re.compile(r"^https://[A-Za-z0-9.-]+\.twimg\.com/[^\s\"'<>]+$")


# --------------------------------------------------------------------------
# 예약 대기열 (schedules.json)
# --------------------------------------------------------------------------
def save_schedules() -> None:
    with SCHED_LOCK:
        data = {"version": 1, "schedules": SCHEDULES}
        tmp = SCHEDULE_FILE.with_name(SCHEDULE_FILE.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, SCHEDULE_FILE)
        except Exception:
            log("schedules.json 저장 실패: " + traceback.format_exc().replace("\n", " | "))


def load_schedules() -> None:
    loaded = []
    try:
        if SCHEDULE_FILE.exists():
            raw = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
            arr = raw.get("schedules", []) if isinstance(raw, dict) else raw
            for s in arr if isinstance(arr, list) else []:
                if not isinstance(s, dict) or not s.get("id") or not isinstance(s.get("items"), list) or not s["items"]:
                    continue
                s.setdefault("keyword", "")
                s.setdefault("status", "pending")
                s.setdefault("run_at", 0)
                s.setdefault("created_at", 0)
                s.setdefault("done", 0)
                s.setdefault("failed", 0)
                s.setdefault("results", {})
                s.setdefault("started_at", None)
                s.setdefault("finished_at", None)
                if s["status"] == "running":
                    # 지난 실행이 중간에 꺼졌다 → 다시 대기로 되돌려 이어서 받는다
                    s["status"] = "pending"
                    s["started_at"] = None
                if s["status"] == "pending" or (s.get("finished_at") or 0) > time.time() - 86400:
                    loaded.append(s)
    except Exception:
        log("schedules.json 읽기 실패: " + traceback.format_exc().replace("\n", " | "))
        loaded = []
    with SCHED_LOCK:
        SCHEDULES[:] = loaded
        # 이미 지난 예약이 있으면 안내
    for s in loaded:
        if s.get("status") == "pending" and float(s.get("run_at") or 0) <= time.time():
            add_event(f"지난 예약 '{s.get('keyword', '')}' 영상 {len(s.get('items', []))}개를 이어서 시작합니다.", "info")


def schedule_public(s: dict) -> dict:
    return {
        "id": s.get("id"),
        "keyword": s.get("keyword", ""),
        "run_at": s.get("run_at", 0),
        "status": s.get("status", "pending"),
        "total": len(s.get("items", [])),
        "done": s.get("done", 0),
        "failed": s.get("failed", 0),
        "created_at": s.get("created_at", 0),
        "started_at": s.get("started_at"),
        "finished_at": s.get("finished_at"),
        "items": [
            {"id": it.get("id"), "name": it.get("name", ""), "user": it.get("user", "")}
            for it in s.get("items", [])
            if isinstance(it, dict)
        ],
    }


def get_schedules_public() -> list:
    with SCHED_LOCK:
        return [schedule_public(s) for s in SCHEDULES]


def add_schedule(ids: list, run_at_epoch: float) -> tuple:
    """현재 검색 결과 중 ids 를 예약 대기열에 넣는다. → (성공?, 스케줄|오류메시지)"""
    with STATE_LOCK:
        keyword = STATE["search"].get("keyword") or STATE.get("keyword") or ""
        items_by_id = {it["id"]: it for it in STATE["items"]}
    picked, seen = [], set()
    for i in ids or []:
        i = str(i)
        if i in items_by_id and i not in seen:
            seen.add(i)
            it = items_by_id[i]
            picked.append(
                {
                    "id": it["id"],
                    "url": it.get("url", f"https://x.com/i/status/{it['id']}"),
                    "name": it.get("name", ""),
                    "user": it.get("user", ""),
                }
            )
    if not keyword:
        return False, "먼저 영상을 검색해 주세요."
    if not picked:
        return False, "예약할 영상을 선택해 주세요."
    try:
        run_at = float(run_at_epoch)
    except Exception:
        return False, "예약 시각이 올바르지 않습니다."
    if run_at <= 0:
        return False, "예약 시각이 올바르지 않습니다."
    now = time.time()
    if run_at < now:
        run_at = now  # 이미 지난 시각이면 바로 시작
    sched = {
        "id": "sch_" + time.strftime("%Y%m%d%H%M%S") + "_" + os.urandom(3).hex(),
        "keyword": keyword,
        "items": picked,
        "run_at": run_at,
        "created_at": now,
        "status": "pending",
        "done": 0,
        "failed": 0,
        "results": {},
        "started_at": None,
        "finished_at": None,
    }
    with SCHED_LOCK:
        SCHEDULES.append(sched)
        save_schedules()
    log(f"예약 등록 {sched['id']} run_at={run_at:.0f} items={len(picked)} kw={keyword}")
    return True, schedule_public(sched)


def cancel_schedule(sid: str) -> tuple:
    with SCHED_LOCK:
        for idx, s in enumerate(SCHEDULES):
            if s.get("id") == sid:
                if s.get("status") == "pending":
                    SCHEDULES.pop(idx)
                    save_schedules()
                    return True, "예약을 취소했습니다."
                if s.get("status") == "running":
                    return False, "이미 실행 중인 예약은 취소할 수 없습니다."
                return False, "이미 끝난 예약입니다."
    return False, "예약을 찾을 수 없습니다."


def run_schedule_now(sid: str) -> tuple:
    with SCHED_LOCK:
        for s in SCHEDULES:
            if s.get("id") == sid:
                if s.get("status") == "pending":
                    s["run_at"] = time.time()
                    save_schedules()
                    return True, "곧 바로 다운로드를 시작합니다."
                if s.get("status") == "running":
                    return True, "이미 실행 중입니다."
                return False, "이미 끝난 예약입니다."
    return False, "예약을 찾을 수 없습니다."


def _execute_schedule(sched: dict) -> None:
    keyword = sched.get("keyword", "")
    items = sched.get("items", [])
    total = len(items)
    with DL_LOCK:
        for it in items:
            tid = it.get("id", "")
            if not tid:
                continue
            if SHUTDOWN_EVENT.is_set():
                with SCHED_LOCK:
                    sched["status"] = "pending"
                    sched["started_at"] = None
                    save_schedules()
                return
            if is_saved(keyword, tid):
                _set_dl_state(tid, "exists", 100, "이미 저장됨")
                with SCHED_LOCK:
                    sched["results"][tid] = "exists"
                    sched["done"] = sched.get("done", 0) + 1
                    save_schedules()
                continue
            url = it.get("url") or f"https://x.com/i/status/{tid}"
            _set_dl_state(tid, "running", 0, "다운로드 준비 중")

            def cb(p: float, _tid=tid) -> None:
                _set_dl_state(_tid, "running", p, "다운로드 중")

            ok, msg = download_one(url, keyword, cb)
            if ok:
                _set_dl_state(tid, "done", 100, "저장 완료")
                with SCHED_LOCK:
                    sched["results"][tid] = "done"
                    sched["done"] = sched.get("done", 0) + 1
                    save_schedules()
            else:
                _set_dl_state(tid, "failed", 0, msg[:200])
                with SCHED_LOCK:
                    sched["results"][tid] = "failed"
                    sched["failed"] = sched.get("failed", 0) + 1
                    save_schedules()
                log(f"예약 다운로드 실패 {tid}: {msg[:300]}")
    with SCHED_LOCK:
        sched["finished_at"] = time.time()
        sched["status"] = "done" if sched.get("failed", 0) < total else "failed"
        save_schedules()
        txt = (
            f"예약한 '{keyword}' 영상 {sched.get('done', 0)}/{total}개 다운로드를 마쳤습니다."
            if sched["status"] == "done"
            else f"예약한 '{keyword}' 영상 다운로드가 모두 실패했습니다. (실행로그.txt 확인)"
        )
    add_event(txt, "ok" if sched["status"] == "done" else "err")
    log(f"예약 완료 {sched['id']} status={sched['status']} done={sched.get('done')} failed={sched.get('failed')}")
    # 예약이 끝나면 완료된 카드 상태를 '저장 완료' 로 맞춘다 (이미 저장됨 → 그대로)
    with STATE_LOCK:
        for it in items:
            tid = it.get("id", "")
            res = sched.get("results", {}).get(tid)
            if res == "done":
                DL_STATES[tid] = {"state": "done", "pct": 100, "msg": "저장 완료"}
            elif res == "exists":
                DL_STATES[tid] = {"state": "exists", "pct": 100, "msg": "이미 저장됨"}


def schedule_runner_loop() -> None:
    while not SHUTDOWN_EVENT.is_set():
        due = None
        with SCHED_LOCK:
            for s in SCHEDULES:
                if s.get("status") == "pending" and float(s.get("run_at") or 0) <= time.time():
                    s["status"] = "running"
                    s["started_at"] = time.time()
                    s["done"] = 0
                    s["failed"] = 0
                    s["results"] = {}
                    save_schedules()
                    due = s
                    break
        if due is None:
            SHUTDOWN_EVENT.wait(0.35)
            continue
        try:
            _execute_schedule(due)
        except Exception:
            log("예약 실행 오류: " + traceback.format_exc().replace("\n", " | "))
            with SCHED_LOCK:
                due["status"] = "failed"
                due["finished_at"] = time.time()
                save_schedules()
            add_event("예약 다운로드 중 오류가 생겼습니다. (실행로그.txt 확인)", "err")


def ensure_schedule_runner() -> None:
    t = _SCHED_RUNNER.get("thread")
    if t is None or not t.is_alive():
        t = threading.Thread(target=schedule_runner_loop, name="schedule-runner", daemon=True)
        _SCHED_RUNNER["thread"] = t
        t.start()


# --------------------------------------------------------------------------
# 폴더 열기·앱 창
# --------------------------------------------------------------------------
def open_in_folder(path: Path) -> bool:
    """탐색기(또는 개발용 파일 관리자)로 폴더를 연다."""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    try:
        if IS_WIN:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        subprocess.Popen(
            ["xdg-open", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        return True
    except Exception:
        log("폴더 열기 실패: " + traceback.format_exc().replace("\n", " | "))
        return False


def launch_app_window(url: str) -> subprocess.Popen:
    """Edge/Chrome 앱 모드(주소창 없는 독립 창)로 화면을 띄운다."""
    browser = _find_browser()
    args = [
        browser,
        f"--app={url}",
        "--window-size=1240,860",
        f"--user-data-dir={UI_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-service-autorun",
        "--disable-sync",
        "--disable-features=Translate",
        "--autoplay-policy=no-user-gesture-required",
    ]
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env=_browser_env(),
        creationflags=_CREATE_NO_WINDOW,
    )
    _track_child(proc)
    log(f"앱 창 실행 pid={proc.pid}")
    return proc


def _watch_app_proc(proc: subprocess.Popen) -> None:
    try:
        rc = proc.wait()
    except Exception:
        rc = -1
    _untrack_child(proc)
    log(f"앱 창 프로세스 종료 (code {rc})")
    if not UI_CONNECTED.is_set():
        UI_CONNECTED.wait(4.0)
    time.sleep(0.3)
    SHUTDOWN_EVENT.set()


def write_runtime(port: int, url: str) -> None:
    try:
        RUNTIME_FILE.write_text(
            json.dumps({"pid": os.getpid(), "port": port, "url": url, "started": time.time()}),
            encoding="utf-8",
        )
    except Exception:
        pass


def remove_runtime() -> None:
    try:
        if RUNTIME_FILE.exists():
            info = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
            if int(info.get("pid", 0)) == os.getpid():
                RUNTIME_FILE.unlink()
    except Exception:
        pass


def try_focus_existing() -> bool:
    """이미 켜져 있는 프로그램이 있으면 그 화면을 다시 띄우고 True."""
    try:
        if not RUNTIME_FILE.exists():
            return False
        info = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
        port = int(info.get("port") or 0)
        if port <= 0 or int(info.get("pid") or 0) == os.getpid():
            return False
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping")
        with _NO_PROXY_OPENER.open(req, timeout=1.2) as r:
            j = json.loads(r.read().decode("utf-8"))
        if not (isinstance(j, dict) and j.get("app") == "xvideo"):
            return False
        url = info.get("url") or f"http://127.0.0.1:{port}/"
        if os.environ.get("XV_NO_GUI") != "1":
            try:
                launch_app_window(url)
            except Exception:
                webbrowser.open(url)
        log("이미 실행 중인 창을 다시 띄웠습니다.")
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# 업그레이드 (사용자 본인 GitHub Pages 의 version.json 만 본다)
# --------------------------------------------------------------------------
def _parse_version(v: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))[:4]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _is_allowed_update_url(url: str) -> bool:
    try:
        p = urllib.parse.urlsplit(str(url or ""))
    except Exception:
        return False
    if p.scheme != "https":
        return False
    host = (p.hostname or "").lower()
    if not host:
        return False
    if host in UPDATE_ALLOWED_HOSTS:
        return True
    return host.endswith(".githubusercontent.com")


def _http_get(url: str, timeout: float = 6.0, max_bytes: int = UPDATE_MAX_FILE_BYTES) -> bytes:
    """업데이트 서버에서 바이트를 받는다. (프록시 환경변수는 그대로 따름)"""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Cache-Control": "no-cache", "Accept": "*/*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("파일이 너무 큽니다")
    if not data:
        raise ValueError("빈 응답")
    return data


def fetch_update_manifest(timeout: float = 6.0) -> dict:
    """version.json 을 받는다. raw → GitHub Pages 순서로 시도한다."""
    last = ""
    for url in UPDATE_MANIFEST_URLS:
        if not _is_allowed_update_url(url):
            continue
        try:
            raw = _http_get(url, timeout=timeout, max_bytes=UPDATE_MANIFEST_BYTES)
            j = json.loads(raw.decode("utf-8"))
            if isinstance(j, dict) and str(j.get("version") or "").strip():
                return j
            last = "버전 정보가 없습니다"
        except Exception as e:
            last = str(e)[:160]
            continue
    raise RuntimeError("업데이트 정보를 받지 못했습니다" + (f": {last}" if last else ""))


def normalize_manifest(m) -> dict:
    """version.json 을 믿을 수 있는 모양으로 추려 낸다 (허용된 파일·https 호스트·sha256 64자리)."""
    if not isinstance(m, dict):
        return {"version": "", "notes": "", "files": [], "released": ""}
    files = []
    for f in m.get("files") or []:
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "").strip()
        url = str(f.get("url") or "").strip()
        sha = str(f.get("sha256") or "").strip().lower()
        if name not in UPDATE_ALLOWED_FILES:
            log(f"업데이트: 허용되지 않은 파일 이름 무시 {name!r}")
            continue
        if not _is_allowed_update_url(url):
            log(f"업데이트: 허용되지 않은 주소 무시 {url!r}")
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            log(f"업데이트: sha256 형식이 틀려 무시 {name}")
            continue
        try:
            size = int(f.get("size") or 0)
        except Exception:
            size = 0
        files.append({"name": name, "url": url, "sha256": sha, "size": size})
    return {
        "version": str(m.get("version") or "").strip().lstrip("vV"),
        "notes": str(m.get("notes") or ""),
        "released": str(m.get("released") or m.get("releasedAt") or ""),
        "files": files,
    }


def update_public() -> dict:
    with UPDATE_STATE_LOCK:
        d = dict(UPDATE_STATE)
    d["current"] = VERSION
    return d


def _set_update_state(**kw) -> None:
    with UPDATE_STATE_LOCK:
        UPDATE_STATE.update(kw)


def check_for_update(force: bool = False, timeout: float = 6.0) -> dict:
    """새 버전이 있는지 본다. 네트워크/형식 오류는 조용한 실패(state=error)로 둔다."""
    _set_update_state(state="checking", message="업데이트를 확인하는 중...")
    try:
        info = normalize_manifest(fetch_update_manifest(timeout=timeout))
    except Exception as e:
        msg = str(e)[:200]
        log("업데이트 확인 실패: " + msg)
        _set_update_state(
            state="error", latest="", notes="", has_update=False,
            message="업데이트를 확인하지 못했습니다: " + msg,
            checked_at=time.time(), progress="",
        )
        return {"ok": False, "state": "error", "message": UPDATE_STATE["message"],
                "current": VERSION, "force": force}

    cur = _parse_version(VERSION)
    latest = _parse_version(info["version"])
    has = latest > cur
    if has:
        _set_update_state(
            state="available", latest=info["version"], notes=info["notes"],
            released=info["released"], has_update=True,
            message=f"새 버전 v{info['version']}이 있습니다.",
            checked_at=time.time(), progress="",
        )
        if not force:
            add_event(f"새 버전 v{info['version']}이 있습니다. [지금 업그레이드]를 눌러 주세요.", "info")
    else:
        _set_update_state(
            state="uptodate", latest=info["version"], notes=info["notes"],
            released=info["released"], has_update=False,
            message="이미 최신 버전입니다.", checked_at=time.time(), progress="",
        )
    log(f"업데이트 확인: 현재 {VERSION} / 최신 {info['version']} / 새버전={has}")
    return {
        "ok": True, "state": UPDATE_STATE["state"], "current": VERSION,
        "latest": info["version"], "notes": info["notes"], "released": info["released"],
        "has_update": has, "files": [{"name": f["name"], "size": f["size"]} for f in info["files"]],
        "message": UPDATE_STATE["message"], "force": force,
    }


def initial_update_check(delay: float = 2.5) -> None:
    """시작할 때 뒤에서 조용히 한 번 확인한다. (오프라인·실패는 그냥 넘어간다)"""
    if os.environ.get("XV_NO_UPDATE_CHECK") == "1":
        log("업데이트 확인 건너뜀 (XV_NO_UPDATE_CHECK=1)")
        return
    if delay > 0:
        time.sleep(delay)
    try:
        check_for_update(force=False, timeout=4.0)
    except Exception:
        log("시작 업데이트 확인 오류: " + traceback.format_exc().replace("\n", " | "))


def _restart_spawn():
    """새 버전 파일로 자기 자신을 다시 실행한다. (이전 창은 종료 단계에서 정리된다)"""
    if os.environ.get("XV_NO_RESTART") == "1":
        log("재시작 생략 (XV_NO_RESTART=1)")
        return None
    try:
        cmd = [sys.executable, str(APP_DIR / "xvideo.py")]
        env = dict(os.environ)
        env.pop("XV_PORT", None)
        env["XV_RESTARTED"] = "1"
        proc = subprocess.Popen(
            cmd,
            cwd=str(APP_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=env,
            close_fds=True,
            creationflags=_CREATE_NO_WINDOW,
        )
        # 일부러 CHILD_PROCS 에 넣지 않는다 — 종료 정리 때 새 프로세스를 죽이면 안 된다
        log(f"새 버전 프로세스 시작 pid={proc.pid}")
        return proc
    except Exception:
        log("재시작 실행 실패: " + traceback.format_exc().replace("\n", " | "))
        return None


def schedule_restart(delay: float = 1.2) -> None:
    """화면에 '다시 시작합니다'가 보일 시간을 준 뒤 종료하고 새 버전을 띄운다."""
    if os.environ.get("XV_NO_RESTART") == "1":
        log("재시작 생략 (XV_NO_RESTART=1) — 종료만 합니다")
        threading.Timer(0.5, SHUTDOWN_EVENT.set).start()
        return

    def _go() -> None:
        time.sleep(delay)
        # 1) 예전 실행 기록을 먼지 지운다 (새 실행이 옛 서버를 찾지 않도록)
        try:
            remove_runtime()
        except Exception:
            pass
        # 2) 새 프로세스를 먼지 띄운다 (이 프로세스가 죽어도 살아 남는다)
        _restart_spawn()
        # 3) 그 다음에 종료 — 기존 창은 종료 단계에서 정리된다
        SHUTDOWN_EVENT.set()

    threading.Thread(target=_go, name="update-restart", daemon=True).start()


def apply_update(manifest: dict | None = None, restart: bool = True,
                 timeout: float = 15.0) -> dict:
    """새 버전 파일을 받아 SHA-256 을 검증한 뒤 안전하게 교체한다.

    - 모든 파일을 먼지 임시 폴더에 받아 검증하고, 하나도 틀리면 아무것도 바꾸지 않는다.
    - 교체 직전 기존 파일은 <이름>.bak 으로 백업한다.
    """
    if not UPDATE_LOCK.acquire(blocking=False):
        return {"ok": False, "message": "이미 업그레이드가 진행 중입니다."}
    try:
        _set_update_state(state="downloading", message="업그레이드를 준비하는 중...",
                          progress="", applied=[])
        if manifest is None:
            try:
                manifest = fetch_update_manifest(timeout=timeout)
            except Exception as e:
                msg = "업데이트 정보를 받지 못했습니다: " + str(e)[:160]
                _set_update_state(state="error", message=msg, progress="")
                return {"ok": False, "message": msg}
        info = normalize_manifest(manifest)
        if not info["files"]:
            msg = "업데이트 파일 목록이 올바르지 않습니다."
            _set_update_state(state="error", message=msg, progress="")
            return {"ok": False, "message": msg}
        if _parse_version(info["version"]) <= _parse_version(VERSION):
            msg = "이미 최신 버전입니다."
            _set_update_state(state="uptodate", message=msg, progress="", has_update=False)
            return {"ok": False, "message": msg, "current": VERSION}

        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        staged = []
        try:
            for f in info["files"]:
                _set_update_state(progress=f"{f['name']} 내려받는 중...")
                data = _http_get(f["url"], timeout=timeout, max_bytes=UPDATE_MAX_FILE_BYTES)
                got = hashlib.sha256(data).hexdigest()
                if got != f["sha256"]:
                    msg = f"{f['name']} 파일 검증에 실패했습니다 (SHA-256 불일치). 업그레이드를 중단했습니다."
                    log(f"업데이트 중단: {f['name']} sha256 {got} != {f['sha256']}")
                    _set_update_state(state="error", message=msg, progress="")
                    return {"ok": False, "message": msg}
                tmp = UPDATE_DIR / (f["name"] + ".new")
                tmp.write_bytes(data)
                staged.append((f["name"], tmp, f["sha256"]))

            applied = []
            try:
                for name, tmp, sha in staged:
                    target = APP_DIR / name
                    if target.exists():
                        try:
                            shutil.copy2(target, APP_DIR / (name + ".bak"))
                        except Exception:
                            log(f"백업 실패 {name}: " + traceback.format_exc().replace("\n", " | "))
                    os.replace(str(tmp), str(target))
                    applied.append(name)
                    log(f"업데이트 적용 {name} sha256={sha}")
            except Exception as e:
                msg = f"파일을 바꾸지 못했습니다: {str(e)[:160]}"
                log("업데이트 교체 실패: " + traceback.format_exc().replace("\n", " | "))
                _set_update_state(state="error", message=msg, progress="", applied=applied)
                return {"ok": False, "message": msg, "applied": applied}
        finally:
            try:
                for p in UPDATE_DIR.glob("*.new"):
                    p.unlink(missing_ok=True)
            except Exception:
                pass

        msg = "업그레이드 완료! 앱을 다시 시작합니다."
        _set_update_state(
            state="done", latest=info["version"], notes=info["notes"],
            has_update=False, message=msg, progress="", applied=applied,
        )
        add_event(f"v{info['version']} 로 업그레이드했습니다. 앱을 다시 시작합니다.", "ok")
        if restart:
            schedule_restart()
        return {"ok": True, "message": msg, "version": info["version"], "applied": applied,
                "restarting": bool(restart)}
    finally:
        UPDATE_LOCK.release()


# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------
def build_state_response() -> dict:
    with STATE_LOCK:
        login = dict(STATE["login"])
        search = dict(STATE["search"])
        items = [dict(it) for it in STATE["items"]]
        dl_states = {k: dict(v) for k, v in DL_STATES.items()}
    keyword = search.get("keyword") or STATE.get("keyword") or ""
    archive = _read_archive_ids()
    out_items = []
    for it in items:
        x = dict(it)
        x["saved"] = is_saved(keyword, it["id"], archive)
        x["dl"] = dl_states.get(it["id"])
        out_items.append(x)
    with EVENT_LOCK:
        events = [dict(e) for e in EVENTS[-20:]]
    return {
        "ok": True,
        "app": "xvideo",
        "version": VERSION,
        "now": time.time(),
        "login": login,
        "search": search,
        "keyword": keyword,
        "items": out_items,
        "schedules": get_schedules_public(),
        "events": events,
        "download_dir": str(DOWNLOAD_DIR),
        "app_dir": str(APP_DIR),
        "update": update_public(),
        "modes": [{"value": m, "label": MODE_LABELS[m]} for m in SEARCH_MODES],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "XVideoSearch/" + VERSION

    def log_message(self, fmt, *args):  # noqa: N802 - BaseHTTPRequestHandler 계약
        pass  # 콘솔 소음 없음 (필요한 것만 log() 로 남긴다)

    # ---- 응답 도우미 ----
    def _send_bytes(self, data: bytes, ctype: str, code: int = 200, extra: dict | None = None) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, obj: dict, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(data, "application/json; charset=utf-8", code)

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0 or n > 512 * 1024:
            return {}
        try:
            raw = self.rfile.read(n)
            j = json.loads(raw.decode("utf-8"))
            return j if isinstance(j, dict) else {}
        except Exception:
            return {}

    def _q(self, qs: dict, name: str, default: str = "") -> str:
        v = qs.get(name)
        return v[0] if v else default

    # ---- GET ----
    def do_GET(self):  # noqa: N802
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                UI_CONNECTED.set()
                try:
                    data = UI_FILE.read_bytes()
                except Exception as e:
                    self._send_json({"ok": False, "error": f"ui.html 을 읽지 못했습니다: {e}"}, 500)
                    return
                self._send_bytes(data, "text/html; charset=utf-8")
            elif path == "/api/ping":
                self._send_json({"ok": True, "app": "xvideo", "version": VERSION, "pid": os.getpid()})
            elif path in ("/api/state", "/api/status"):
                self._send_json(build_state_response())
            elif path == "/api/schedules":
                self._send_json({"ok": True, "schedules": get_schedules_public(), "now": time.time()})
            elif path == "/api/update":
                self._send_json({"ok": True, "update": update_public()})
            elif path == "/api/update/check":
                res = check_for_update(force=True)
                self._send_json({"ok": True, "update": update_public(), "result": res})
            elif path == "/api/preview":
                UI_CONNECTED.set()
                url = self._q(qs, "url")
                ok, vurl, err = preview_lookup(url)
                if ok:
                    stream = "/api/stream?u=" + urllib.parse.quote(vurl, safe="")
                    self._send_json({"ok": True, "video_url": vurl, "stream_url": stream})
                else:
                    self._send_json({"ok": False, "error": err or "미리보기를 가져오지 못했습니다."})
            elif path == "/api/stream":
                self._handle_stream(self._q(qs, "u"))
            else:
                self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception:
            log("GET 처리 오류: " + traceback.format_exc().replace("\n", " | "))
            try:
                self._send_json({"ok": False, "error": "서버 내부 오류"}, 500)
            except Exception:
                pass

    def _handle_stream(self, u: str) -> None:
        if not _TWIMG_RE.match(u or ""):
            self._send_json({"ok": False, "error": "허용되지 않은 영상 주소"}, 403)
            return
        headers = {"User-Agent": UA, "Referer": "https://x.com/", "Accept": "*/*"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            req = urllib.request.Request(u, headers=headers)
            resp = urllib.request.urlopen(req, timeout=30)
        except Exception as e:
            self._send_json({"ok": False, "error": f"영상 스트림 연결 실패: {e}"}, 502)
            return
        try:
            status = getattr(resp, "status", 200) or 200
            up_headers = resp.headers
            length = up_headers.get("Content-Length")
            ctype = up_headers.get("Content-Type") or "video/mp4"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            if length is not None:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            cr = up_headers.get("Content-Range")
            if cr:
                self.send_header("Content-Range", cr)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        except Exception:
            log("스트림 전달 오류: " + traceback.format_exc().replace("\n", " | "))
        finally:
            try:
                resp.close()
            except Exception:
                pass

    # ---- POST ----
    def do_POST(self):  # noqa: N802
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            body = self._read_json()
            if path == "/api/search":
                self._api_search(body)
            elif path == "/api/login":
                ok, msg = start_login_flow()
                with STATE_LOCK:
                    login = dict(STATE["login"])
                self._send_json({"ok": ok, "message": msg, "login": login}, 200 if ok else 409)
            elif path == "/api/download":
                self._api_download(body)
            elif path == "/api/open-folder":
                self._api_open_folder(body)
            elif path == "/api/schedules":
                self._api_add_schedule(body)
            elif path == "/api/schedules/run-now":
                ok, msg = run_schedule_now(str(body.get("id") or ""))
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
            elif path == "/api/schedules/cancel":
                ok, msg = cancel_schedule(str(body.get("id") or ""))
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
            elif path == "/api/add-links":
                self._api_add_links(body)
            elif path == "/api/update/check":
                res = check_for_update(force=True)
                self._send_json({"ok": True, "update": update_public(), "result": res})
            elif path == "/api/update/apply":
                res = apply_update(restart=True)
                self._send_json({**res, "update": update_public()}, 200 if res.get("ok") else 400)
            elif path == "/api/quit":
                self._send_json({"ok": True, "message": "종료합니다."})
                threading.Thread(target=self._delayed_shutdown, daemon=True).start()
            else:
                self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception:
            log("POST 처리 오류: " + traceback.format_exc().replace("\n", " | "))
            try:
                self._send_json({"ok": False, "error": "서버 내부 오류"}, 500)
            except Exception:
                pass

    @staticmethod
    def _delayed_shutdown() -> None:
        time.sleep(0.3)
        SHUTDOWN_EVENT.set()

    def _api_search(self, body: dict) -> None:
        keyword = str(body.get("keyword") or "").strip()
        mode = str(body.get("mode") or "combo").strip().lower()
        if mode not in SEARCH_MODES:
            mode = "combo"
        if not keyword and mode != "foryou":
            self._send_json({"ok": False, "error": "검색어를 입력해 주세요."}, 400)
            return
        if len(keyword) > 120:
            keyword = keyword[:120]
        try:
            scrolls = int(body.get("scrolls") or 10)
        except Exception:
            scrolls = 10
        scrolls = max(1, min(60, scrolls))
        with STATE_LOCK:
            if STATE["search"].get("running"):
                self._send_json({"ok": False, "error": "이미 검색 중입니다."}, 409)
                return
            if STATE["login"].get("state") == "logging_in":
                self._send_json({"ok": False, "error": "로그인 창에서 로그인을 마친 뒤 검색해 주세요."}, 409)
                return
            STATE["search"] = {
                "running": True, "keyword": keyword, "scrolls": scrolls,
                "progress": "검색을 준비하는 중...", "error": "", "done": False,
                "count": 0, "started_at": time.time(), "finished_at": 0,
                "mode": mode, "found": 0,
            }
            STATE["items"] = []
            STATE["keyword"] = search_folder_name(keyword, mode)
        t = threading.Thread(target=run_search, args=(keyword, scrolls, mode), daemon=True)
        t.start()
        label = MODE_LABELS.get(mode, "")
        self._send_json({
            "ok": True,
            "message": f"'{keyword or STATE['keyword']}' 영상을 {label} 방식으로 찾는 중...",
            "keyword": keyword, "mode": mode, "scrolls": scrolls,
        })

    def _api_add_links(self, body: dict) -> None:
        links = parse_tweet_links(str(body.get("links") or ""))
        if not links:
            self._send_json({"ok": False, "error": "X 글 주소를 하나 이상 붙여넣어 주세요."}, 400)
            return
        keyword = str(body.get("keyword") or "").strip()[:40]
        res = add_items_to_results(links, keyword)
        if res["added"]:
            start_enrichment(res["ids"])
        msg = f"영상 {res['added']}개를 목록에 추가했습니다."
        if res["skipped"]:
            msg += f" (이미 있던 {res['skipped']}개는 건네뛰었습니다)"
        if not res["added"] and not res["skipped"]:
            self._send_json({"ok": False, "error": "올바른 X 글 주소를 찾지 못했습니다."}, 400)
            return
        self._send_json({"ok": True, "message": msg, **res})

    def _api_download(self, body: dict) -> None:
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            self._send_json({"ok": False, "error": "다운로드할 영상을 선택해 주세요."}, 400)
            return
        with STATE_LOCK:
            keyword = STATE["search"].get("keyword") or STATE.get("keyword") or ""
            items_by_id = {it["id"]: it for it in STATE["items"]}
        picked, seen = [], set()
        for i in ids:
            i = str(i)
            if i in items_by_id and i not in seen:
                seen.add(i)
                picked.append(dict(items_by_id[i]))
        if not picked:
            self._send_json({"ok": False, "error": "선택한 영상을 찾을 수 없습니다. 다시 검색해 주세요."}, 400)
            return
        for it in picked:
            with STATE_LOCK:
                cur = DL_STATES.get(it["id"])
                if not (cur and cur.get("state") == "running"):
                    DL_STATES[it["id"]] = {"state": "queued", "pct": 0, "msg": "다운로드 대기 중"}
        threading.Thread(target=_manual_download_thread, args=(keyword, picked), daemon=True).start()
        self._send_json({"ok": True, "message": f"{len(picked)}개 다운로드를 시작합니다.", "count": len(picked)})

    def _api_open_folder(self, body: dict) -> None:
        sub = str(body.get("sub") or "").strip()
        root = DOWNLOAD_DIR.resolve()
        target = (root / _safe_name(sub)).resolve() if sub else root
        try:
            target.relative_to(root)
        except Exception:
            self._send_json({"ok": False, "error": "잘못된 폴더 경로"}, 400)
            return
        ok = open_in_folder(target)
        self._send_json({"ok": ok, "path": str(target), "message": "" if ok else "폴더를 열지 못했습니다."})

    def _api_add_schedule(self, body: dict) -> None:
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            self._send_json({"ok": False, "error": "예약할 영상을 선택해 주세요."}, 400)
            return
        run_at = body.get("run_at")
        if run_at is None and body.get("when"):
            # 혹시 문자열로 왔을 때를 대비 (ISO 형식)
            try:
                import datetime
                dt = datetime.datetime.fromisoformat(str(body.get("when")).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    run_at = dt.timestamp()
                else:
                    run_at = dt.timestamp()
            except Exception:
                run_at = None
        try:
            run_at = float(run_at)
        except Exception:
            self._send_json({"ok": False, "error": "예약 시각이 올바르지 않습니다."}, 400)
            return
        ok, res = add_schedule(ids, run_at)
        if ok:
            self._send_json({"ok": True, "schedule": res, "message": "다운로드 예약을 등록했습니다."})
        else:
            self._send_json({"ok": False, "error": res}, 400)


# --------------------------------------------------------------------------
# 서버 생성·종료
# --------------------------------------------------------------------------
def create_server(start_runner: bool = True) -> ThreadingHTTPServer:
    SHUTDOWN_EVENT.clear()
    load_schedules()
    try:
        port = int(os.environ.get("XV_PORT") or 0)
    except Exception:
        port = 0
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    if start_runner:
        ensure_schedule_runner()
    return httpd


def main() -> int:
    _redirect_std_streams()
    log(f"=== X 영상 검색 v{VERSION} 시작 (pid={os.getpid()}, win={IS_WIN}) ===")
    if not UI_FILE.exists():
        log(f"ui.html 이 없습니다: {UI_FILE}")
        show_error_box(f"화면 파일(ui.html)이 없습니다.\n{APP_DIR}")
        return 1

    no_gui = os.environ.get("XV_NO_GUI") == "1"
    if not no_gui and try_focus_existing():
        return 0

    try:
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    try:
        httpd = create_server()
    except Exception:
        log("서버 시작 실패: " + traceback.format_exc().replace("\n", " | "))
        show_error_box("프로그램 서버를 시작하지 못했습니다.\n\n" + traceback.format_exc()[-600:])
        return 1

    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, name="http", daemon=True)
    t.start()
    write_runtime(port, url)
    log(f"서버 시작 {url}")

    threading.Thread(target=initial_login_check, name="login-check", daemon=True).start()
    threading.Thread(target=initial_update_check, name="update-check", daemon=True).start()

    # 업그레이드 뒤 다시 뜬 경우: 예전 창이 완전히 닫힐 때까지 잠깐 기다린다
    # (Edge/Chrome 프로필(ui_profile)이 잠긴 상태로 겹치면 새 창이 안 뜨기 때문)
    if os.environ.pop("XV_RESTARTED", None) == "1":
        log("업그레이드 후 재시작 — 이전 창 정리를 잠깐 기다립니다")
        time.sleep(1.5)

    app_proc = None
    if not no_gui:
        try:
            app_proc = launch_app_window(url)
            threading.Thread(target=_watch_app_proc, args=(app_proc,), daemon=True).start()
        except Exception:
            log("앱 창 실행 실패 → 기본 브라우저로 대체: " + traceback.format_exc().replace("\n", " | "))
            app_proc = None
            opened = False
            try:
                opened = bool(webbrowser.open(url))
            except Exception:
                opened = False
            if not opened:
                show_error_box(
                    "Microsoft Edge 또는 Chrome 창을 열지 못했습니다.\n"
                    "Windows 10/11 의 Edge 가 설치되어 있는지 확인해 주세요.\n\n" + url
                )
                SHUTDOWN_EVENT.set()
    else:
        log("XV_NO_GUI=1 → 창 없이 서버만 실행")

    while not SHUTDOWN_EVENT.wait(0.5):
        pass

    log("종료합니다...")
    try:
        httpd.shutdown()
    except Exception:
        pass
    try:
        httpd.server_close()
    except Exception:
        pass
    if app_proc is not None:
        _kill_proc(app_proc)
    kill_all_children()
    remove_runtime()
    log("=== 종료 완료 ===")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        tb = traceback.format_exc()
        try:
            (APP_DIR / "실행로그.txt").open("a", encoding="utf-8").write(tb + "\n")
        except Exception:
            pass
        show_error_box("X 영상 검색을 시작하지 못했습니다.\n\n" + tb[-800:])
        try:
            input("엔터를 누르면 끝냅니다...")
        except Exception:
            pass
        sys.exit(1)
