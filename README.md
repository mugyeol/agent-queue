# 클큐 (claude-queue)

Orca 에서 도는 Claude Code 세션 가운데 답을 기다리는 것을 큐로 모아 보여 주는 로컬 페이지입니다. 페이지에서 답을 보내고, 선택지를 고르고, 세션을 닫거나 새로 엽니다.

## 주소와 포트

- 주소는 http://127.0.0.1:8765 입니다. http://localhost:8765 로도 열립니다.
- 기본 포트는 **8765** 입니다. 실행할 때 첫 인자로 다른 포트를 주면 그 포트로 엽니다.
- 서버는 127.0.0.1 에만 열립니다. 다른 기기에서는 접속할 수 없습니다.

## 실행

### 백그라운드로 켜기

터미널을 닫아도 서버가 계속 돌게 `nohup` 으로 켭니다. 화면 출력은 버리고, 기록은 `logs/` 에 남습니다.

```bash
cd ~/git-repos/claude-queue && nohup python3 -I -u server.py >/dev/null 2>&1 &
```

### 터미널 앞에 띄워 켜기

출력(주소·로그 파일 경로)을 바로 보고 싶을 때 씁니다. Ctrl+C 로 끕니다.

```bash
python3 -I -u ~/git-repos/claude-queue/server.py
```

### 다른 포트로 켜기

8765 가 이미 쓰이고 있으면 첫 인자로 포트를 줍니다. 페이지도 그 포트 주소로 엽니다.

```bash
python3 -I -u ~/git-repos/claude-queue/server.py 8766
```

### 끄기

8765 포트에서 듣고 있는 프로세스를 끕니다.

```bash
kill $(lsof -ti tcp:8765 -sTCP:LISTEN)
```

### 켜져 있는지 보기

출력에 `127.0.0.1:8765 (LISTEN)` 줄이 있으면 켜져 있습니다.

```bash
lsof -nP -iTCP:8765 -sTCP:LISTEN
```

## 필요한 것

- Python 3 표준 라이브러리만 씁니다. 따로 설치할 패키지가 없습니다.
- Orca 앱의 명령줄 도구 `/Applications/Orca.app/Contents/Resources/bin/orca` 를 불러 세션을 읽고 다룹니다.

## 파일

- `server.py` 는 HTTP 서버입니다. Orca 명령줄 도구를 불러 세션 목록을 읽고, 답·키 입력을 터미널로 보냅니다.
- `index.html` 은 페이지입니다. 서버가 열 때 요청 토큰을 끼워 내려 줍니다.
- `.token` 은 요청 토큰입니다. 처음 켤 때 만들고 다시 켜도 그대로 씁니다. 지우면 다음에 켤 때 새로 만들어지고, 열어 둔 페이지는 새로고침해야 다시 동작합니다. git 에 올리지 않습니다.
- `logs/queueing-YYYY-MM-DD.jsonl` 은 서버와 페이지에서 일어난 일을 한 줄에 하나씩 적은 기록입니다. git 에 올리지 않습니다.
- 페이지에서 붙인 이미지는 `~/.cache/queueing/uploads/` 에 저장됩니다.
- shortly 모드(`~/.claude/mods/shortly`)가 쓰는 `~/.cache/shortly/<Claude 세션 id>.json` 을 읽어, 카드와 이전 메시지의 답 아래에 그 답의 요약을 초록 줄로 띄웁니다. 클큐는 이 파일을 읽기만 합니다. 파일이 없으면 요약 줄 없이 그대로 보입니다.
