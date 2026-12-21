#!/usr/bin/env python3
"""taskboard 보드(JSON)를 읽고 쓰는 유일한 창구.

보드 하나 = 파일 하나: ~/docs/agent/taskboard/boards/<board_id>.json
화면(HTML)은 render 가 만든다: ~/docs/agent/taskboard/html/<board_id>.html
여러 Claude Code 세션이 동시에 쓰므로, 쓰기는 보드마다 fcntl 잠금을 잡고
임시 파일에 쓴 뒤 os.replace 로 바꿔 넣는다(읽는 쪽은 반쯤 쓴 파일을 보지 않는다).

하위 명령:
  new    <board_id> --title T [--order 줄]...
  add    <board_id> --title T --request R [--depends-on ID]... [--id ID] [--status S]
  update <board_id> <task_id> [--status S] [--result 줄]... [--reset-result]
         [--user-todo 글] [--link "이름|주소"]... [--commit 해시]...
         [--title T] [--request R] [--depends-on ID]... [--claim] [--force]
         [--owner-session SID --owner-label L --owner-cwd 폴더]   (담당을 그 세션으로 바꾼다 — 클큐의 「담당 세션 바꾸기」)
  meta   <board_id> [--title T] [--order 줄]...
  list   [board_id] [--mine]
  render <board_id> [--out 경로]
  whoami

환경 변수 TASKBOARD_HOME 으로 저장 폴더(기본 ~/docs/agent/taskboard)를 바꿀 수 있다(시험용).
"""
import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
import sys
import tempfile
from pathlib import Path

SCHEMA = 1
STATUSES = ["todo", "doing", "wait", "ask", "check", "done", "canceled"]
STATUS_LABEL = {"todo": "대기", "doing": "진행 중", "wait": "앞 작업 기다림",
                "ask": "답 필요", "check": "확인 필요", "done": "완료", "canceled": "취소"}
HOME = Path(os.environ.get("TASKBOARD_HOME") or Path.home() / "docs" / "agent" / "taskboard")
BOARDS = HOME / "boards"
HTML = HOME / "html"
LOCKS = HOME / "locks"
TEMPLATE = Path(__file__).resolve().parent / "template.html"
BOARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def die(msg, code=2):
    print(f"tb: {msg}", file=sys.stderr)
    sys.exit(code)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# ── 세션 ────────────────────────────────────────────────────────────
def current_session():
    """지금 이 명령을 부른 Claude Code 세션. 세션 밖(사람 터미널)이면 session_id 가 None.

    session_id: Claude Code 가 Bash 도구 환경에 넣는 CLAUDE_CODE_SESSION_ID.
    label: ~/.claude/sessions/<CLAUDE_PID>.json 의 name(세션 이름) → 없으면 작업 디렉터리 이름.
    """
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    cwd = os.getcwd()
    label = None
    pid = os.environ.get("CLAUDE_PID")
    if pid:
        with contextlib.suppress(Exception):
            info = json.loads((Path.home() / ".claude" / "sessions" / f"{pid}.json").read_text())
            if info.get("sessionId") == sid:
                label = info.get("name") or None
                cwd = info.get("cwd") or cwd
    return {"session_id": sid, "label": label or Path(cwd).name, "cwd": cwd}


# ── 저장 ────────────────────────────────────────────────────────────
def board_path(bid):
    if not BOARD_ID_RE.match(bid):
        die(f"board_id 는 영문 소문자·숫자·하이픈만 쓴다: {bid!r}")
    return BOARDS / f"{bid}.json"


