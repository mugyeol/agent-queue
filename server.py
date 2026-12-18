"""클큐(Claude Code 세션 큐) — 답을 기다리는 Orca 의 Claude 세션을 마지막 답이 최근인 순서로 보여 주고,
답을 보내거나(터미널에 입력 + Enter) 세션을 닫는다(터미널 닫기).

실행:  python3 -I ~/git-repos/claude-queue/server.py   →  http://127.0.0.1:8766  (README.md)

Orca CLI 를 그대로 부른다.
- 목록  orca agent list --json      (state · lastAssistantMessage · updatedAt · paneKey)
- 작업중 working 세션의 마지막 답·요청은 orca agent read --id <id> 로 읽는다(working_info)
- 대상  orca terminal list --json   (paneKey = tabId:leafId → 터미널 handle)
- 답    orca terminal send --terminal <handle> --text <답> --enter --json (blocked 세션은 페이지가 막는다 — 권한 확인 창의 선택지를 누를 수 있다)
- 닫기  orca terminal close --terminal <handle> --json
- 선택  waiting(선택지 질문 창)은 orca terminal read 로 화면을 읽고, ↑/↓·Enter 키를 orca terminal send 로 보낸다(choose)
- 파일  답 속 file:// 링크는 페이지가 /api/open 으로 넘기고 macOS open 으로 연다
- 새 세션 orca agent launch --agent claude(launch) · resume 은 대화 파일 목록(resumable)에서 골라 orca terminal create 로 claude --resume(resume)
- 이미지 /api/upload 로 ~/.cache/queueing/uploads 에 저장, 보낼 때 경로만 붙여넣기 표시로 감싸 첨부(attach_images)
- 로그  logs/queueing-YYYY-MM-DD.jsonl — 서버 사건과 페이지 사건(/api/log)을 한 줄에 하나씩(log)
- 터미널 페이지 오른쪽 「터미널」 탭은 이 서버가 pty 로 띄운 셸이다. 출력은 /api/term/stream 으로 새로 생길 때마다 보내고, 키 입력·창 크기는
        /api/term/input·resize 로 받는다(Shell). 키 입력은 로그에 남기지 않는다
- 사이드챗 오른쪽 열의 Codex 챗. 서버가 codex app-server 하나를 띄워 두고 JSON-RPC 로 대화한다(CodexSide)
- 문서함 답에 file:// 로 링크한 문서 가운데 세션이 시작한 뒤 생긴 것을 대화 파일에서 모아 /api/history 에 함께 준다(session_docs)
- 요약  shortly 모드가 남긴 ~/.cache/shortly/<Claude 세션 id>.json 을 읽어 답마다 요약을 붙인다(shortly_by_head)
- 작업 현황 /taskboard 스킬이 쓰는 ~/docs/agent/taskboard/boards/<id>.json 을 읽어 /api/taskboards 로 준다(taskboards). 쓰기는 사람이 누른 상태 바꾸기(/api/taskboards/status)뿐이고 tb.py 로 한다
- 사용률 Claude·Codex 한도 사용률은 orca account list 의 rateLimits 에서 읽는다(usage)
- 빈 세션 첫 요청 없이 연 세션은 터미널 화면에 Claude Code 입력줄이 보일 때만 보낼 수 있는 세션으로 싣는다(fresh_session)

이 서버는 터미널에 입력을 칠 수 있어 127.0.0.1 에만 열고, 처음 켤 때 만든 토큰(.token)을 요청 헤더로 받는다
(다른 사이트가 보낸 요청은 그 헤더를 못 붙인다). Host 헤더도 이 주소만 받는다.
"""

from __future__ import annotations

import base64
import fcntl
import importlib.util
import json
import os
import pty
import re
import secrets
import shlex
import shutil
import signal
import struct
import termios
import threading
import time
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ORCA = "/Applications/Orca.app/Contents/Resources/bin/orca"
HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8766
# 요청 토큰 — 한 번 만들어 파일(.token, 본인만 읽기)에 두고 다시 켤 때도 그대로 쓴다.
# 켤 때마다 바꾸면 열어 둔 페이지의 요청이 모두 403 이 되어 답이 안 나간다.
TOKEN_FILE = Path(__file__).with_name(".token")


def load_token() -> str:
    try:
        token = TOKEN_FILE.read_text().strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(token)
    TOKEN_FILE.chmod(0o600)
    return token


TOKEN = load_token()
INDEX = Path(__file__).with_name("index.html")
# 페이지 목록에 싣는 상태 — done·waiting·blocked 는 답을 기다리고(큐), working 은 답을 만드는 중이다.
# 맨 앞 카드를 저절로 고를 때는 페이지가 working 을 빼고 고른다.
LISTED_STATES = {"done", "waiting", "blocked", "working"}
CLI_TIMEOUT_S = 20
# 답 속 링크로 열지 않는 것 — 열면 프로그램이 실행된다.
NO_OPEN_SUFFIXES = (".app", ".command", ".tool", ".terminal", ".sh", ".workflow", ".scpt", ".applescript", ".pkg", ".jar")


def orca(*args: str) -> dict:
    proc = subprocess.run(
        [ORCA, *args, "--json"], capture_output=True, text=True, timeout=CLI_TIMEOUT_S
    )
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:500])
    if not out.get("ok"):
        raise RuntimeError(json.dumps(out.get("error") or out, ensure_ascii=False)[:500])
    return out.get("result") or {}


# working 세션의 대화 기록 판정 — orcaSessionId → (updatedAt, 답 글, 요청 글). updatedAt 이 그대로면 다시 읽지 않는다.
_working_info: dict[str, tuple[int, float, str | None, str | None, bool]] = {}
# updatedAt 이 그대로여도 이만큼 지나면 다시 읽는다 — 턴이 끝날 때 updatedAt 이 안 바뀌어도 놓치지 않게.
# 답을 보낸 직후에는 새 요청이 아직 기록에 없어 앞 턴(done)을 읽을 수 있어, 그 값이 오래 남지 않게 짧게 둔다.
INFO_TTL_S = 3
# 읽는 최근 기록 수 — 마지막 요청 뒤에 도구 호출이 쌓여도 그 요청까지 닿게 넉넉히(Orca 상한 100).
READ_LIMIT = "60"


# user 기록이지만 내가 쓴 글이 아닌 것 — 다른 세션이 보낸 메시지, 백그라운드 작업 알림 등.
# 「[Image: source: …]」는 붙인 이미지의 파일 위치만 적힌 줄이라 내 글로 치지 않는다.
NOT_MINE_PREFIXES = (
    "Another Claude session sent a message", "<task-notification>", "[SYSTEM NOTIFICATION", "<system-reminder>",
    "[Image: source:", "<local-command-caveat>", "<local-command-stdout>", "[Request interrupted",
)
_TAG = re.compile(r"<(command-name|command-args)>(.*?)</\1>", re.S)
# 붙여 넣은 글을 감싼 태그(<pasted_content id="…"> … </pasted_content id="…">). 대화 파일(.jsonl)에는 남고
# Orca 기록(agent read)에는 없어, 태그만 지우고 안의 글은 둔다 — 두 출처의 같은 요청이 같은 글이 되게 한다.
_PASTED_TAG = re.compile(r"</?pasted_content\b[^>]*>")


def my_request(text: str) -> str | None:
    """user 기록 → 내가 쓴 요청 글. 슬래시 명령은 「/명령 인자」로 바꾸고, 내 글이 아니면 None."""
    text = _PASTED_TAG.sub("", text).strip()
    if not text or text.startswith(NOT_MINE_PREFIXES):
        return None
    if "<command-name>" in text:
        tags = dict(_TAG.findall(text))
        return " ".join(v.strip() for v in (tags.get("command-name"), tags.get("command-args")) if v and v.strip()) or None
    return text


def working_info(session_id: str, updated_at: int) -> tuple[str | None, str | None, bool]:
    """대화 기록에서 읽은 (답 글, 요청 글, 기록 있음). working 세션과, 마지막 답이 비어 온 세션에 쓴다.

    orca agent list 는 working 세션의 lastAssistantMessage 를 비워 준다. 그래서 대화 기록(orca agent read)을 본다.
    - 답 글: 맨 끝 기록이 도구 호출 없는 assistant 글이면 그 글. 맨 끝이 도구 호출이면 정말 일하는 중이라
      None 이다. 백그라운드 작업을 걸어 두고 답을 남긴 세션은 Orca 가 working 으로 두지만 여기서 잡힌다.
    - 요청 글: 가장 최근 user 기록의 글 — 그 세션이 무엇을 위해 일하는지. 읽은 범위에 없으면 None.
    - 기록 있음: Orca 가 agent_no_transcript 를 주면 False — 아직 대화가 없는 세션(예: /resume 고르는 화면에
      떠 있는 터미널)이다. 이런 세션에 글과 Enter 를 보내면 그 화면에서 다른 세션이 열릴 수 있다.
    """
    now = time.monotonic()
    cached = _working_info.get(session_id)
    if cached and cached[0] == updated_at and now - cached[1] < INFO_TTL_S:
        return cached[2], cached[3], cached[4]
    reply = request = None
    has_transcript = True
    try:
        entries = orca("agent", "read", "--id", session_id, "--limit", READ_LIMIT).get("entries") or []
        last = entries[-1] if entries else None
        if last and last.get("role") == "assistant" and not last.get("tools") and (last.get("text") or "").strip():
            reply = last["text"]
        for e in reversed(entries):
            if e.get("role") == "user":
                request = my_request(e.get("text") or "")
                if request:
                    break
    except Exception as e:  # noqa: BLE001 — 못 읽으면 답·요청 없음으로 본다
        has_transcript = "agent_no_transcript" not in str(e)
    _working_info[session_id] = (updated_at, now, reply, request, has_transcript)
    return reply, request, has_transcript


# ── 선택지 질문 창(Orca state waiting) ─────────────────────────
# Orca 는 질문·선택지를 데이터로 주지 않는다(agent read 는 도구 이름만). 그래서 터미널 화면(orca terminal read)을
# 읽어 고른다. 화면 맨 아래에 「Enter to select」(새 판은 「enter to select」)가 있을 때만 질문 창으로 본다.
CHOICE_FOOTER = "enter to select"
# 질문 창 머리 줄 — 옛 판은 탭 표시(☐ 헤더 →), 새 판은 「Ask · 헤더」.
_ASK_HEAD = re.compile(r"^\s*Ask\s*·\s*(.*?)\s*$")
_OPTION = re.compile(r"^\s*(❯)?\s*(\d+)\.\s+(.*?)\s*$")
_TAB_MARK = re.compile(r"[☐☒✔]")
KEY_DOWN, KEY_UP, KEY_ENTER, KEY_ESC = "\x1b[B", "\x1b[A", "\r", "\x1b"
# ⌃Enter 로 보낼 때 Esc 와 글 사이에 쉬는 시간(초) — Esc 뒤 바로 온 글자를 ⌥+글자로 읽지 않을 만큼.
INTERRUPT_SETTLE_S = 0.3
# 키 사이 간격 — 한 번에 몰아 쓰면 화면 프로그램이 키 여럿을 한 입력으로 읽을 수 있다.
KEY_GAP_S = 0.08
TYPE_SOMETHING = "Type something"
_choice_cache: dict[str, tuple[int, float, dict | None]] = {}


def screen_lines(handle: str) -> list[str]:
    term = orca("terminal", "read", "--terminal", handle).get("terminal") or {}
    return [line.rstrip() for line in term.get("tail") or []]


def _head_line(line: str) -> str | None:
    """질문 창 머리 줄이면 헤더 글, 아니면 None. 새 판은 「Ask · 헤더」, 옛 판은 탭 표시로 시작하는 줄(← ☐ 헤더 →).

    탭 표시(☐·☒·✔)가 줄 가운데 있는 것만으로는 머리 줄로 보지 않는다 — 선택지 설명 글에도 그 글자가 나올 수 있다.
    """
    ask = _ASK_HEAD.match(line)
    if ask:
        return ask.group(1)
    body = line.strip().lstrip("←").strip()
    if body[:1] and _TAB_MARK.match(body):
        return _TAB_MARK.sub("", body).replace("→", "").strip()
    return None


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _is_head(lines: list[str], i: int, footer: int) -> bool:
    """lines[i] 가 질문 창 머리 줄인가. 옛 판 머리 줄(탭 표시로 시작)은 그 아래 첫 선택지보다 깊이 들여 쓰지 않는다 —
    더 깊이 들여 쓴 줄은 선택지 설명 글이다(예: 「✔ 표시된 항목만」으로 시작하는 설명)."""
    if _head_line(lines[i]) is None:
        return False
    if _ASK_HEAD.match(lines[i]):
        return True
    below = next((line for line in lines[i + 1 : footer] if _OPTION.match(line)), None)
    return below is None or _indent(lines[i]) <= _indent(below)


