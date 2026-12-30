# gemini-web-bridge

커밋하기 전에 Gemini에게 한 번 더 리뷰받는 CLI이자 MCP 서버입니다. Claude Code 같은 코딩 에이전트가 짠 코드를 다른 회사 모델로 교차 검수할 때 씁니다. [English](README.en.md)

```console
$ gemini-web-bridge review-diff
uncommitted changes: 3 file(s), 1 secret(s) masked, source auto
not sent: .env.production (sensitive_name)
```

리뷰 본문은 표준출력으로, 위와 같은 안내는 표준에러로 나옵니다.

- 보내기 전에 가립니다. API 키, 토큰, `.env` 값을 `[REDACTED]`로 바꾸고 인증 파일은 아예 뺍니다. `--dry-run`으로 보낼 내용을 그대로 확인할 수 있습니다.
- 조용히 넘어가지 않습니다. 뺀 파일을 모두 알려 주고, diff가 너무 크면 자르지 않고 멈추며, 잘린 답은 잘렸다고 표시합니다.
- 같은 요청을 겹쳐 보내지 않습니다. 60초 안에 다시 부르면 이전 답을 돌려주고, 보냈는데 답을 못 받았거나 보냈는지 불확실하면 다시 보내지 않고 알려 줍니다. `--force`를 붙이면 다시 보냅니다. 이미지 생성과 강제 종료(SIGKILL)된 호출에는 적용되지 않습니다.

## 시작하기