@contextlib.contextmanager
def locked(bid):
    LOCKS.mkdir(parents=True, exist_ok=True)
    with open(LOCKS / f"{bid}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def load(bid):
    p = board_path(bid)
    if not p.exists():
        die(f"보드가 없다: {p} (먼저 `tb.py new {bid} --title …`)")
    return json.loads(p.read_text(encoding="utf-8"))


def save(board):
    board["updated_at"] = now_iso()
    atomic_write(board_path(board["id"]), json.dumps(board, ensure_ascii=False, indent=1) + "\n")


def find_task(board, tid):
    for t in board["tasks"]:
        if t["id"] == tid:
            return t
    die(f"{board['id']} 보드에 작업 {tid!r} 가 없다")


def check_deps(board, deps, self_id=None):
    ids = {t["id"] for t in board["tasks"]}
    for d in deps:
        if d not in ids or d == self_id:
            die(f"depends_on 의 {d!r} 는 이 보드의 다른 작업 id 가 아니다")


def check_status(s):
    if s not in STATUSES:
        die(f"status 는 {'|'.join(STATUSES)} 중 하나다: {s!r}")


def parse_link(s):
    if "|" not in s:
        die(f'--link 는 "이름|주소" 형식이다: {s!r}')
    label, href = s.split("|", 1)
    return {"label": label.strip(), "href": href.strip(), "kind": "doc"}


# ── 화면 ────────────────────────────────────────────────────────────
def render(bid, out=None):
    """보드 JSON 을 템플릿에 넣어 독립 HTML 을 쓴다. 부르는 쪽이 그 보드의 잠금을 쥐고 있어야 한다
    (잠금 밖에서 그리면 늦게 끝난 render 가 옛 데이터로 새 화면을 덮을 수 있다)."""
    board = load(bid)
    tpl = TEMPLATE.read_text(encoding="utf-8")
    data = json.dumps(board, ensure_ascii=False, indent=1).replace("</", "<\\/").replace("<!--", "<\\!--")
    marker = '<script id="board" type="application/json"></script>'
    if marker not in tpl:
        die(f"템플릿에 {marker} 자리가 없다: {TEMPLATE}")
    html = tpl.replace(marker, f'<script id="board" type="application/json">\n{data}\n</script>', 1)
    out = Path(out).expanduser() if out else HTML / f"{bid}.html"
    atomic_write(out, html)
    return out


# ── 하위 명령 ───────────────────────────────────────────────────────
def cmd_new(a):
    p = board_path(a.board)
    with locked(a.board):
        if p.exists():
            die(f"이미 있는 보드다: {p}")
        t = now_iso()
        board = {"schema": SCHEMA, "id": a.board, "title": a.title, "created_at": t, "updated_at": t,
                 "order": "\n".join(a.order) if a.order else None, "tasks": []}
        save(board)
        render(a.board)
    print(f"보드 {a.board} 를 만들었다 — 클큐의 「작업 현황」 탭에 보인다")


def cmd_add(a):
    me = current_session()
    owner = {"session_id": a.owner_session if a.owner_session is not None else me["session_id"],
             "label": a.owner_label or me["label"], "cwd": a.owner_cwd or me["cwd"]}
    with locked(a.board):
        board = load(a.board)
        ids = {t["id"] for t in board["tasks"]}
        tid = a.id
        if tid is None:
            nums = [int(i) for i in ids if i.isdigit()]
            tid = str(max(nums, default=0) + 1)
        if tid in ids:
            die(f"작업 id {tid!r} 가 이미 있다")
        deps = a.depends_on or []
        check_deps(board, deps)
        status = a.status or ("wait" if deps else "todo")
        check_status(status)
        t = now_iso()
        board["tasks"].append({
            "id": tid, "title": a.title, "request": a.request, "status": status,
            "depends_on": deps, "result": [], "user_todo": None, "links": [],
            "owner": owner, "created_at": t, "updated_at": t,
        })
        save(board)
        render(a.board)
    print(f"{a.board}#{tid} 를 더했다 [{status}] 담당: {owner['label']} ({owner['session_id'] or '세션 밖'})")


def cmd_update(a):
    me = current_session()
    with locked(a.board):
        board = load(a.board)
        t = find_task(board, a.task)
        owner_sid = (t.get("owner") or {}).get("session_id")
        if a.owner_session:
            t["owner"] = {"session_id": a.owner_session, "label": a.owner_label or a.owner_session, "cwd": a.owner_cwd or ""}
        elif a.claim:
            t["owner"] = me
        elif owner_sid and me["session_id"] and owner_sid != me["session_id"] and not a.force:
            die(f"{a.board}#{a.task} 의 담당은 다른 세션이다({t['owner'].get('label')}, {owner_sid}). "
                "고치지 말고 사용자에게 알린다. 사용자가 넘겨받으라고 하면 --claim, 그대로 고치라고 하면 --force.", 3)
        if a.status:
            check_status(a.status)
            t["status"] = a.status
        if a.title:
            t["title"] = a.title
        if a.request:
            t["request"] = a.request
        if a.depends_on is not None:
            deps = [d for d in a.depends_on if d]
            check_deps(board, deps, self_id=t["id"])
            t["depends_on"] = deps
        if a.reset_result:
            t["result"] = []
        t["result"] = (t.get("result") or []) + a.result
        if a.user_todo is not None:
            t["user_todo"] = a.user_todo or None
        links = t.setdefault("links", [])
        links += [parse_link(l) for l in a.link]
        links += [{"label": c, "href": "", "kind": "commit"} for c in a.commit]
        t["updated_at"] = now_iso()
        save(board)
        render(a.board)
    print(f"{a.board}#{t['id']}: {t['status']}")


def cmd_meta(a):
    with locked(a.board):
        board = load(a.board)
        if a.title:
            board["title"] = a.title
        if a.order is not None:
            board["order"] = "\n".join(a.order) or None
        save(board)
        render(a.board)
    print(f"{a.board}: 고쳤다")


def cmd_list(a):
    me = current_session()["session_id"]
    if a.mine and not me:
        die("--mine 은 Claude Code 세션 안에서만 쓴다(CLAUDE_CODE_SESSION_ID 가 없다)")
    paths = [board_path(a.board)] if a.board else sorted(BOARDS.glob("*.json"))
    shown = 0
    for p in paths:
        if not p.exists():
            die(f"보드가 없다: {p}")
        b = json.loads(p.read_text(encoding="utf-8"))
        tasks = b["tasks"]
        if a.mine:
            tasks = [t for t in tasks if (t.get("owner") or {}).get("session_id") == me]
            if not tasks:
                continue
        counts = {}
        for t in b["tasks"]:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        summary = " · ".join(f"{STATUS_LABEL[s]} {counts[s]}" for s in STATUSES if counts.get(s))
        print(f"■ {b['id']} — {b['title']}  (작업 {len(b['tasks'])}개: {summary or '없음'} / 갱신 {b['updated_at'][:16]})")
        if a.board or a.mine:
            for t in tasks:
                owner = (t.get("owner") or {}).get("label") or "담당 없음"
                dep = f"  ← {', '.join(t['depends_on'])} 뒤" if t.get("depends_on") else ""
                print(f"  {t['id']:>3}. [{STATUS_LABEL.get(t['status'], t['status'])}] {t['title']}  — 담당: {owner}{dep}")
                if t.get("user_todo"):
                    print(f"       사용자가 할 일: {t['user_todo']}")
        shown += 1
    if not shown:
        print("내가 맡은 작업이 없다." if a.mine else f"보드가 없다({BOARDS}).")


def cmd_render(a):
    with locked(a.board):
        print(render(a.board, a.out))


def cmd_whoami(a):
    print(json.dumps(current_session(), ensure_ascii=False, indent=1))


def main():
    ap = argparse.ArgumentParser(prog="tb.py", description="taskboard 보드 JSON 을 읽고 쓴다.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new", help="보드를 만든다")
    p.add_argument("board"); p.add_argument("--title", required=True)
    p.add_argument("--order", action="append", help="진행 순서 한 줄(여러 번 줄 수 있다)")
    p.set_defaults(fn=cmd_new)

    p = sub.add_parser("add", help="작업을 더한다. 담당은 지금 세션")
    p.add_argument("board"); p.add_argument("--title", required=True); p.add_argument("--request", required=True)
    p.add_argument("--depends-on", action="append"); p.add_argument("--id"); p.add_argument("--status")
    p.add_argument("--owner-session", help=argparse.SUPPRESS)
    p.add_argument("--owner-label", help="담당 세션의 사람이 읽을 이름(기본: 세션 이름 → 작업 디렉터리 이름)")
    p.add_argument("--owner-cwd", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_add)

    p = sub.add_parser("update", help="작업 하나를 고친다")
    p.add_argument("board"); p.add_argument("task")
    p.add_argument("--status"); p.add_argument("--result", action="append", default=[])
    p.add_argument("--reset-result", action="store_true"); p.add_argument("--user-todo")
    p.add_argument("--link", action="append", default=[]); p.add_argument("--commit", action="append", default=[])
    p.add_argument("--title"); p.add_argument("--request")
    p.add_argument("--depends-on", action="append", help="주면 목록을 이 값들로 바꾼다(빈 문자열 하나면 비운다)")
    p.add_argument("--claim", action="store_true", help="담당을 지금 세션으로 옮긴다(사용자가 시켰을 때만)")
    p.add_argument("--force", action="store_true", help="남의 작업을 담당은 그대로 두고 고친다(사용자가 시켰을 때만)")
    p.add_argument("--owner-session", help="담당을 이 Claude 세션 id 로 바꾼다(클큐의 「담당 세션 바꾸기」가 쓴다)")
    p.add_argument("--owner-label", help="--owner-session 과 함께 — 담당 세션의 사람이 읽을 이름")
    p.add_argument("--owner-cwd", help="--owner-session 과 함께 — 담당 세션의 작업 폴더")
    p.set_defaults(fn=cmd_update)

    p = sub.add_parser("meta", help="보드 제목·진행 순서를 고친다")
    p.add_argument("board"); p.add_argument("--title"); p.add_argument("--order", action="append")
    p.set_defaults(fn=cmd_meta)

    p = sub.add_parser("list", help="보드·작업 요약")
    p.add_argument("board", nargs="?"); p.add_argument("--mine", action="store_true")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("render", help="보드를 HTML 로 그린다")
    p.add_argument("board"); p.add_argument("--out")
    p.set_defaults(fn=cmd_render)

    p = sub.add_parser("whoami", help="지금 세션의 id·이름·작업 디렉터리")
    p.set_defaults(fn=cmd_whoami)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