def parse_choice(lines: list[str]) -> dict | None:
    """터미널 화면 → {header, question, options:[{n, label, description, current}], answerable}. 질문 창이 아니면 None.

    answerable 이 False 인 창: 질문이 여러 개인 창(탭·Submit)과 여러 개를 고르는 창 — 화살표·Enter 만으로 답이 안 끝난다.
    선택지를 제대로 읽었는지 믿을 수 없는 창(지금 고른 선택지 ❯ 가 하나가 아니거나, 번호가 1부터 차례로 이어지지 않는 창)도
    False 다 — 그대로 ↑/↓ 를 세어 보내면 다른 선택지가 골라진다.
    """
    footer = max((i for i, line in enumerate(lines) if CHOICE_FOOTER in line.lower()), default=None)
    if footer is None:
        return None
    head = next((i for i in range(footer - 1, -1, -1) if _is_head(lines, i, footer)), None)
    if head is None:
        return None
    tab_line = lines[head]
    header = _head_line(tab_line) or ""
    multi_question = not _ASK_HEAD.match(tab_line) and (len(_TAB_MARK.findall(tab_line)) > 1 or "Submit" in tab_line)
    question: list[str] = []
    options: list[dict] = []
    # 선택지 번호가 놓이는 열 — 첫 선택지에서 정한다. 설명 글은 더 깊이 들여 쓰므로, 줄바꿈된 설명이
    # 「2. 단계」처럼 숫자로 시작해도 이 열과 다르면 선택지로 읽지 않는다.
    num_col = None
    for line in lines[head + 1 : footer]:
        m = _OPTION.match(line)
        if m and (num_col is None or m.start(2) == num_col):
            num_col = m.start(2)
            options.append({"n": int(m.group(2)), "label": m.group(3), "description": "", "current": bool(m.group(1))})
        elif not options and line.lstrip().startswith("│"):
            question.append(line.lstrip()[1:].strip())
        elif options and line.strip() and set(line.strip()) - set("─│ "):
            options[-1]["description"] = (options[-1]["description"] + " " + line.strip()).strip()
    if not options:
        return None
    multi_select = any(o["label"].startswith(("[ ]", "[✔]", "[x]", "[X]", "☐", "☒", "◯", "◉")) for o in options)
    trusted = sum(o["current"] for o in options) == 1 and [o["n"] for o in options] == list(range(1, len(options) + 1))
    return {
        "header": header,
        "question": " ".join(q for q in question if q),
        "options": options,
        "answerable": trusted and not (multi_question or multi_select),
    }


# 질문 창을 못 읽은 세션 — (세션, updatedAt) 마다 로그를 한 번만 남긴다.
_unparsed_logged: set[tuple[str, int]] = set()
UNPARSED_TAIL = 25


def waiting_choice(session_id: str, updated_at: int, handle: str | None) -> dict | None:
    """waiting 세션의 질문 창(parse_choice) — updatedAt 이 그대로면 INFO_TTL_S 동안 다시 읽지 않는다.

    못 읽으면 choice_unparsed 로그에 화면 끝부분을 남긴다 — Claude Code 가 질문 창 모양을 바꿨는지 나중에 알 수 있게.
    """
    if not handle:
        return None
    now = time.monotonic()
    cached = _choice_cache.get(session_id)
    if cached and cached[0] == updated_at and now - cached[1] < INFO_TTL_S:
        return cached[2]
    lines: list[str] = []
    try:
        lines = screen_lines(handle)
        choice = parse_choice(lines)
    except Exception:  # noqa: BLE001 — 화면을 못 읽으면 질문 창 없음으로 본다
        choice = None
    if choice is None and (session_id, updated_at) not in _unparsed_logged:
        _unparsed_logged.add((session_id, updated_at))
        log("choice_unparsed", id=(session_id or "")[:8], screen=lines[-UNPARSED_TAIL:])
    elif choice is not None and not choice["answerable"] and (session_id, updated_at) not in _unparsed_logged:
        _unparsed_logged.add((session_id, updated_at))
        log("choice_unanswerable", id=(session_id or "")[:8], screen=lines[-UNPARSED_TAIL:])
    _choice_cache[session_id] = (updated_at, now, choice)
    return choice


# ── 빈 세션(첫 요청 없이 연 세션) ─────────────────────────────
# Orca 는 막 연 Claude 세션을 done 으로 준다(Claude 의 SessionStart 를 done 으로 바꾼다). 답이 없고, Claude Code 는 첫 메시지를
# 받기 전에는 대화 파일을 쓰지 않아 orca agent read 가 agent_no_transcript 를 준다 — /resume 고르는 화면에 떠 있는 터미널과
# 같은 모양이다. 그래서 터미널 화면을 읽어, 맨 아래쪽에 Claude Code 입력줄(가로줄 바로 아래 「❯」 줄, 그 아래 다시 가로줄)이
# 보이고 고르는 화면의 안내 글이 없을 때만 빈 세션으로 본다. 아니면 지금처럼 보내기를 막는다(noTranscript).
FRESH_TAIL = 40  # 화면 끝에서 보는 줄 수
_PROMPT_LINE = re.compile(r"^\s*❯(\s|$)")
# 고르는 화면(/resume 세션 고르기, 선택지 창)에만 나오는 안내 글 — 입력줄 아래쪽에 하나라도 있으면 빈 세션으로 보지 않는다.
_PICKER_HINT = re.compile(
    r"show all (projects|worktrees)|only show current|archived|no sessions|searching|refreshing|to search|esc to cancel|"
    + re.escape(CHOICE_FOOTER),
    re.I,
)
_fresh_cache: dict[str, tuple[int, float, bool]] = {}
_fresh_logged: set[tuple[str, int]] = set()


def _is_rule(line: str) -> bool:
    """Claude Code 입력줄 위아래의 가로줄인가. 위 가로줄에는 세션 이름이 끼어 있을 수 있다(「──── 이름 ─」)."""
    s = line.strip()
    return len(s) >= 8 and s.startswith("───") and s.endswith("─") and s.count("─") * 2 >= len(s)


def prompt_box(lines: list[str]) -> bool:
    """화면 맨 아래쪽에 Claude Code 입력줄이 있는가(fresh_session)."""
    tail = lines[-FRESH_TAIL:]
    for i in range(len(tail) - 1, 0, -1):
        if _PROMPT_LINE.match(tail[i]) and _is_rule(tail[i - 1]):
            below = tail[i + 1 :]
            return any(_is_rule(x) for x in below) and not any(_PICKER_HINT.search(x) for x in tail[i - 1 :])
    return False


def fresh_session(session_id: str, updated_at: int, handle: str | None, title: str) -> bool:
    """대화 기록이 없는 done 세션이 첫 요청을 기다리는 빈 세션인가 — 화면에 입력줄이 보이면 True(prompt_box).
    updatedAt 이 그대로면 INFO_TTL_S 동안 다시 읽지 않는다. 빈 세션이 아니면 화면 끝부분을 로그에 한 번 남긴다
    (no_transcript_screen) — 빈 세션을 못 알아본 것인지 나중에 가릴 수 있게."""
    if not handle:
        return False
    now = time.monotonic()
    cached = _fresh_cache.get(session_id)
    if cached and cached[0] == updated_at and now - cached[1] < INFO_TTL_S:
        return cached[2]
    lines: list[str] = []
    try:
        lines = screen_lines(handle)
        fresh = prompt_box(lines)
    except Exception:  # noqa: BLE001 — 화면을 못 읽으면 빈 세션으로 보지 않는다(보내기를 막는 쪽)
        fresh = False
    if not fresh and (session_id, updated_at) not in _fresh_logged:
        _fresh_logged.add((session_id, updated_at))
        log("no_transcript_screen", id=(session_id or "")[:8], title=title, screen=lines[-UNPARSED_TAIL:])
    _fresh_cache[session_id] = (updated_at, now, fresh)
    return fresh


def send_key(handle: str, key: str) -> None:
    orca("terminal", "send", "--terminal", handle, "--text", key)
    time.sleep(KEY_GAP_S)


def choose(handle: str, n: int, expect_question: str, text: str) -> dict:
    """질문 창에서 n 번 선택지를 고른다 — ↑/↓ 로 옮긴 뒤 Enter. 「Type something.」이면 글을 친 뒤 Enter.

    보내기 직전에 화면을 다시 읽어, 클큐가 보여 준 질문(expect_question)과 같을 때만 보낸다.
    """
    choice = parse_choice(screen_lines(handle))
    if not choice:
        raise ValueError("질문 창이 닫혔습니다 — 이미 답했거나 다른 화면입니다")
    if not choice["answerable"]:
        raise ValueError("클큐에서 답할 수 없는 질문 창입니다 — 터미널에서 답하세요")
    if choice["question"] != expect_question:
        raise ValueError("질문이 바뀌었습니다 — 새로 읽은 질문을 보고 다시 고르세요")
    options = choice["options"]
    target = next((i for i, o in enumerate(options) if o["n"] == n), None)
    if target is None:
        raise ValueError(f"{n} 번 선택지가 없습니다")
    typed = options[target]["label"].startswith(TYPE_SOMETHING)
    if typed and not text:
        raise ValueError("「Type something.」에는 보낼 글이 있어야 합니다")
    current = next(i for i, o in enumerate(options) if o["current"])  # answerable 이면 ❯ 가 꼭 하나 있다
    key = KEY_DOWN if target > current else KEY_UP
    for _ in range(abs(target - current)):
        send_key(handle, key)
    if typed:
        orca("terminal", "send", "--terminal", handle, "--text", text)
        time.sleep(KEY_GAP_S)
    send_key(handle, KEY_ENTER)
    return {"chosen": n, "label": options[target]["label"]}


# ── 이전 메시지 ───────────────────────────────────────────────
# 카드의 「이전 메시지」 — 내 메시지와 Claude 답을 실제로 쌓인 순서대로 준다.
# Orca 의 agent read 는 Claude 가 일하는 중에 보낸 메시지(대화 파일의 attachment · queued_command)를 돌려주지
# 않아, Claude Code 대화 파일(.jsonl)을 직접 읽는다. 파일을 못 찾으면 agent read 로 대신한다(source "orca").
HISTORY_LIMIT = 200
# 세션 이름(/rename) 최대 길이 — 목록 한 줄에 들어갈 만큼.
RENAME_MAX = 80
HISTORY_LIMIT_ORCA = "100"
_SESSION_ID = re.compile(r"^[0-9a-f-]{36}$")
# Claude Code 설정 폴더 — 기본(~/.claude)과 Orca 가 계정마다 만든 폴더. 각 폴더의 sessions/<pid>.json 이
# 떠 있는 세션의 name · cwd · sessionId 를, projects/*/<sessionId>.jsonl 이 대화 파일을 가진다.
CLAUDE_HOMES = [Path.home() / ".claude", *Path.home().glob("Library/Application Support/orca/claude-profiles/*/home")]


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def live_registrations() -> list[tuple[Path, dict]]:
    """떠 있는 Claude 세션의 등록 파일(설정 폴더, 내용) 목록."""
    out = []
    for home in CLAUDE_HOMES:
        for f in (home / "sessions").glob("*.json"):
            try:
                reg = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if _alive(reg.get("pid")):
                out.append((home, reg))
    return out


_PANE_KEY = re.compile(r"(?:^|\s)ORCA_PANE_KEY=(\S+)")
_pane_keys: dict[tuple, str | None] = {}  # (pid, procStart) → ORCA_PANE_KEY