API 키 없이 평소 쓰는 Google 계정의 Gemini 구독·무료 한도를 씁니다. Linux x86_64(데스크톱) 또는 Windows 11, [uv](https://docs.astral.sh/uv/), git이 필요합니다. 먼저 아래 [브라우저 방식의 위험](#백엔드-고르기)을 읽으세요.

```bash
uv tool install "gemini-web-bridge[mcp] @ git+https://github.com/minchopa/gemini-web-bridge"
gemini-web-bridge setup                   # Chromium 설치, 창에서 직접 로그인, 확인(처음 한 번)

gemini-web-bridge review-diff --dry-run   # 보낼 내용만 확인
gemini-web-bridge review-diff             # 커밋 전 변경 리뷰
```

| 명령 | 리뷰 대상 |
| --- | --- |
| `review-diff` | 커밋하지 않은 변경(`git add` 안 한 새 파일은 제외하고 이름을 알려 줌) |
| `review-diff --staged` | 스테이징한 변경 |
| `review-diff --base main` | 현재 브랜치가 `main`에 더한 커밋 |
| `review-diff --commit HEAD` | 커밋 하나 |

자주 쓰는 옵션: `--lang en`, `--instructions "동시성 위주로"`, `--source web`, `--json`. 리뷰에 실패하면 종료 코드가 1입니다. 문제를 찾았다는 이유로 1이 되지는 않습니다.

## 코딩 에이전트에 연결하기(MCP)

프로젝트 폴더에서 실행합니다.

```bash
claude mcp add gemini-review -- gemini-web-bridge mcp --root "$PWD"
```

다른 MCP 클라이언트는 명령 `gemini-web-bridge`, 인자 `["mcp", "--root", "/프로젝트/경로"]`로 등록합니다.

| 도구 | 하는 일 |
| --- | --- |
| `review_diff` | 위의 `review-diff`와 같음 |
| `ask_gemini` | 질문과 프로젝트 파일(최대 10개)을 새 대화로 보냄. `wait`로 대기 초 지정(최대 3600) |
| `status` | 전송 없이 로그인·모델·입력창 확인(`api` 백엔드는 키 설정 여부) |
| `deep_research_start` | Gemini 웹 Deep Research를 시작하고 대화 주소를 바로 돌려줌 |
| `deep_research_result` | 그 대화 주소에서 보고서를 읽음(전송 없음) |
| `generate_image` | 이미지를 만들어 `--root` 안 폴더에 새 파일로 저장 |
| `task_start` | 질문·diff 리뷰·이미지 생성을 맡기고 작업 번호를 바로 받음 |
| `task_result` | 작업 상태와 결과. 번호 없이 부르면 이 프로젝트의 최근 작업 목록 |
| `task_cancel` | 작업 취소. 전송 전이었는지, 이미 전송됐는지 알려 줌 |

오래 걸리는 일은 `task_start`로 맡기세요. 에이전트나 MCP 서버를 꺼도 작업은 계속되고, 새 세션에서 같은 번호로 결과를 받습니다. 여러 건은 차례로 처리하며, 한 시간 안에 똑같은 요청을 또 맡기면 다시 보내지 않고 앞선 작업을 돌려줍니다(`again`으로 다시 전송).

에이전트는 `--root` 밖의 파일을 보내거나 밖에 저장할 수 없고 백엔드도 바꿀 수 없습니다. `deep_research_*`와 이미지 생성은 로그인된 Gemini 웹을 쓰므로 `--source api` 서버에서는 거절합니다. `task_*`를 쓰지 않으면 답변까지 몇 분 걸릴 수 있으니 클라이언트의 도구 제한 시간을 5분 이상으로 잡으세요.

## 백엔드 고르기

| | `auto`(기본), `aistudio`, `web` | `api` |
| --- | --- | --- |
| 방식 | 로그인된 Chromium을 자동 조작 | 공식 Gemini API |
| 필요한 것 | `setup`으로 한 번 로그인 | `GEMINI_API_KEY` |
| 비용 | 웹 계정의 구독·무료 한도 | 키의 무료 한도 또는 종량제 |
| 지원 | Linux x86_64, Windows 11 | Linux, macOS, Windows |
| 안정성 | Google이 화면을 바꾸면 멈출 수 있음 | 공개된 API |

> 브라우저 방식은 Google 약관에 걸릴 수 있습니다. [Google 약관](https://policies.google.com/terms)은 robots.txt 같은 기계 판독 지침을 어기는 자동 접근을 금지하고, [gemini.google.com의 robots.txt](https://gemini.google.com/robots.txt)는 `/app/`을 막고 있습니다(2026-12-25 확인). 계정이 제한될 수 있으니 위험을 이해한 경우에만 본인 계정으로 쓰세요. 여러 계정을 돌려 가며 사용 한도를 피하는 용도로 쓰지 마세요.

`auto`는 AI Studio에 먼저 보내고, 답을 못 받으면 Gemini 웹으로 넘어갑니다. API로 쓰려면 `GEMINI_API_KEY`를 설정하고 `--source api`를 붙이거나 환경변수 `GEMINI_BRIDGE_SOURCE=api`를 설정하세요(`review` 명령은 `--source api`만 됩니다). 키가 있어도 직접 고르지 않으면 쓰지 않으며, 두 방식 사이에 자동 폴백은 없습니다. 보조 계정, 모든 옵션, Deep Research, 이미지 생성(비율·형식·해상도 선택)은 [참조 문서](docs/REFERENCE.md)에 있습니다.

## 보내는 데이터

- 가린 diff나 프롬프트는 Google로 전송됩니다. 이 도구가 쓰는 별도 서버나 사용 통계 수집은 없습니다.
- AI Studio나 API 무료 한도로 보낸 내용은 Google이 제품 개선에 쓸 수 있습니다([약관](https://ai.google.dev/gemini-api/terms), [요금 문서](https://ai.google.dev/gemini-api/docs/pricing)). 기본값인 `auto`도 AI Studio를 씁니다. 회사 코드나 비공개 코드는 유료 키와 `--source api`로 보내세요.
- 가리기는 안전망일 뿐입니다. 알려진 키 형식과 비밀 이름이 붙은 값(`DB_PASSWORD=값` 등)을 찾으며, 그런 이름이 없는 비밀번호나 개인정보는 놓칩니다. 중요한 저장소는 `--dry-run`으로 먼저 확인하세요.
- 로컬에는 요청 기록(프롬프트 원문 대신 해시)과 중복 방지용 최근 답변, 맡긴 작업의 결과(7일)가 남습니다. 위치는 저장소를 클론해서 쓰면 그 폴더의 `profiles/`와 `tasks/`, 설치해서 쓰면 `~/.local/share/gemini-web-bridge`(Windows는 `%LOCALAPPDATA%\gemini-web-bridge`)입니다.

## 개발

```bash
uv venv && uv pip install -e ".[mcp]"
.venv/bin/python -m unittest discover -s tests
```

바뀐 내용은 [CHANGELOG.md](CHANGELOG.md)에 있습니다. 라이선스는 [MIT](LICENSE)입니다. Google과 관련 없는 비공식 프로젝트입니다.
