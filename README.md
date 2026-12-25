# gemini-web-bridge

커밋하기 전에 Gemini에게 한 번 더 리뷰받는 CLI이자 MCP 서버입니다. Claude Code 같은 코딩 에이전트가 짠 코드를 다른 회사 모델로 교차 검수할 때 씁니다. [English](README.en.md)

```console
$ gemini-web-bridge review-diff
uncommitted changes: 3 file(s), 1 secret(s) masked, source api
not sent: .env.production (sensitive_name)
```

리뷰 본문은 표준출력으로, 위와 같은 안내는 표준에러로 나옵니다.

- **보내기 전에 가립니다.** API 키, 토큰, `.env` 값을 `[REDACTED]`로 바꾸고 인증 파일은 아예 뺍니다. `--dry-run`으로 보낼 내용을 그대로 확인할 수 있습니다.
- **조용히 넘어가지 않습니다.** 뺀 파일을 모두 알려 주고, diff가 너무 크면 자르지 않고 멈추며, 잘린 답은 잘렸다고 표시합니다.
- **두 번 보내지 않습니다.** 같은 요청을 60초 안에 다시 부르면 이전 답을 돌려주고, 답을 받았는지 불확실한 요청은 자동으로 다시 보내지 않습니다.

## 시작하기

[uv](https://docs.astral.sh/uv/), git, 그리고 [Gemini API 키](https://aistudio.google.com/apikey)가 필요합니다.

```bash
uv tool install "gemini-web-bridge[mcp] @ git+https://github.com/minchopa/gemini-web-bridge"
export GEMINI_API_KEY=발급받은_키

gemini-web-bridge review-diff --dry-run   # 보낼 내용만 확인
gemini-web-bridge review-diff             # 커밋 전 변경 리뷰
```

| 명령 | 리뷰 대상 |
| --- | --- |
| `review-diff` | 커밋하지 않은 변경(`git add` 안 한 새 파일은 제외하고 이름을 알려 줌) |
| `review-diff --staged` | 스테이징한 변경 |
| `review-diff --base main` | 현재 브랜치가 `main`에 더한 커밋 |
| `review-diff --commit HEAD` | 커밋 하나 |

자주 쓰는 옵션: `--lang en`, `--instructions "동시성 위주로"`, `--model "gemini-3.8-flash high"`, `--json`. 리뷰에 실패하면 종료 코드가 1입니다. 문제를 찾았다는 이유로 1이 되지는 않습니다.

## 코딩 에이전트에 연결하기(MCP)

프로젝트 폴더에서 실행합니다.

```bash
claude mcp add gemini-review --env GEMINI_API_KEY=발급받은_키 -- gemini-web-bridge mcp --root "$PWD"
```

다른 MCP 클라이언트는 명령 `gemini-web-bridge`, 인자 `["mcp", "--root", "/프로젝트/경로"]`로 등록합니다.

| 도구 | 하는 일 |
| --- | --- |
| `review_diff` | 위의 `review-diff`와 같음 |
| `ask_gemini` | 질문과 프로젝트 파일(최대 10개)을 새 대화로 보냄 |

에이전트는 `--root` 밖의 파일을 보낼 수 없고 백엔드도 바꿀 수 없습니다. 답변이 몇 분 걸릴 수 있으니 클라이언트의 도구 제한 시간을 5분 이상으로 잡으세요.

## 백엔드 고르기

| | `api`(기본) | `auto`, `aistudio`, `web` |
| --- | --- | --- |
| 방식 | 공식 Gemini API | 로그인된 Chromium 창을 자동 조작 |
| 필요한 것 | `GEMINI_API_KEY` | Google 로그인, Chromium |
| 비용 | 키의 무료 한도 또는 종량제 | 웹 계정의 구독·무료 한도 |
| 지원 | Linux, macOS, Windows | Linux x86_64, Windows 11 |
| 안정성 | 공개된 API | Google이 화면을 바꾸면 멈출 수 있음 |

> **브라우저 방식은 Google 약관에 걸릴 수 있습니다.** [Google 약관](https://policies.google.com/terms)은 robots.txt 같은 기계 판독 지침을 어기는 자동 접근을 금지하고, [gemini.google.com의 robots.txt](https://gemini.google.com/robots.txt)는 `/app/`을 막고 있습니다(2026-12-25 확인). 계정이 제한될 수 있으니 위험을 이해한 경우에만 본인 계정으로 쓰세요. 여러 계정을 돌려 가며 사용 한도를 피하는 용도로 쓰지 마세요.

브라우저 방식은 `--source auto`나 환경변수 `GEMINI_BRIDGE_SOURCE=auto`로 직접 골라야만 쓰입니다. API 호출이 실패해도 브라우저로 넘어가지 않습니다. 단, 예전부터 있던 `review` 명령은 기본값이 `aistudio`이므로 API로 쓰려면 `--source api`를 붙이세요. 설치, 로그인, Deep Research, 이미지 생성은 [참조 문서](docs/REFERENCE.md)에 있습니다.

## 보내는 데이터

- 가린 diff나 프롬프트는 Google로 전송됩니다. 이 도구가 쓰는 별도 서버나 사용 통계 수집은 없습니다.
- **API 무료 한도로 보낸 내용은 Google이 제품 개선에 쓸 수 있습니다.** 회사 코드나 비공개 코드는 유료 키로 보내세요([요금 문서](https://ai.google.dev/gemini-api/docs/pricing)). 기본 모델은 무료 한도가 있는 `gemini-3.8-flash`입니다.
- 가리기는 안전망일 뿐입니다. 알려진 키 형식과 `이름=값` 꼴을 찾으며, JSON·YAML에 적힌 일반 비밀번호나 개인정보는 놓칩니다. 중요한 저장소는 `--dry-run`으로 먼저 확인하세요.
- 로컬에는 요청 기록(프롬프트 원문 대신 해시)과 중복 방지용 최근 답변이 남습니다. 위치는 저장소를 클론해서 쓰면 그 폴더의 `profiles/`, 설치해서 쓰면 `~/.local/share/gemini-web-bridge`(Windows는 `%LOCALAPPDATA%\gemini-web-bridge`)입니다.

## 개발

```bash
uv venv && uv pip install -e ".[mcp]"
.venv/bin/python -m unittest discover -s tests
```

바뀐 내용은 [CHANGELOG.md](CHANGELOG.md)에 있습니다. Google과 관련 없는 비공식 프로젝트입니다.