def pane_key_of(reg: dict) -> str | None:
    """Claude 프로세스의 환경변수 ORCA_PANE_KEY — orca agent list 의 paneKey 와 같은 값이다. 없거나 못 읽으면 None."""
    key = (reg.get("pid"), reg.get("procStart"))
    if key not in _pane_keys:
        try:
            out = subprocess.run(
                ["/bin/ps", "eww", "-o", "command=", "-p", str(reg.get("pid"))],
                capture_output=True, text=True, errors="replace", timeout=5,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        # ps 는 명령 인자 뒤에 환경변수를 잇는다 — 첫 요청 글(인자)에 같은 이름이 있어도 환경변수를 고르게 마지막 것을 쓴다.
        found = _PANE_KEY.findall(out)
        _pane_keys[key] = found[-1] if found else None
    return _pane_keys[key]


def registration(
    title: str, cwd: str, pane_key: str | None, regs: list[tuple[Path, dict]] | None = None
) -> tuple[Path, dict] | None:
    """Orca 세션(제목·작업 폴더·paneKey) → Claude 세션 등록 파일.
    같은 터미널 칸(paneKey)에서 도는 세션을 고른다. 제목만으로는 못 찾는다 — 세션 이름이 지어지기 전(대개 첫 답을
    만드는 동안) Orca 제목은 첫 요청 글이고 등록 파일의 name 은 「agent-tutor-9f」 같은 임시 이름이다.
    칸으로 하나를 못 고르면 name 이 제목과 같은 것을 고른다. 같은 제목이 여럿이면 작업 폴더로 거르고,
    그래도 하나가 아니면 None."""
    regs = live_registrations() if regs is None else regs
    if pane_key:
        here = [(h, r) for h, r in regs if pane_key_of(r) == pane_key]
        if len(here) == 1:
            return here[0]
    found = [(h, r) for h, r in regs if r.get("name") == title]
    if len(found) > 1:
        found = [(h, r) for h, r in found if r.get("cwd") == cwd]
    # 같은 Claude 세션을 두 프로세스가 등록한 경우(예: 다른 설정 폴더에서 resume 했는데 옛 프로세스가 아직 떠 있음) —
    # 세션 id 가 하나뿐이면 같은 세션이니, 대화 파일이 있는 설정 폴더 쪽을 고른다.
    if len(found) > 1 and len({r.get("sessionId") for _, r in found}) == 1:
        sid = found[0][1].get("sessionId")
        found = [next(((h, r) for h, r in found if any((h / "projects").glob(f"*/{sid}.jsonl"))), found[0])]
    return found[0] if len(found) == 1 else None


def transcript_path(title: str, cwd: str, pane_key: str | None) -> Path | None:
    """Orca 세션(제목·작업 폴더·paneKey) → 대화 파일."""
    found = registration(title, cwd, pane_key)
    if found is None:
        return None
    home, reg = found
    return next(iter((home / "projects").glob(f"*/{reg.get('sessionId')}.jsonl")), None)


# ── 백그라운드 작업 ───────────────────────────────────────
# 세션이 답을 남긴 뒤에도 도는 서브에이전트·셸·Monitor·Workflow 를 대화 파일에서 찾는다. 파일은 수십 MB 까지 커지므로
# 처음 한 번만 다 읽고, 그다음부터는 새로 붙은 줄만 읽는다.
# - 시작: 도구 결과(toolUseResult)의 backgroundTaskId(셸) · agentId(서브에이전트) · taskId(Monitor·Workflow)
# - 끝: <status> 가 든 <task-notification>, 또는 TaskStop 의 결과. Monitor 가 사건마다 보내는 알림에는 <status> 가 없다.
# - 팀원(teammate_spawned)은 끝 알림이 없어, 그 팀원의 대화 파일 끝을 본다(_teammate_busy). 팀원을 TaskStop 으로 멈추면
#   결과의 task_id 가 시작할 때의 agentId 와 달라, TaskStop 에 넘긴 이름으로 찾는다.
BG_KINDS = {"Agent": "서브에이전트", "Task": "서브에이전트", "Bash": "셸", "Monitor": "Monitor", "Workflow": "Workflow"}
_BG_MARKS = (b'"tool_use"', b"backgroundTaskId", b"agentId", b'"taskId"', b'"task_type"', b"<task-notification>")
_BG_NOTE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
_BG_NOTE_ID = re.compile(r"<task-id>([^<]+)</task-id>")
TEAMMATE_TAIL_BYTES = 256 * 1024
_bg_files: dict[Path, dict] = {}  # 대화 파일 → {"offset", "calls", "tasks", "ended"}
_bg_lock = threading.Lock()


def _iso_ms(ts) -> int:
    try:
        return int(datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def _bg_record(d: dict, st: dict) -> None:
    """대화 기록 한 줄을 st(calls·tasks·ended)에 반영한다."""
    if d.get("type") == "queue-operation" and d.get("operation") == "enqueue":
        for note in _BG_NOTE.findall(str(d.get("content") or "")):
            tid = _BG_NOTE_ID.search(note)
            if tid and "<status>" in note:
                st["ended"].add(tid[1])
        return
    content = (d.get("message") or {}).get("content")
    if not isinstance(content, list):
        return
    result = d.get("toolUseResult")
    for b in content:
        if not isinstance(b, dict):
            continue
        if d.get("type") == "assistant" and b.get("type") == "tool_use" and b.get("name") in (*BG_KINDS, "TaskStop"):
            i = b.get("input") or {}
            if b["name"] == "TaskStop":
                st["calls"][b.get("id")] = ("TaskStop", str(i.get("task_id") or ""))
                continue
            label = i.get("description") or i.get("name") or i.get("command") or b["name"]
            st["calls"][b.get("id")] = (b["name"], " ".join(str(label).split())[:120])
        elif b.get("type") == "tool_result" and isinstance(result, dict):
            if result.get("task_type") and result.get("task_id"):  # TaskStop
                st["ended"].add(result["task_id"])
                _, target = st["calls"].pop(b.get("tool_use_id"), (None, None))
                for tid in [k for k, t in st["tasks"].items() if target and target in (k, t["name"])]:
                    del st["tasks"][tid]
                continue
            name, label = st["calls"].pop(b.get("tool_use_id"), (None, None))
            if name is None or name == "TaskStop":
                continue
            status = result.get("status")
            if name == "Bash":
                tid = result.get("backgroundTaskId")
            elif name in ("Agent", "Task"):
                tid = result.get("agentId") if status in ("async_launched", "teammate_spawned") else None
            else:
                tid = result.get("taskId")
            if tid:
                st["tasks"][tid] = {
                    "kind": BG_KINDS[name],
                    "label": result.get("summary") or label if name == "Workflow" else label,
                    "startedAt": _iso_ms(d.get("timestamp")),
                    "teammate": status == "teammate_spawned",
                    "name": result.get("name"),
                }


def _teammate_busy(path: Path) -> bool:
    """팀원의 대화 파일 끝이 답을 마친 기록(end_turn)이면 쉬는 중이다. 그 뒤에 새 요청이 있으면 다시 일하는 중이다."""
    try:
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - TEAMMATE_TAIL_BYTES))
            lines = f.read().splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "assistant":
            return (d.get("message") or {}).get("stop_reason") != "end_turn"
        if d.get("type") in ("api-request", "user"):
            return b"[Request interrupted" not in line
    return True


def background_tasks(home: Path, reg: dict) -> list[dict]:
    """이 세션에서 지금 도는 백그라운드 작업 [{kind, label, startedAt}] — 시작한 순서대로."""
    path = next(iter((home / "projects").glob(f"*/{reg.get('sessionId')}.jsonl")), None)
    if path is None:
        return []
    with _bg_lock:
        try:
            size = path.stat().st_size
            st = _bg_files.get(path)
            if st is None or size < st["offset"]:
                st = _bg_files[path] = {"offset": 0, "calls": {}, "tasks": {}, "ended": set()}
            if size > st["offset"]:
                with path.open("rb") as f:
                    f.seek(st["offset"])
                    for line in f:
                        if not line.endswith(b"\n"):
                            break  # 쓰는 도중인 줄 — 다음에 다시 읽는다
                        st["offset"] += len(line)
                        if any(m in line for m in _BG_MARKS):
                            try:
                                _bg_record(json.loads(line), st)
                            except ValueError:
                                pass
        except OSError:
            return []
        for tid in st["ended"] & st["tasks"].keys():
            del st["tasks"][tid]
        tasks = list(st["tasks"].items())
    # Claude 프로세스가 뜨기 전에 시작한 작업은 앞 프로세스와 함께 끝났다(resume 한 세션).
    since = reg.get("startedAt") or 0
    return [
        {"kind": t["kind"], "label": t["label"], "startedAt": t["startedAt"]}
        for tid, t in tasks
        if t["startedAt"] >= since and (not t["teammate"] or _teammate_busy(path.with_suffix("") / "subagents" / f"agent-{tid}.jsonl"))
    ]


# ── shortly 요약 ──────────────────────────────────────────
# shortly 모드(~/.claude/mods/shortly)는 답마다 만든 요약을 Claude 세션 id 별 파일에 모은다:
#   ~/.cache/shortly/<세션 id>.json = {"sessionId", "summaries": [{"turnId", "summary", "answerHead"}, ...]}
# answerHead 는 요약한 답의 앞 SHORTLY_HEAD 글자(앞뒤 공백 뗀 뒤)다. 답 글의 앞부분과 맞대어 어느 답의 요약인지 찾는다.
# 모드가 파일을 다 쓰기 전에 읽으면 JSON 이 깨져 있다 — 그 폴링에서만 요약을 빼고 다음 폴링에 다시 읽는다.
SHORTLY_DIR = Path.home() / ".cache" / "shortly"
SHORTLY_HEAD = 120


def shortly_by_head(claude_session_id: str | None) -> dict[str, str]:
    """그 세션의 요약을 「답의 앞부분 → 요약」으로. 파일이 없거나 깨졌으면 빈 dict."""
    if not claude_session_id or not _SESSION_ID.match(claude_session_id):
        return {}
    try:
        data = json.loads((SHORTLY_DIR / f"{claude_session_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    listed = data.get("summaries") if isinstance(data, dict) else None
    out = {}
    for k in listed if isinstance(listed, list) else []:
        if isinstance(k, dict) and isinstance(k.get("answerHead"), str) and isinstance(k.get("summary"), str):
            out[k["answerHead"]] = k["summary"]
    return out


def summary_of(text: str | None, by_head: dict[str, str]) -> str | None:
    """답 글에 붙일 shortly 요약. 그 답의 요약이 없으면 None."""
    return by_head.get((text or "").strip()[:SHORTLY_HEAD]) if text and by_head else None


def _texts(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def history_from_transcript(path: Path) -> list[dict]:
    out: list[dict] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            # 대부분의 줄은 메시지가 아니다 — 쓸 줄만 JSON 으로 푼다.
            if '"type":"user"' not in line and '"type":"assistant"' not in line and "queued_command" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("isSidechain") or row.get("isMeta"):
                continue
            kind = row.get("type")
            if kind == "attachment":
                att = row.get("attachment") or {}
                # prompt 는 글이거나, 이미지를 붙였으면 블록 목록이다.
                text = my_request(_texts(att.get("prompt"))) if att.get("type") == "queued_command" else None
                role = "user"
            elif kind == "user":
                content = (row.get("message") or {}).get("content")
                if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    continue
                text = my_request(_texts(content))
                role = "user"
            elif kind == "assistant":
                text = _texts((row.get("message") or {}).get("content")).strip() or None
                role = "assistant"
            else:
                continue
            if not text:
                continue
            if out and out[-1]["role"] == role == "user" and out[-1]["text"] == text:
                continue  # 같은 메시지가 queued_command 와 user 로 두 번 적힌 경우
            out.append({"role": role, "text": text})
    return out[-HISTORY_LIMIT:]


# ── 문서함 ───────────────────────────────────────────────
# 세션이 만든 문서 — Claude 답에 [글](file:///…) 로 링크한 파일 가운데 문서 확장자이고, 세션의 첫 기록 뒤에 생겼고, 지금도 있는 것.
# 도구 호출이 아니라 링크로 찾는다: 문서를 셸이나 서브에이전트로 만들면 이 세션의 Write 기록에 남지 않는다.
DOC_SUFFIXES = {".html", ".md", ".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".txt", ".key", ".png", ".jpg", ".jpeg", ".svg"}
DOC_SKIP_NAMES = {"CLAUDE.md", "AGENTS.md", "SKILL.md", "MEMORY.md"}
# 여러 세션이 함께 고치는 기록 — 이 세션의 문서가 아니다. 작업 보드는 작업 현황 탭에서 본다.
DOC_SKIP_DIRS = [(Path.home() / "docs" / "agent" / d).resolve() for d in ("taskboard", "mistakes", "decisions", "tmp")]
DOC_SKIP_DIRS.append((Path.home() / ".claude" / "skills").resolve())
_DOC_LINK = re.compile(r"\[([^\]\n]*)\]\(<?(file://[^)>\s]+)>?[^)\n]*\)")
_git_added: dict[tuple[str, float], float | None] = {}  # (경로, 생성 시각) → 저장소에 처음 커밋된 시각


def _first_commit_at(path: Path, born: float) -> float | None:
    """git 저장소 안의 파일이 처음 커밋된 시각. 저장소 밖이거나 커밋한 적이 없으면 None."""
    if not any((p / ".git").exists() for p in path.parents):
        return None
    key = (str(path), born)
    if key not in _git_added:
        try:
            out = subprocess.run(
                ["git", "-C", str(path.parent), "log", "--diff-filter=A", "--format=%at", "--", path.name],
                capture_output=True, text=True, timeout=CLI_TIMEOUT_S, check=False,
            ).stdout.split()
        except (OSError, subprocess.SubprocessError):
            return None
        _git_added[key] = float(out[-1]) if out else None
    return _git_added[key]


def session_docs(path: Path) -> list[dict]:
    """대화 파일 → 이 세션에서 만든 문서 [{title, url, path, updatedAt}], 최근에 고친 순서."""
    started = 0.0
    links: dict[str, str] = {}  # 파일 경로 → 마지막으로 링크한 글
    with path.open(encoding="utf-8") as f:
        for line in f:
            if started and ('"type":"assistant"' not in line or "file://" not in line):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            started = started or _iso_ms(row.get("timestamp")) / 1000
            if row.get("type") != "assistant" or row.get("isSidechain"):
                continue
            for title, url in _DOC_LINK.findall(_texts((row.get("message") or {}).get("content"))):
                links[unquote(urlsplit(url).path)] = title.strip(" `*")
    docs: dict[Path, dict] = {}
    for raw, title in links.items():
        p = Path(raw)
        if p.suffix.lower() not in DOC_SUFFIXES or p.name in DOC_SKIP_NAMES:
            continue
        if any(part.lower() == "archive" or part.startswith(".") for part in p.parts):
            continue
        try:
            real = p.resolve()
            stat = real.stat()
        except OSError:
            continue  # 옮기거나 지운 파일
        if not real.is_file() or any(real.is_relative_to(d) for d in DOC_SKIP_DIRS):
            continue
        # 파일을 통째로 바꿔 쓰는 편집기는 생성 시각도 새로 찍는다 — 저장소 파일은 처음 커밋된 때로 한 번 더 본다.
        added = _first_commit_at(real, stat.st_birthtime)
        if stat.st_birthtime < started or (added is not None and added < started):
            continue
        home = str(Path.home())
        docs[real] = {
            "title": title or p.name,
            "url": p.as_uri(),
            "path": "~" + raw[len(home):] if raw.startswith(home + "/") else raw,
            "updatedAt": int(stat.st_mtime * 1000),
        }
    return sorted(docs.values(), key=lambda d: -d["updatedAt"])


def history(session_id: str) -> dict:
    places = orca("agent", "show", "--id", session_id).get("places") or []
    # 오래 쉰 세션은 agent show 가 places 를 비워 준다 — 같은 값이 있는 세션 목록에서 찾는다.
    if not places:
        places = [a for a in orca("agent", "list").get("agents") or [] if a.get("orcaSessionId") == session_id]
    place = places[0] if places else {}
    cwd = (place.get("worktreeId") or "").split("::", 1)[-1]
    path = transcript_path(place.get("title") or "", cwd, place.get("paneKey"))
    if path:
        # Claude 답마다 그 답의 shortly 요약을 붙인다(없으면 summary 칸 없음).
        by_head = shortly_by_head(path.stem)
        entries = history_from_transcript(path)
        for e in entries:
            summary = summary_of(e["text"], by_head) if e["role"] == "assistant" else None
            if summary:
                e["summary"] = summary
        return {"entries": entries, "source": "transcript", "docs": session_docs(path)}
    entries = orca("agent", "read", "--id", session_id, "--limit", HISTORY_LIMIT_ORCA).get("entries") or []
    out = []
    for e in entries:
        text = (e.get("text") or "").strip()
        if not text:
            continue
        if e.get("role") == "user":
            mine = my_request(text)
            if mine:
                out.append({"role": "user", "text": mine})
        elif e.get("role") == "assistant":
            out.append({"role": "assistant", "text": text})
    return {"entries": out, "source": "orca"}


# ── 새 세션·resume ─────────────────────────────────────────
# 새 세션: Orca 에 등록된 프로젝트(orca repo list) 폴더에서 orca agent launch 로 연다.
# resume: Orca 가 새 터미널에 쓰는 Claude 계정(orca account list 의 activeAccountId)의 대화 파일을 최신순으로
# 나열하고, 고르면 그 프로젝트에 터미널을 열어 원래 작업 폴더에서 claude --resume <세션 id> 를 실행한다.
# Claude Code 는 작업 폴더별로 대화를 찾아서, 원래 폴더가 아니면 그 세션을 못 찾는다.
RESUME_LIMIT = 60
TAIL_BYTES = 256 * 1024


def repos() -> list[dict]:
    """Orca 사이드바에 보이는 프로젝트. Orca 에서 숨긴 것(hiddenAt)은 뺀다."""
    data = orca("repo", "list")
    rows = data.get("repos") if isinstance(data, dict) else data
    return [
        {"name": r.get("displayName") or r.get("name") or Path(r.get("path") or "").name, "path": r.get("path")}
        for r in rows or []
        if r.get("path") and not r.get("hiddenAt")
    ]


def project_of(cwd: str, repo_list: list[dict]) -> dict | None:
    """작업 폴더를 품은 프로젝트 — 가장 긴 경로가 맞는 것."""
    hits = [r for r in repo_list if cwd == r["path"] or cwd.startswith(r["path"].rstrip("/") + "/")]
    return max(hits, key=lambda r: len(r["path"]), default=None)


def active_claude_home() -> Path | None:
    claude = (orca("account", "list") or {}).get("claude") or {}
    active = claude.get("activeAccountId")
    home = next((a.get("home") for a in claude.get("accounts") or [] if a.get("id") == active), None)
    return Path(home) if home else None


def live_session_ids() -> set[str]:
    ids = set()
    for home in CLAUDE_HOMES:
        for f in (home / "sessions").glob("*.json"):
            try:
                reg = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if _alive(reg.get("pid")) and reg.get("sessionId"):
                ids.add(reg["sessionId"])
    return ids


def _transcript_meta(path: Path) -> dict:
    """대화 파일 → {title, lastPrompt, cwd}. 제목·마지막 요청은 파일 끝에서, 작업 폴더는 앞에서 읽는다."""
    meta = {"title": "", "lastPrompt": "", "cwd": ""}
    with path.open("rb") as f:
        for raw in f:
            if b'"cwd"' in raw:
                try:
                    meta["cwd"] = json.loads(raw).get("cwd") or ""
                except ValueError:
                    pass
                if meta["cwd"]:
                    break
        size = path.stat().st_size
        f.seek(max(0, size - TAIL_BYTES))
        tail = f.read().decode("utf-8", "replace").splitlines()
    for line in tail:
        if '"custom-title"' in line or '"last-prompt"' in line:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "custom-title" and row.get("customTitle"):
                meta["title"] = row["customTitle"]
            elif row.get("type") == "last-prompt" and row.get("lastPrompt"):
                meta["lastPrompt"] = row["lastPrompt"]
    return meta


def resumable() -> dict:
    home = active_claude_home()
    if not home:
        return {"sessions": [], "home": None}
    repo_list = repos()
    live = live_session_ids()
    files = sorted(home.glob("projects/*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for f in files:
        sid = f.stem
        if sid in live or not _SESSION_ID.match(sid):
            continue
        meta = _transcript_meta(f)
        if not (meta["title"] or meta["lastPrompt"]) or not meta["cwd"]:
            continue
        # 폴더 이름을 바꾸고 옛 이름을 심볼릭 링크로 남긴 경우 — 링크를 따라간 폴더로도 프로젝트를 찾는다.
        cwd = meta["cwd"]
        project = project_of(cwd, repo_list)
        if not project:
            cwd = os.path.realpath(cwd)
            project = project_of(cwd, repo_list)
        out.append(
            {
                "sessionId": sid,
                "title": meta["title"] or snip(meta["lastPrompt"]),
                "lastPrompt": snip(meta["lastPrompt"]),
                "cwd": cwd,
                # Orca 프로젝트 밖(작업 폴더가 등록된 프로젝트 안에 없음)이면 Orca 로 열 수 없다 — canResume False.
                "project": project["name"] if project else f"Orca 밖 · {Path(meta['cwd']).name}",
                "projectPath": project["path"] if project else None,
                "canResume": bool(project),
                "mtime": int(f.stat().st_mtime * 1000),
            }
        )
        if len(out) >= RESUME_LIMIT:
            break
    return {"sessions": out, "home": str(home)}


def launch(repo_path: str, prompt: str, images: list[str]) -> dict:
    """새 세션을 연다. 이미지는 첫 요청 끝에 파일 경로로 붙인다 — 시작 인자로 받은 글은 첨부로 바뀌지 않으니
    Claude 가 그 경로를 Read 로 읽는다."""
    if repo_path not in {r["path"] for r in repos()}:
        raise ValueError("Orca 에 등록된 프로젝트가 아닙니다")
    for p in images:
        check_upload(p)
    if images:
        prompt = "\n\n".join(x for x in [prompt, "첨부 이미지:\n" + "\n".join(images)] if x)
    args = ["agent", "launch", "--agent", "claude", "--surface", "terminal", "--worktree", f"path:{repo_path}"]
    if prompt:
        args += ["--prompt", prompt]
    return orca(*args)


def resume(session_id: str) -> dict:
    item = next((s for s in resumable()["sessions"] if s["sessionId"] == session_id), None)
    if not item:
        raise ValueError("resume 목록에 없는 세션입니다 — 이미 열려 있거나 대화 파일이 없습니다")
    if not item["projectPath"]:
        raise ValueError(f"작업 폴더({item['cwd']})가 Orca 프로젝트 안에 없어 열 수 없습니다")
    home = active_claude_home()
    command = (
        f"cd {shlex.quote(item['cwd'])} && "
        f"CLAUDE_CONFIG_DIR={shlex.quote(str(home))} claude --resume {shlex.quote(session_id)}"
    )
    return orca(
        "terminal", "create", "--worktree", f"path:{item['projectPath']}",
        "--title", item["title"][:60], "--command", command,
    )


# ── 이미지 첨부 ───────────────────────────────────────────────
# 페이지가 보낸 이미지를 UPLOAD_DIR/<날짜>/ 에 저장하고, 보낼 때 그 경로만 붙여넣기 표시(bracketed paste)로 감싸
# 터미널에 넣는다. Claude Code 는 붙여넣은 글이 이미지 파일 경로 하나뿐이면 [Image #n] 첨부로 바꾼다
# (경로를 글과 섞어 넣으면 바꾸지 않는다). 그다음 글과 Enter 를 보내면 이미지와 함께 한 메시지로 간다.
# 경로에 띄어쓰기가 있으면 붙여넣기가 갈라질 수 있어 홈 아래 띄어쓰기 없는 폴더에 둔다.
UPLOAD_DIR = Path.home() / ".cache" / "queueing" / "uploads"
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_BODY_BYTES = 30 * 1024 * 1024
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"
# 경로를 붙여넣은 뒤 Claude Code 가 파일을 읽어 첨부로 바꿀 때까지 기다리는 시간.
ATTACH_WAIT_S = 0.6


def save_upload(data_url: str) -> str:
    m = re.match(r"^data:(image/[a-z+]+);base64,(.+)$", data_url, re.S)
    if not m or m.group(1) not in IMAGE_TYPES:
        raise ValueError("png·jpg·gif·webp 이미지만 받습니다")
    raw = base64.b64decode(m.group(2), validate=False)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("이미지가 20MB 를 넘습니다")
    folder = UPLOAD_DIR / time.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{secrets.token_hex(8)}.{IMAGE_TYPES[m.group(1)]}"
    path.write_bytes(raw)
    return str(path)


def check_upload(p: str) -> Path:
    path = Path(p)
    if not str(path).startswith(str(UPLOAD_DIR) + "/") or ".." in path.parts or not path.is_file() or " " in str(path):
        raise ValueError(f"올린 이미지가 아닙니다: {p}")
    return path


def attach_images(handle: str, paths: list[str]) -> None:
    for p in paths:
        path = check_upload(p)
        orca("terminal", "send", "--terminal", handle, "--text", f"{PASTE_START}{path}{PASTE_END}")
        time.sleep(ATTACH_WAIT_S)


# ── 로그 ─────────────────────────────────────────────────────
# logs/queueing-YYYY-MM-DD.jsonl 에 한 줄에 사건 하나(JSON)를 남긴다. 서버 사건(src server)과 페이지가
# /api/log 로 보낸 사건(src page)이 한 파일에 시각 순으로 쌓여, 「왜 안 바뀌었나」를 나중에 따라갈 수 있다.
LOG_DIR = Path(__file__).with_name("logs")
_log_lock = threading.Lock()
SNIPPET = 80


def snip(text) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= SNIPPET else text[:SNIPPET] + "…"


def log(event: str, src: str = "server", **fields) -> None:
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "src": src, "event": event, **fields}
    line = json.dumps(row, ensure_ascii=False)
    with _log_lock:
        LOG_DIR.mkdir(exist_ok=True)
        with (LOG_DIR / f"queueing-{time.strftime('%Y-%m-%d')}.jsonl").open("a", encoding="utf-8") as f:
            f.write(line + "\n")


# 세션마다 직전에 본 값 — 목록에 들어옴·빠짐, 상태 변화, 새 답, 질문 창을 바뀐 때만 남긴다.
_last_seen: dict[str, dict] = {}


def log_list_changes(items: list[dict]) -> None:
    current = {}
    for it in items:
        sid = it["id"]
        snap = {
            "state": it["state"],
            "title": it["title"],
            "message": it.get("message") or "",
            "choice": (it.get("choice") or {}).get("question") or "",
            "noTranscript": bool(it.get("noTranscript")),
            "fresh": bool(it.get("fresh")),
        }
        current[sid] = snap
        prev = _last_seen.get(sid)
        base = {"id": sid[:8], "title": it["title"]}
        if prev is None:
            log("session_in", **base, state=snap["state"], **({"fresh": True} if snap["fresh"] else {}))
            continue
        if snap["fresh"] and not prev["fresh"]:
            log("fresh_session", **base)
        if prev["state"] != snap["state"]:
            log("state_change", **base, **{"from": prev["state"], "to": snap["state"]})
        if snap["message"] and prev["message"] != snap["message"]:
            log("new_message", **base, state=snap["state"], text=snip(snap["message"]))
        if snap["choice"] and prev["choice"] != snap["choice"]:
            log("choice_seen", **base, question=snip(snap["choice"]))
        if snap["noTranscript"] and not prev["noTranscript"]:
            log("no_transcript", **base)
    for sid, prev in _last_seen.items():
        if sid not in current:
            log("session_out", id=sid[:8], title=prev["title"], last_state=prev["state"])
    _last_seen.clear()
    _last_seen.update(current)


# 다른 세션이 일을 맡기려고 띄운 작업용 터미널(orca orchestration worker)은 리스트에서 뺀다. worker 기록의 모양을
# 몰라도 걸리도록, 기록 안의 터미널 handle(term_…)과 탭 위치(tabId:leafId)를 모두 모은다. 10초마다 새로 읽는다.
WORKER_TTL_S = 10
_workers_cache: tuple[float, set[str]] = (0.0, set())
_TERM_HANDLE = re.compile(r"term_[0-9a-f-]{8,}")
_PANE_KEY = re.compile(r"[0-9a-f-]{36}:[0-9a-f-]{36}")


def worker_marks() -> set[str]:
    global _workers_cache
    now = time.monotonic()
    if now - _workers_cache[0] < WORKER_TTL_S:
        return _workers_cache[1]
    marks: set[str] = set()
    try:
        workers = orca("orchestration", "worker-list").get("workers") or []
        dumped = json.dumps(workers)
        marks = set(_TERM_HANDLE.findall(dumped)) | set(_PANE_KEY.findall(dumped))
    except Exception:  # noqa: BLE001 — 못 읽으면 거르지 않는다
        marks = set()
    _workers_cache = (now, marks)
    return marks


# 작업 폴더 → 워크스페이스 이름 — orca worktree list 의 displayName 이 Orca 사이드바의 워크스페이스 이름이다.
# 작업 현황판의 담당 세션이 닫혀 있어도 그 세션의 작업 폴더(owner.cwd)로 워크스페이스를 찾게 페이지에 준다.
_worktree_cache: tuple[float, list[dict]] = (0.0, [])


def worktree_names() -> list[dict]:
    """[{path, name}] — 못 읽으면 지난 값을 그대로 쓴다. repo_index 와 같은 주기로 다시 읽는다."""
    global _worktree_cache
    now = time.monotonic()
    if now - _worktree_cache[0] < REPO_ORDER_TTL_S:
        return _worktree_cache[1]
    rows = _worktree_cache[1]
    try:
        data = orca("worktree", "list")
        wts = data.get("worktrees") if isinstance(data, dict) else data
        rows = [{"path": w["path"], "name": w["displayName"]} for w in wts or [] if w.get("path") and w.get("displayName")]
    except Exception:  # noqa: BLE001
        pass
    _worktree_cache = (now, rows)
    return rows


# 프로젝트(repo) 순서와 폴더 — orca repo list 가 돌려주는 순서가 Orca 사이드바의 프로젝트 순서다. 워크스페이스를 이 순서로
# 놓고, 워크스페이스의 「+」(새 세션)가 그 프로젝트 폴더를 골라 둔 채 새 세션 창을 열도록 폴더도 함께 준다.
REPO_ORDER_TTL_S = 10
_repo_index_cache: tuple[float, dict[str, int], dict[str, str]] = (0.0, {}, {})


def repo_index() -> tuple[dict[str, int], dict[str, str]]:
    """(repo id → 사이드바 순번, repo id → 프로젝트 폴더). 못 읽으면 지난 값을 그대로 쓴다."""
    global _repo_index_cache
    now = time.monotonic()
    if now - _repo_index_cache[0] < REPO_ORDER_TTL_S:
        return _repo_index_cache[1], _repo_index_cache[2]
    order, paths = _repo_index_cache[1], _repo_index_cache[2]
    try:
        data = orca("repo", "list")
        rows = [r for r in (data.get("repos") if isinstance(data, dict) else data) or [] if r.get("id")]
        order = {r["id"]: i for i, r in enumerate(rows)}
        paths = {r["id"]: r["path"] for r in rows if r.get("path")}
    except Exception:  # noqa: BLE001
        pass
    _repo_index_cache = (now, order, paths)
    return order, paths


# 고정 워크스페이스 — 열린 세션이 없어도 왼쪽 목록에 늘 내려 준다. 이름은 Orca 에서 바꿀 수 있어 폴더로 정해 두고,
# 지금 이름은 orca worktree list 에서 찾는다. 뒤의 이름은 그 목록을 못 읽었을 때만 쓴다.
PINNED_WORKSPACES = [
    (str(Path.home() / "git-repos/agent_tutor"), "agent-tutor"),
    (str(Path.home() / "git-repos/morif"), "morif"),
    (str(Path.home() / "git-repos/claude-queue"), "클큐"),
    (str(Path.home() / "git-repos/skills"), "skills"),
    (str(Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/shared/docs/moo"), "moo"),
]


# ── 작업 현황판(/taskboard) ─────────────────────────────────
# /taskboard 스킬(tb.py)이 쓰는 보드 파일을 읽는다 — 보드 하나에 파일 하나(~/docs/agent/taskboard/boards/<id>.json).
# 쓰기는 사람이 누른 상태 바꾸기(set_task_status)뿐이고, 그것도 tb.py 를 불러 한다.
# 작업 상태는 담당 세션이 스킬로 바꾸고, 페이지는 폴링마다 요약(/api/taskboards)을 받아 탭 배지·보드 알약·카드 머리의
# 작업 칩을 그린다. 보드 전체(/api/taskboards/<id>)는 작업 현황 탭이 그 보드를 그릴 때만 받는다.
# 파일마다 (mtime_ns, size) 가 그대로면 지난번 읽은 값을 쓴다. 쓰는 도중에 읽어 JSON 이 깨져 있으면 직전에 읽은 값을 쓴다.
# 보드 파일 폴더와 쓰기 창구는 이 레포의 taskboard/tb.py 가 정한다 — 서버는 그 값을 그대로 가져다 쓴다.
TB_CLI = Path(__file__).resolve().parent / "taskboard" / "tb.py"
_tb_spec = importlib.util.spec_from_file_location("tb", TB_CLI)
_tb = importlib.util.module_from_spec(_tb_spec)
_tb_spec.loader.exec_module(_tb)
TASKBOARD_DIR = _tb.BOARDS
# 보드 id 는 파일 이름으로 쓰므로, 이 모양일 때만 받아 보드 폴더 밖 파일을 읽지 못하게 한다.
_BOARD_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
TASK_STATES = ("todo", "wait", "doing", "ask", "check", "done", "canceled")
# 사용자 차례 — 답(ask)이나 확인(check)을 기다리는 작업.
TURN_STATES = ("ask", "check")
_boards: dict[str, tuple[tuple[int, int], dict]] = {}
_boards_lock = threading.Lock()


def read_board(path: Path) -> tuple[tuple[int, int], dict] | None:
    """보드 파일 → (파일 정보, 내용). 파일 정보(mtime·크기)가 그대로면 지난 값, 깨진 JSON 이면 직전 값,
    읽은 적도 없으면 None. 파일 정보는 요약의 rev 로 나가, 페이지가 보드 전체를 다시 받을지 가른다."""
    try:
        st = path.stat()
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    with _boards_lock:
        cached = _boards.get(path.stem)
    if cached and cached[0] == sig:
        return cached
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            raise ValueError("보드 모양이 아님")
    except (OSError, ValueError):
        return cached
    entry = (sig, data)
    with _boards_lock:
        _boards[path.stem] = entry
    return entry


def _owner_id(task: dict) -> str | None:
    owner = task.get("owner")
    return owner.get("session_id") if isinstance(owner, dict) else None


def taskboards() -> dict:
    """보드마다 요약 한 줄 — 파일 판(rev), 상태별 작업 수(counts), 담당 세션 id(owners), 사용자 차례인 작업(turn: 번호·제목·상태·담당).
    turn 은 페이지가 보드 전체를 받지 않고도 카드 머리에 「답 필요 · 11번」 칩을 그리게 한다."""
    out = []
    seen = set()
    for path in sorted(TASKBOARD_DIR.glob("*.json")):
        if not _BOARD_ID.match(path.stem):
            continue
        seen.add(path.stem)
        entry = read_board(path)
        if entry is None:
            continue
        (mtime_ns, size), board = entry
        tasks = [t for t in board.get("tasks") or [] if isinstance(t, dict)]
        counts = dict.fromkeys(TASK_STATES, 0)
        owners: list[str] = []
        for t in tasks:
            if t.get("status") in counts:
                counts[t["status"]] += 1
            sid = _owner_id(t)
            if sid and sid not in owners:
                owners.append(sid)
        out.append(
            {
                "id": path.stem,
                # 보드 파일이 바뀌면 바뀌는 값 — updated_at 은 초 단위라 같은 초에 두 번 쓰면 그대로다.
                "rev": f"{mtime_ns}:{size}",
                "title": board.get("title") or path.stem,
                "updated_at": board.get("updated_at"),
                "order": board.get("order"),
                "counts": counts,
                "owners": owners,
                "turn": [
                    {"id": str(t.get("id")), "title": t.get("title") or "", "status": t["status"], "owner": _owner_id(t)}
                    for t in tasks
                    if t.get("status") in TURN_STATES
                ],
            }
        )
    with _boards_lock:
        for stem in [s for s in _boards if s not in seen]:
            _boards.pop(stem, None)
    return {"boards": out}


def taskboard(board_id: str) -> dict | None:
    """보드 파일 하나를 그대로. 없거나 한 번도 제대로 읽지 못했으면 None."""
    path = TASKBOARD_DIR / f"{board_id}.json"
    entry = read_board(path) if path.is_file() else None
    return entry[1] if entry else None


def set_task_status(board_id: str, task_id: int, status: str) -> None:
    """작업 하나의 상태를 사람이 바꾼다(작업 현황 탭의 「완료 처리」·「취소 처리」·되돌리기). 보드 파일은 tb.py 로만 쓴다 —
    tb.py 가 잠금 파일과 임시 파일 rename 으로 담당 세션의 쓰기와 겹치지 않게 한다.
    CLAUDE_CODE_SESSION_ID 를 지워 세션 밖(사람)으로 부르므로 담당 검사에 걸리지 않고, 담당은 그대로 남는다."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
    r = subprocess.run([sys.executable, "-I", str(TB_CLI), "update", board_id, str(task_id), "--status", status],
                       env=env, capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or f"tb.py 종료 코드 {r.returncode}")


def queue() -> dict:
    agents = orca("agent", "list").get("agents") or []
    terminals = orca("terminal", "list").get("terminals") or []
    handle_of = {f"{t.get('tabId')}:{t.get('leafId')}": t.get("handle") for t in terminals}
    workers = worker_marks()
    regs = live_registrations()
    items = []
    # 워크스페이스마다 작업 중인 세션 수 — 페이지의 워크스페이스 토글이 이 이름들로 서고,
    # 큐에 든 세션이 없는 워크스페이스도 빠지지 않는다.
    working: dict[str, int] = {}
    # 워크스페이스 → 그 워크스페이스의 프로젝트 사이드바 순번과 폴더(repo_index). worktreeId 는 「repo id::경로…」 꼴이다.
    order, repo_paths = repo_index()
    ws_rank: dict[str, int] = {}
    # 워크스페이스 → (순번, 프로젝트 폴더). 한 워크스페이스에 프로젝트가 여럿이면 사이드바에서 앞선 프로젝트.
    ws_repo: dict[str, tuple[int, str]] = {}
    for a in agents:
        if a.get("agent") != "claude" or a.get("kind") != "terminal":
            continue
        ws = a.get("workspace") or "(워크스페이스 없음)"
        working.setdefault(ws, 0)
        repo_id = (a.get("worktreeId") or "").split("::", 1)[0]
        rank = order.get(repo_id, len(order))
        if repo_paths.get(repo_id) and (ws not in ws_repo or rank < ws_repo[ws][0]):
            ws_repo[ws] = (rank, repo_paths[repo_id])
        ws_rank[ws] = min(ws_rank.get(ws, rank), rank)
        if a.get("state") == "working":
            working[ws] += 1
        if a.get("state") not in LISTED_STATES:
            continue
        message, request, has_transcript = a.get("lastAssistantMessage"), None, True
        # working 이거나, Orca 가 마지막 답을 비워 준 세션은 대화 기록을 직접 읽는다.
        if a.get("state") == "working" or not message:
            read_reply, request, has_transcript = working_info(a.get("orcaSessionId"), a.get("updatedAt") or 0)
            message = message or read_reply
            if a.get("state") != "working":
                request = None
        handle = handle_of.get(a.get("paneKey"))
        if handle in workers or a.get("paneKey") in workers:
            continue  # 다른 세션이 띄운 작업용 터미널(worker_marks)
        # waiting — 선택지 질문 창. 화면에서 읽은 질문·선택지(waiting_choice), 못 읽으면 None.
        choice = waiting_choice(a.get("orcaSessionId"), a.get("updatedAt") or 0, handle) if a.get("state") == "waiting" else None
        # 대화 기록이 없는 done 세션 — 화면에 입력줄이 보이면 첫 요청을 기다리는 빈 세션이다(fresh_session).
        fresh = (
            a.get("state") == "done" and not message and not has_transcript
            and fresh_session(a.get("orcaSessionId"), a.get("updatedAt") or 0, handle, a.get("title") or "")
        )
        # 이 세션의 Claude 세션 등록 파일(registration) — 그 sessionId 로 마지막 답의 shortly 요약을 고르고, 작업 현황판의
        # 담당 세션(owner.session_id)과 맞댄다.
        reg = registration(a.get("title") or "", (a.get("worktreeId") or "").split("::", 1)[-1], a.get("paneKey"), regs)
        claude_sid = reg[1].get("sessionId") if reg else None
        summary = summary_of(message, shortly_by_head(claude_sid)) if message and claude_sid else None
        items.append(
            {
                "id": a.get("orcaSessionId"),
                "choice": choice,
                "state": a.get("state"),
                "title": a.get("title") or "(제목 없음)",
                "repo": a.get("repo"),
                # 세션의 작업 폴더 — 터미널 패널의 「새 셸」이 이 폴더에서 연다.
                "cwd": (a.get("worktreeId") or "").split("::", 1)[-1] or None,
                "workspace": ws,
                # working 이면 working_info — 답을 남겼으면 그 글, 정말 일하는 중이면 None.
                "message": message,
                # message 의 shortly 요약(summary_of). 아직 없거나 못 찾으면 None.
                "summary": summary,
                # working 세션에 마지막으로 보낸 요청(working_info). 다른 상태는 None.
                "request": request,
                # 대화 기록이 없는 세션(working_info) — 페이지가 보내기를 막고 맨 앞 카드로 저절로 고르지 않는다.
                # 첫 요청을 기다리는 빈 세션(fresh)은 보낼 수 있으니 여기에 넣지 않는다.
                "noTranscript": not has_transcript and not fresh,
                # 첫 요청 없이 연 빈 세션(fresh_session) — 카드가 「첫 요청을 입력해 주세요」를 띄운다.
                "fresh": fresh,
                # Claude Code 세션 id(등록 파일의 sessionId) — 작업 현황판의 owner.session_id 와 같으면 그 작업의 담당 세션이다.
                "claudeSessionId": claude_sid,
                # 지금 도는 백그라운드 작업(background_tasks) — 세션 카드 제목 옆에 개수와 목록으로 보인다.
                "background": background_tasks(*reg) if reg else [],
                "updatedAt": a.get("updatedAt") or 0,
                "handle": handle,
            }
        )
    items.sort(key=lambda x: x["updatedAt"], reverse=True)
    log_list_changes(items)
    # 고정 워크스페이스는 세션이 없어도 넣는다(PINNED_WORKSPACES).
    worktrees = worktree_names()
    name_of = {w["path"]: w["name"] for w in worktrees}
    rank_of_path = {p: order.get(rid, len(order)) for rid, p in repo_paths.items()}
    for path, fallback in PINNED_WORKSPACES:
        ws = name_of.get(path, fallback)
        rank = rank_of_path.get(path, len(order))
        working.setdefault(ws, 0)
        ws_rank.setdefault(ws, rank)
        ws_repo.setdefault(ws, (rank, path))
    # 사이드바 프로젝트 순서, 같은 프로젝트 안에서는 이름 순. repoPath 는 그 워크스페이스의 Orca 프로젝트 폴더(없으면 None).
    workspaces = [
        {"name": ws, "working": n, "repoPath": ws_repo.get(ws, (0, None))[1]}
        for ws, n in sorted(working.items(), key=lambda kv: (ws_rank[kv[0]], kv[0]))
    ]
    return {"items": items, "workspaces": workspaces, "worktrees": worktrees}


# ── Claude·Codex 사용률 ─────────────────────────────────────
# Orca 상태 줄이 보여 주는 값과 같다. Orca 가 읽어 둔 값을 orca account list 가 rateLimits 로 함께 준다.
USAGE_TTL_S = 10
USAGE_WINDOWS = ("session", "weekly", "fableWeekly", "monthly")
_usage_cache: tuple[float, dict] | None = None
_usage_lock = threading.Lock()


def usage() -> dict:
    """{providers: [{provider, plan, status, updatedAt, windows: [{key, usedPercent, resetsAt}]}]} — 시각은 ms.

    orca account list 에는 계정 이메일도 들어 있어, 페이지가 쓰는 칸만 골라 준다."""
    global _usage_cache
    with _usage_lock:
        if _usage_cache and time.monotonic() - _usage_cache[0] < USAGE_TTL_S:
            return _usage_cache[1]
        limits = orca("account", "list").get("rateLimits") or {}
        providers = []
        for name in ("claude", "codex"):
            r = limits.get(name) or {}
            providers.append({
                "provider": name,
                "plan": r.get("planType"),
                "status": r.get("status") or "unavailable",
                "updatedAt": r.get("updatedAt") or None,
                "windows": [
                    {"key": k, "usedPercent": r[k]["usedPercent"], "resetsAt": r[k].get("resetsAt")}
                    for k in USAGE_WINDOWS if r.get(k) and r[k].get("usedPercent") is not None
                ],
            })
        out = {"providers": providers}
        _usage_cache = (time.monotonic(), out)
        return out


# ── Codex 사이드챗 ─────────────────────────────────────────
# 서버가 `codex app-server`(Codex 의 JSON-RPC 서버, 표준 입출력) 하나를 띄워 두고 사이드챗 대화를 맡긴다.
# 지금 대화 id 는 서버가 쥐고 SIDE_STATE_FILE 에 적어 둔다 — 서버를 다시 켜면 thread/resume 으로 잇는다.
# 대화 내용은 서버 메모리(entries)에 두고, 페이지는 /api/sidechat 으로 읽는다. 프로세스는 처음 쓸 때 띄운다.
SIDE_CWD = str(Path.home())  # Codex 가 일하는 폴더 — 파일을 찾을 때 여기서 시작한다
CODEX_BIN = shutil.which("codex") or "/opt/homebrew/bin/codex"
SIDE_STATE_FILE = Path.home() / ".cache" / "queueing" / "sidechat.json"
SIDE_RPC_TIMEOUT_S = 30
# 묻고 답하는 용도라 읽기만 허락하고, 사람에게 확인을 구하지 않는다(확인 창을 그릴 곳이 없다).
# developerInstructions 는 Codex 기본 지침과 ~/.codex/AGENTS.md 에 더해 들어간다.
SIDE_INSTRUCTIONS = "항상 한국어로 답한다. 사용자가 영어로 묻거나 영어 글을 붙여 넣어도 한국어로 답한다. 작업 중간에 알리는 말도 한국어로 쓴다. 코드·명령·고유명사·인용문은 원문 그대로 둔다."
SIDE_THREAD_OPTS = {
    "cwd": SIDE_CWD, "approvalPolicy": "never", "sandbox": "read-only", "developerInstructions": SIDE_INSTRUCTIONS,
}


class CodexSide:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.start_lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.next_id = 0
        self.waiting: dict[int, dict] = {}  # 요청 id → {"ev": Event, "msg": 응답}
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.status = "stopped"  # stopped · starting · idle · working · error
        self.error: str | None = None
        self.entries: list[dict] = []  # [{role: user|assistant, text}]
        self.partial: dict[str, str] = {}  # 만들어지는 중인 답(itemId → 지금까지 온 글)
        self.model: str | None = None

    # ── 프로세스·JSON-RPC ──
    def _ensure(self) -> None:
        # start_lock — 동시에 온 요청이 프로세스를 둘 띄우지 않게, 띄우고 initialize 를 마칠 때까지 다른 요청을 기다리게 한다.
        with self.start_lock:
            if self.proc and self.proc.poll() is None:
                return
            self._start()

    def _start(self) -> None:
        with self.lock:
            self.status, self.error = "starting", None
            # Orca 터미널에서 띄운 서버면 ORCA_* 환경 변수가 남아 있다. 그대로 넘기면 Codex 의 Orca 훅이
            # 이 프로세스를 그 터미널의 에이전트로 보고한다.
            env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
            self.proc = subprocess.Popen(
                [CODEX_BIN, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1, cwd=SIDE_CWD, env=env,
            )
            threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        self._call("initialize", {"clientInfo": {"name": "claude-queue", "version": "1"}})
        self._write({"jsonrpc": "2.0", "method": "initialized"})
        saved = None
        try:
            saved = json.loads(SIDE_STATE_FILE.read_text()).get("threadId")
        except (OSError, ValueError):
            pass
        with self.lock:
            self.status = "idle"
        if saved:
            try:
                self._resume(saved)
            except Exception as e:  # noqa: BLE001 — 지난 대화를 못 이으면 새 대화로 시작한다
                log("sidechat_resume_error", thread=saved, error=snip(e))
                self._forget()

    def _write(self, msg: dict) -> None:
        with self.lock:
            assert self.proc and self.proc.stdin
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def _call(self, method: str, params: dict) -> dict:
        with self.lock:
            self.next_id += 1
            rid = self.next_id
            slot = {"ev": threading.Event(), "msg": None}
            self.waiting[rid] = slot
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if not slot["ev"].wait(SIDE_RPC_TIMEOUT_S):
            self.waiting.pop(rid, None)
            raise TimeoutError(f"Codex 가 {method} 에 답하지 않습니다")
        msg = slot["msg"] or {}
        if "error" in msg:
            raise RuntimeError((msg["error"] or {}).get("message") or f"{method} 실패")
        return msg.get("result") or {}

    def _read(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:  # type: ignore[union-attr]
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "id" in msg and "method" not in msg:
                slot = self.waiting.pop(msg["id"], None)
                if slot:
                    slot["msg"] = msg
                    slot["ev"].set()
            elif "id" in msg:
                # Codex 가 묻는 요청(권한 확인 등) — 답할 화면이 없어 거절한다. approvalPolicy=never 라 오지 않아야 한다.
                log("sidechat_server_request", method=msg.get("method"))
                self._write({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "클큐 사이드챗은 이 요청을 받지 않습니다"}})
            else:
                self._event(msg.get("method") or "", msg.get("params") or {})
        with self.lock:
            if self.proc is proc:
                self.status, self.error, self.turn_id, self.partial = "error", "Codex 프로세스가 끝났습니다 — 다음 질문 때 다시 띄웁니다", None, {}
        for slot in list(self.waiting.values()):
            slot["ev"].set()
        self.waiting.clear()

    def _event(self, method: str, p: dict) -> None:
        if p.get("threadId") and p.get("threadId") != self.thread_id:
            return
        with self.lock:
            if method == "turn/started":
                self.turn_id, self.status = (p.get("turn") or {}).get("id"), "working"
            elif method == "item/agentMessage/delta":
                self.partial[p.get("itemId") or ""] = self.partial.get(p.get("itemId") or "", "") + (p.get("delta") or "")
            elif method == "item/completed":
                item = p.get("item") or {}
                if item.get("type") == "agentMessage":
                    self.partial.pop(item.get("id") or "", None)
                    if (item.get("text") or "").strip():
                        self.entries.append({"role": "assistant", "text": item["text"]})
            elif method == "turn/completed":
                turn = p.get("turn") or {}
                self.turn_id, self.status, self.partial = None, "idle", {}
                if turn.get("status") == "failed":
                    self.error = ((turn.get("error") or {}).get("message")) or "답을 만들지 못했습니다"
                log("sidechat_turn_done", thread=(self.thread_id or "")[:8], status=turn.get("status"))

    # ── 대화 ──
    def _remember(self) -> None:
        SIDE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        SIDE_STATE_FILE.write_text(json.dumps({"threadId": self.thread_id}))

    def _forget(self) -> None:
        with self.lock:
            self.thread_id, self.turn_id, self.entries, self.partial, self.error = None, None, [], {}, None
            if self.status == "working":
                self.status = "idle"
        SIDE_STATE_FILE.unlink(missing_ok=True)

    def _resume(self, thread_id: str) -> None:
        out = self._call("thread/resume", {"threadId": thread_id, **SIDE_THREAD_OPTS})
        thread = out.get("thread") or {}
        entries = []
        for turn in thread.get("turns") or []:
            for item in turn.get("items") or []:
                if item.get("type") == "userMessage":
                    text = "".join(c.get("text", "") for c in item.get("content") or [] if c.get("type") == "text")
                    if text.strip():
                        entries.append({"role": "user", "text": text})
                elif item.get("type") == "agentMessage" and (item.get("text") or "").strip():
                    entries.append({"role": "assistant", "text": item["text"]})
        with self.lock:
            self.thread_id, self.entries, self.model = thread.get("id") or thread_id, entries, out.get("model")

    def snapshot(self) -> dict:
        self._ensure()
        with self.lock:
            return {
                "threadId": self.thread_id, "status": self.status, "error": self.error, "model": self.model,
                "entries": list(self.entries), "partial": "\n\n".join(t for t in self.partial.values() if t),
            }

    def send(self, text: str) -> None:
        self._ensure()
        with self.lock:
            if self.status == "working":
                raise ValueError("답을 만드는 중입니다 — 끝난 뒤 보내거나 Esc 로 멈추세요")
        if not self.thread_id:
            out = self._call("thread/start", SIDE_THREAD_OPTS)
            with self.lock:
                self.thread_id, self.model = (out.get("thread") or {}).get("id"), out.get("model")
            self._remember()
        with self.lock:
            self.entries.append({"role": "user", "text": text})
            self.status, self.error = "working", None
        try:
            out = self._call("turn/start", {"threadId": self.thread_id, "input": [{"type": "text", "text": text}]})
        except Exception:
            with self.lock:
                self.status = "idle"
            raise
        with self.lock:
            # turn/started 가 먼저 와서 끝났을 수도 있다 — 아직 working 일 때만 turn id 를 채운다.
            if self.status == "working":
                self.turn_id = self.turn_id or (out.get("turn") or {}).get("id")

    def interrupt(self) -> None:
        with self.lock:
            tid, turn = self.thread_id, self.turn_id
        if tid and turn:
            self._call("turn/interrupt", {"threadId": tid, "turnId": turn})

    def reset(self) -> None:
        try:
            self.interrupt()
        except Exception as e:  # noqa: BLE001
            log("sidechat_interrupt_error", error=snip(e))
        self._forget()


side_chat = CodexSide()


# ── 터미널 ─────────────────────────────────────────────────────
# 페이지 오른쪽 「터미널」 탭의 셸. pty 로 띄운 셸 하나가 Shell 하나다. 읽는 스레드가 출력을 buf 에 쌓고,
# /api/term/stream 이 새 출력이 생길 때마다 그만큼 페이지로 보낸다. 페이지를 새로고침해도 셸은 살아 있고, 페이지는
# /api/term/list 로 셸들을 다시 찾아 buf 에 남은 출력부터 다시 그린다.
# 서버가 꺼지면 pty 의 서버 쪽 끝이 닫혀 셸이 SIGHUP 을 받고 끝난다.
TERM_BUFFER_BYTES = 512 * 1024  # 셸마다 남겨 두는 최근 출력 — 새로고침 뒤 다시 그릴 분량
TERM_MAX_SHELLS = 8
TERM_STREAM_WAIT_S = 15  # 출력이 없을 때 빈 응답을 보내기까지 기다리는 시간
TERM_GATHER_S = 0.003  # 출력이 이만큼 끊기면 보낸다 — 화면을 통째로 그리는 출력을 잘게 나눠 보내지 않는다
TERM_GATHER_MAX_S = 0.03  # 출력이 끊이지 않아도 이만큼 모으면 보낸다
VENDOR_DIR = Path(__file__).with_name("vendor")
VENDOR_TYPES = {
    "marked.min.js": "text/javascript; charset=utf-8",
    "purify.min.js": "text/javascript; charset=utf-8",
    "xterm.js": "text/javascript; charset=utf-8",
    "addon-fit.js": "text/javascript; charset=utf-8",
    "xterm.css": "text/css; charset=utf-8",
}


class Shell:
    def __init__(self, cwd: str, cols: int, rows: int):
        self.id = secrets.token_hex(6)
        self.cwd = cwd
        self.buf = bytearray()
        self.start = 0  # buf[0] 이 셸 출력 전체에서 몇 번째 바이트인지
        self.alive = True
        self.exit_code: int | None = None
        self.cols, self.rows = cols, rows  # 마지막으로 맞춘 창 크기 — 새로고침한 페이지가 이 폭으로 출력을 다시 그린다
        self.cond = threading.Condition()
        shell = os.environ.get("SHELL") or "/bin/zsh"
        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
        env["CLAUDE_QUEUE_TERM"] = "1"  # ~/.zshrc 가 이 값을 보고 좁은 폭에 맞는 짧은 프롬프트를 쓴다
        env.setdefault("LANG", "en_US.UTF-8")
        env.pop("PYTHONSAFEPATH", None)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # 자식 — 폴더를 옮기고 로그인 셸로 바뀐다
            try:
                os.chdir(cwd)
                os.execvpe(shell, [shell, "-l"], env)
            finally:
                os._exit(127)
        self.resize(cols, rows)
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def end(self) -> int:
        return self.start + len(self.buf)

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                data = b""
            with self.cond:
                if not data:
                    break
                self.buf += data
                if len(self.buf) > TERM_BUFFER_BYTES:
                    cut = len(self.buf) - TERM_BUFFER_BYTES
                    del self.buf[:cut]
                    self.start += cut
                self.cond.notify_all()
        try:
            _, status = os.waitpid(self.pid, 0)
            code = os.waitstatus_to_exitcode(status)
        except ChildProcessError:
            code = None
        try:
            os.close(self.fd)
        except OSError:
            pass
        with self.cond:
            self.alive = False
            self.exit_code = code
            self.cond.notify_all()
        log("term_exit", term=self.id, code=code)

    def write(self, data: str) -> None:
        if self.alive:
            os.write(self.fd, data.encode())

    def resize(self, cols: int, rows: int) -> None:
        if self.alive:
            self.cols, self.rows = cols, rows
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def kill(self) -> None:
        if self.alive:
            try:
                os.killpg(self.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass

    def info(self) -> dict:
        return {"id": self.id, "cwd": self.cwd, "alive": self.alive, "exitCode": self.exit_code,
                "cols": self.cols, "rows": self.rows}


_shells: dict[str, Shell] = {}
_shells_lock = threading.Lock()


def term_size(body: dict) -> tuple[int, int]:
    cols, rows = int(body.get("cols") or 80), int(body.get("rows") or 24)
    if not (2 <= cols <= 1000 and 2 <= rows <= 500):
        raise ValueError("창 크기가 이상합니다")
    return cols, rows


def term_open(cwd: str, cols: int, rows: int) -> Shell:
    path = Path(cwd).expanduser() if cwd else Path.home()
    if not path.is_absolute() or not path.is_dir():
        path = Path.home()
    with _shells_lock:
        if sum(sh.alive for sh in _shells.values()) >= TERM_MAX_SHELLS:
            raise ValueError(f"셸은 {TERM_MAX_SHELLS}개까지 엽니다 — 안 쓰는 셸의 탭을 닫으세요")
        sh = Shell(str(path), cols, rows)
        _shells[sh.id] = sh
    return sh


def term_get(term_id: str) -> Shell:
    sh = _shells.get(term_id)
    if not sh:
        raise LookupError("없는 셸입니다")
    return sh


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 요청마다 찍지 않는다(폴링이 잦다)
        pass

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        return self.headers.get("Host") in {f"{HOST}:{PORT}", f"localhost:{PORT}"}

    def _authed(self) -> bool:
        return self._host_ok() and secrets.compare_digest(self.headers.get("X-Queue-Token", ""), TOKEN)

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "host"})
        if self.path in ("/", "/index.html"):
            html = INDEX.read_text(encoding="utf-8").replace("__QUEUE_TOKEN__", TOKEN)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if self.path.startswith("/vendor/"):
            # 페이지가 쓰는 라이브러리 — 레포 안 vendor/ 에 받아 둔 파일만 내준다(밖에서 받은 스크립트가 토큰을 읽지 못하게).
            name = self.path.removeprefix("/vendor/")
            if name not in VENDOR_TYPES:
                return self._json(404, {"error": "not found"})
            return self._send(200, (VENDOR_DIR / name).read_bytes(), VENDOR_TYPES[name])
        if self.path == "/api/term/list" or self.path.startswith("/api/term/stream?"):
            if not self._authed():
                return self._json(403, {"error": "token"})
            if self.path == "/api/term/list":
                return self._json(200, {"shells": [sh.info() for sh in list(_shells.values())]})
            q = parse_qs(urlsplit(self.path).query)
            sh = _shells.get((q.get("id") or [""])[0])
            if not sh:
                return self._json(404, {"error": "없는 셸입니다"})
            return self._term_stream(sh, int((q.get("from") or ["0"])[0] or 0))
        if self.path.startswith("/api/history?"):
            if not self._authed():
                return self._json(403, {"error": "token"})
            sid = (parse_qs(urlsplit(self.path).query).get("id") or [""])[0]
            if not _SESSION_ID.match(sid):
                return self._json(400, {"error": "id"})
            try:
                out = history(sid)
                log("history", id=sid[:8], source=out["source"], count=len(out["entries"]))
                return self._json(200, out)
            except Exception as e:  # noqa: BLE001
                log("history_error", id=sid[:8], error=snip(e))
                return self._json(502, {"error": str(e)})
        if self.path in ("/api/repos", "/api/resumable"):
            if not self._authed():
                return self._json(403, {"error": "token"})
            try:
                return self._json(200, {"repos": repos()} if self.path == "/api/repos" else resumable())
            except Exception as e:  # noqa: BLE001
                log(f"{self.path.removeprefix('/api/')}_error", error=snip(e))
                return self._json(502, {"error": str(e)})
        if self.path == "/api/sidechat":
            if not self._authed():
                return self._json(403, {"error": "token"})
            try:
                return self._json(200, side_chat.snapshot())
            except Exception as e:  # noqa: BLE001 — codex 가 없거나 app-server 가 뜨지 않음
                log("sidechat_error", error=snip(e))
                return self._json(502, {"error": f"Codex 를 띄우지 못함: {e}"})
        if self.path == "/api/usage":
            if not self._authed():
                return self._json(403, {"error": "token"})
            try:
                return self._json(200, usage())
            except Exception as e:  # noqa: BLE001 — Orca 가 꺼져 있거나 CLI 가 실패
                log("usage_error", error=snip(e))
                return self._json(502, {"error": str(e)})
        if self.path == "/api/queue":
            if not self._authed():
                return self._json(403, {"error": "token"})
            try:
                return self._json(200, queue())
            except Exception as e:  # noqa: BLE001 — Orca 가 꺼져 있거나 CLI 가 실패
                log("queue_error", error=snip(e))
                return self._json(502, {"error": str(e)})
        if self.path == "/api/taskboards" or self.path.startswith("/api/taskboards/"):
            # 작업 현황판 — 보드 요약 목록(taskboards), 또는 보드 하나 전체(taskboard). 읽기만 한다.
            if not self._authed():
                return self._json(403, {"error": "token"})
            board_id = self.path.removeprefix("/api/taskboards").removeprefix("/")
            if board_id and not _BOARD_ID.match(board_id):
                return self._json(400, {"error": "id"})
            try:
                if not board_id:
                    return self._json(200, taskboards())
                board = taskboard(board_id)
                if board is None:
                    return self._json(404, {"error": "없는 보드입니다"})
                return self._json(200, board)
            except Exception as e:  # noqa: BLE001
                log("taskboards_error", board=board_id, error=snip(e))
                return self._json(502, {"error": str(e)})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._json(403, {"error": "token"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return self._json(413, {"error": "요청이 너무 큽니다(30MB 초과)"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "json"})
        if self.path == "/api/log":
            # 페이지 사건 — 이름과 값 몇 개만 받아 그대로 적는다.
            event = str(body.pop("event", "") or "")[:40]
            if not event:
                return self._json(400, {"error": "event"})
            fields = {str(k)[:30]: (snip(v) if isinstance(v, str) else v) for k, v in list(body.items())[:12]}
            log(event, src="page", **fields)
            return self._json(200, {"ok": True})
        if self.path == "/api/taskboards/status":
            # 작업 현황 탭에서 사람이 작업 상태를 바꾼다(완료 처리·취소 처리·되돌리기). 다른 칸은 고치지 않는다.
            board_id, status = str(body.get("board") or ""), str(body.get("status") or "")
            try:
                task_id = int(body.get("task"))
            except (TypeError, ValueError):
                return self._json(400, {"error": "task"})
            if not _BOARD_ID.match(board_id) or status not in TASK_STATES:
                return self._json(400, {"error": "board·status"})
            try:
                set_task_status(board_id, task_id, status)
            except Exception as e:
                log("task_status_error", board=board_id, task=task_id, status=status, error=snip(e))
                return self._json(500, {"error": str(e)})
            log("task_status", board=board_id, task=task_id, status=status)
            return self._json(200, {"ok": True})
        if self.path == "/api/open":
            return self._open(str(body.get("url") or ""))
        if self.path == "/api/upload":
            try:
                path = save_upload(str(body.get("data") or ""))
            except ValueError as e:
                log("upload_refused", error=snip(e))
                return self._json(400, {"error": str(e)})
            log("upload", path=path)
            return self._json(200, {"path": path})
        if self.path in ("/api/sidechat/send", "/api/sidechat/interrupt", "/api/sidechat/reset"):
            action = self.path.rsplit("/", 1)[1]
            try:
                if action == "send":
                    text = str(body.get("text") or "").strip()
                    if not text:
                        return self._json(400, {"error": "빈 질문"})
                    side_chat.send(text)
                    log("sidechat_send", text=snip(text))
                elif action == "interrupt":
                    side_chat.interrupt()
                    log("sidechat_interrupt")
                else:
                    side_chat.reset()
                    log("sidechat_reset")
                return self._json(200, {"ok": True})
            except ValueError as e:
                return self._json(409, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                log(f"sidechat_{action}_error", error=snip(e))
                return self._json(502, {"error": str(e)})
        if self.path.startswith("/api/term/"):
            return self._term_post(self.path.removeprefix("/api/term/"), body)
        if self.path in ("/api/launch", "/api/resume"):
            started = time.monotonic()
            try:
                if self.path == "/api/launch":
                    repo_path = str(body.get("repoPath") or "")
                    prompt = str(body.get("prompt") or "").strip()
                    images = [str(x) for x in (body.get("images") or [])][:10]
                    out = launch(repo_path, prompt, images)
                    log("launch", repo=repo_path, prompt=snip(prompt), images=len(images), ms=round((time.monotonic() - started) * 1000))
                else:
                    sid = str(body.get("sessionId") or "")
                    out = resume(sid)
                    log("resume", session=sid[:8], ms=round((time.monotonic() - started) * 1000))
                return self._json(200, out)
            except ValueError as e:
                log(f"{self.path.removeprefix('/api/')}_refused", error=snip(e))
                return self._json(409, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                log(f"{self.path.removeprefix('/api/')}_error", error=snip(e))
                return self._json(502, {"error": str(e)})
        handle = str(body.get("handle") or "")
        if not handle.startswith("term_"):
            return self._json(400, {"error": "handle"})
        action = self.path.removeprefix("/api/")
        # 페이지가 실어 보낸 세션 id·제목 — 로그에서 어느 세션의 요청인지 보이게.
        who = {"id": str(body.get("id") or "")[:8], "title": str(body.get("title") or "")}
        started = time.monotonic()
        try:
            if self.path == "/api/send":
                text = str(body.get("text") or "").strip()
                images = [str(x) for x in (body.get("images") or [])][:10]
                if not text and not images:
                    return self._json(400, {"error": "빈 답"})
                # ⌃Enter — 만들던 답을 Esc 로 먼저 멈춘다. 바로 이어 글을 치면 Claude Code 가 Esc 와 첫 글자를 ⌥+글자로
                # 읽을 수 있어 INTERRUPT_SETTLE_S 만큼 쉬고 친다.
                if body.get("interrupt"):
                    orca("terminal", "send", "--terminal", handle, "--text", KEY_ESC)
                    time.sleep(INTERRUPT_SETTLE_S)
                attach_images(handle, images)
                if text:
                    out = orca("terminal", "send", "--terminal", handle, "--text", text, "--enter")
                else:
                    out = orca("terminal", "send", "--terminal", handle, "--text", KEY_ENTER)
                log("send", **who, text=snip(text), images=len(images), interrupt=bool(body.get("interrupt")), ms=round((time.monotonic() - started) * 1000))
                return self._json(200, out)
            if self.path == "/api/rename":
                # 세션 이름 바꾸기 — Claude Code 의 /rename 명령을 터미널에 친다. Orca 목록의 제목이 이 이름을 따른다.
                name = str(body.get("name") or "").strip()
                if not name:
                    return self._json(400, {"error": "빈 이름"})
                if "\n" in name or "\r" in name or len(name) > RENAME_MAX:
                    return self._json(400, {"error": f"이름은 한 줄, {RENAME_MAX}자까지입니다"})
                out = orca("terminal", "send", "--terminal", handle, "--text", f"/rename {name}", "--enter")
                log("rename", **who, name=snip(name), ms=round((time.monotonic() - started) * 1000))
                return self._json(200, out)
            if self.path == "/api/interrupt":
                # 답 멈추기 — 터미널에 Esc 하나를 보낸다. Claude Code 가 만들던 답을 멈춘다.
                out = orca("terminal", "send", "--terminal", handle, "--text", KEY_ESC)
                log("interrupt", **who, ms=round((time.monotonic() - started) * 1000))
                return self._json(200, out)
            if self.path == "/api/close":
                out = orca("terminal", "close", "--terminal", handle)
                log("close", **who, ms=round((time.monotonic() - started) * 1000))
                return self._json(200, out)
            if self.path == "/api/choose":
                text = str(body.get("text") or "").strip()
                out = choose(handle, int(body.get("n") or 0), str(body.get("question") or ""), text)
                log("choose", **who, n=out["chosen"], label=snip(out["label"]), text=snip(text),
                    ms=round((time.monotonic() - started) * 1000))
                return self._json(200, out)
        except ValueError as e:
            log(f"{action}_refused", **who, error=snip(e))
            return self._json(409, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log(f"{action}_error", **who, error=snip(e))
            return self._json(502, {"error": str(e)})
        self._json(404, {"error": "not found"})

    def _term_stream(self, sh: Shell, pos: int) -> None:
        """셸 출력을 pos 번째 바이트부터 지금까지 쌓인 만큼 보내고 응답을 끝낸다. 새 출력이 없으면 생길 때까지 기다린다.

        응답을 열어 둔 채 흘려보내지 않는다 — Safari(WebKit)는 응답이 이어지는 동안 마지막 조각을 다음 출력이 올 때까지
        페이지에 넘기지 않아, 화면 끝부분이 그려지지 않았다. 페이지는 받은 자리부터 곧바로 다시 요청한다.
        pos 가 이미 buf 에서 밀려난 자리면 남은 첫 바이트부터 보내고, 실제로 시작한 자리를 X-Term-From 에 적는다.
        """
        with sh.cond:
            pos = min(max(pos, sh.start), sh.end)
            end = sh.end  # 요청한 순간 이미 쌓여 있던 출력의 끝. 페이지가 처음 붙을 때 여기까지를 다시 그리는 출력으로 본다
            if pos >= end and sh.alive:
                sh.cond.wait_for(lambda: sh.end > pos or not sh.alive, TERM_STREAM_WAIT_S)
                deadline = time.monotonic() + TERM_GATHER_MAX_S
                while sh.alive and time.monotonic() < deadline:
                    seen = sh.end
                    if seen == pos or not sh.cond.wait_for(lambda: sh.end > seen or not sh.alive, TERM_GATHER_S):
                        break
            pos = max(pos, sh.start)
            chunk = bytes(sh.buf[pos - sh.start:])
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Term-From", str(pos))
        self.send_header("X-Term-End", str(end))
        self.end_headers()
        try:
            self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _term_post(self, action: str, body: dict) -> None:
        """터미널 패널의 요청 — open(셸 열기) · input(키 입력) · resize(창 크기) · close(셸 끝내기·지우기)."""
        try:
            if action == "open":
                cols, rows = term_size(body)
                sh = term_open(str(body.get("cwd") or ""), cols, rows)
                log("term_open", term=sh.id, cwd=sh.cwd, pid=sh.pid)
                return self._json(200, sh.info())
            sh = term_get(str(body.get("id") or ""))
            if action == "input":
                # 키 입력은 로그에 남기지 않는다 — 비밀번호를 칠 수 있다.
                sh.write(str(body.get("data") or ""))
                return self._json(200, {"ok": True})
            if action == "resize":
                sh.resize(*term_size(body))
                return self._json(200, {"ok": True})
            if action == "close":
                # 살아 있으면 끝내고, 목록에서 지운다. 끝난 셸이면 목록에서만 지운다.
                was_alive = sh.alive
                sh.kill()
                with _shells_lock:
                    _shells.pop(sh.id, None)
                log("term_close", term=sh.id, alive=was_alive)
                return self._json(200, {"ok": True})
        except LookupError as e:
            return self._json(404, {"error": str(e)})
        except ValueError as e:
            return self._json(409, {"error": str(e)})
        except OSError as e:
            log(f"term_{action}_error", error=snip(e))
            return self._json(502, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    def _open(self, url: str) -> None:
        """답 속 file:// 링크를 macOS open 으로 연다 — 브라우저는 http 페이지에서 file:// 로 넘어가지 않는다.

        실행되는 파일(.app · .command 등)은 열지 않는다 — 답 글에 든 링크 한 번 누름으로 프로그램이 돌면 안 된다.
        """
        if not url.startswith("file://"):
            return self._json(400, {"error": "file:// 링크만 엽니다"})
        path = Path(unquote(urlsplit(url).path))
        if not path.is_absolute() or not path.exists():
            return self._json(404, {"error": f"없는 경로: {path}"})
        if any(part.lower().endswith(NO_OPEN_SUFFIXES) for part in path.parts):
            return self._json(400, {"error": f"실행되는 파일은 열지 않습니다: {path.name}"})
        subprocess.run(["open", str(path)], check=False, timeout=CLI_TIMEOUT_S)
        log("open_file", path=str(path))
        self._json(200, {"opened": str(path)})


if __name__ == "__main__":
    print(f"클큐: http://{HOST}:{PORT}", flush=True)
    print(f"로그: {LOG_DIR}/queueing-{time.strftime('%Y-%m-%d')}.jsonl", flush=True)
    log("server_start", port=PORT, pid=os.getpid())
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
