# CHANGELOG

이 저장소는 한 PC에서 운영하던 브릿지를 옮겨 만든 것입니다. 1.0.0 이전 기록은 운영 중 바뀐 내용을 날짜 단위로 요약한 것이고, 그 사이의 세부 커밋 이력은 없습니다.

## 1.3.0-beta.2 - 작업 맡기기

- MCP: 질문, diff 리뷰, 이미지 생성을 맡기고 작업 번호를 바로 받는 `task_start`, 상태와 결과를 받는 `task_result`, `task_cancel`을 더했습니다. 작업은 MCP 서버가 꺼져도 끝까지 가고, 브라우저 하나로 차례대로 처리합니다. 상태 조회와 취소를 나눈 방식은 [Gemination](https://github.com/remorser58/gemination)을 참고했고 코드는 새로 썼습니다.
- Google 차단 화면(`/sorry/`)이나 CAPTCHA가 뜨면 `google_blocked`로 끝내고, 모든 프로필에서 1시간 동안 브라우저를 열지 않습니다. 재시도와 보조 계정 폴백도 하지 않습니다. 전에는 `page_not_ready`로 보고 다시 시도했습니다.
- 결과의 `next_action`에 `check_task`가, 오류 코드에 `task_lost`, `task_not_found`, `task_queue_full`, `task_result_missing`이 생겼습니다.

## Unreleased - 2차 배치

새 기능

- `doctor --deep`: 실제 호출이 쓰는 스크립트로 임시채팅 토글, 모델·도구 메뉴, 이미지 칩, 파일 입력, AI Studio 컨트롤을 전송 없이 확인합니다. `--canary`는 직접 고를 때만 짧은 메시지 하나를 보냅니다. 결과에 `checks`, `summary`, `broken`, `audit_summary`가 생깁니다.
- 공홈 답변을 마크다운(코드 펜스·언어, 표, 제목, 목록, 굵게)으로 복원하고 `reply_format`을 알립니다. 복원하지 못하면 예전처럼 화면 글자입니다.
- `review --detach`: 전송과 대화 주소를 확인하면 `status: in_progress`로 바로 끝냅니다. 임시채팅과 함께 쓸 수 없습니다.
- `fetch`: Deep Research 보고서 패널이 닫혀 있으면 열어서 읽습니다.
- MCP: `status`, `deep_research_start`, `deep_research_result`, `generate_image` 도구와 `ask_gemini`의 `wait` 인자를 더했습니다.

수정

- `--strict-model`은 모델을 확인한 캐시 답변만 다시 씁니다.
- 헤드리스 시작 실패의 원인을 `reason`으로 알리고, 남은 `Singleton*` 파일 때문이면 지우고 한 번 다시 시도합니다.
- `--profile` 오타가 빈 프로필 폴더를 만들지 않고 `no_profile`로 끝납니다.
- 대기 마감을 `time.monotonic()`으로 재서 시계가 바뀌어도 대기 시간이 달라지지 않습니다.
- 감사 로그를 5MB에서 회전하고, 오래된 응답 캐시와 반쯤 쓴 임시 파일을 지웁니다.

실제 사이트에서 확인하지 못한 것: `--detach` 뒤 공홈의 생성 지속, 보고서 카드 선택자, 공홈 코드 블록 마크업, `doctor --deep`의 새 점검. 테스트는 가짜 CDP와 Node DOM으로만 했습니다.

## Unreleased - 1차 안정화 배치

보안

- `git`과 `uvx`를 PATH의 절대 경로에서만 찾습니다. Windows에서 현재 폴더(리뷰 대상 저장소)에 든 `git.exe`가 실행될 수 있었습니다. 다른 git은 `GEMINI_BRIDGE_GIT`에 절대 경로로 지정합니다.
- 오류의 `detail`과 `image_errors`에서 홈 폴더 경로와 비밀값처럼 보이는 문자열을 가립니다.

임시채팅

- `--temp-chat {prefer,require,off}`와 `GEMINI_BRIDGE_TEMP_CHAT`. `require`는 임시채팅을 켤 수 없으면 아무것도 보내지 않습니다. `--no-temp-chat`은 `off`와 같습니다.
- 전송 직전에 임시채팅이 꺼져 있으면 `temporary_chat_lost`로 멈추고, 전송 뒤 저장되는 주소가 생기면 `temporary_chat: false`(`temporary_chat_not_kept`)로 알립니다.

동작

- 탭이 죽거나 연결이 끊기면 `--wait`를 다 쓰지 않고 `page_crashed`로 끝내며, 마지막으로 본 `partial_reply`를 남깁니다.
- 모델을 고른 뒤 모델 버튼으로 확인합니다. 비활성 항목은 고르지 않습니다. `answered_model`, `model_changed`, `model_fallback_reason`을 알리고, `--strict-model`은 확인하지 못하면 보내지 않습니다(`model_unavailable`).
- 이미지: 시간이 다 돼도 화면에 있는 이미지는 저장합니다(`image_wait_timed_out`). 끝 표시가 없으면 더 오래 지켜보고, 저장은 보관한 원본을 먼저 쓰며 한 번 더 시도합니다. 이미지의 `complete`는 끝 표시 기준입니다.
- 대화나 첨부 이름에 든 `stop`·`중지`를 중지 버튼으로 보지 않습니다. 중지 신호가 이상하면 `stop_signal_not_seen`·`stop_signal_stuck` 경고와 `complete: false`입니다.
- `--lock-wait`(MCP 기본 120초)로 다른 호출을 기다리고, `--retries`(기본 1)로 전송 전 일시 실패를 다시 시도합니다. `busy`는 누가 잠금을 쥐고 있는지 알립니다.
- 모든 결과에 같은 키를 넣습니다(결과 스키마 v1, `docs/result.schema.json`, `schema` 명령). 전에는 없던 `sent: false`, `error: null` 같은 키가 생기므로 키 유무로 판단하던 코드는 값을 보도록 바꿔야 합니다.
- 짝 없는 서로게이트가 든 답 때문에 출력·기록이 실패하던 문제, Windows/macOS에서 남은 브라우저를 닫을 때마다 10초를 기다리던 문제, Deep Research 계획문을 보고서로 돌려줄 수 있던 문제를 고쳤습니다.

## Unreleased - 전체 점검

보안

- `review-diff`: 저장소 안에 커밋된 가짜 git 폴더를 가리키면 그 설정에 적힌 명령이 실행될 수 있던 문제를 고쳤습니다. fsmonitor와 훅도 실행하지 않습니다.
- `review-diff`: 저장소 로컬·worktree 설정(include와 하위 모듈·중첩 저장소 포함)의 filter clean·smudge·process 명령을 실행하지 않습니다. 사용자의 전역 설정 필터는 그대로 씁니다.
- `review-diff`: partial clone으로 가장한 저장소 설정 때문에 빠진 객체를 가져오며 외부 명령을 실행하거나 원격으로 전송하지 않습니다.
- `review-diff`: 파일이 같은 이름의 폴더로 바뀌면 그 안의 `.env`나 개인 키까지 보내던 문제를 고쳤습니다.
- `review-diff`: 여러 줄 비밀값의 가운데 줄만 바뀌면 가리지 못하던 문제를 고쳤습니다. 파일 전체를 함께 보고 판단합니다.
- MCP `ask_gemini`: `.env`가 다른 이름의 파일을 가리키는 링크이거나 파일이 `secrets/` 같은 폴더에 있으면 보내던 문제를 고쳤습니다.
- 더 가리는 것: `headers["Authorization"]`, `KEY || "값"`과 `getenv("이름", "값")`의 기본값, `SecretStr("값")`, 목록과 여러 줄 문자열, `--password 값`, Dockerfile의 `ENV 이름 값`, XML, Kubernetes의 `name`/`value`, 따옴표가 든 `.env` 값, 무작위로 보이는 `*_KEY`·`*_PAT` 값, Slack 웹훅·SendGrid·Vault·DigitalOcean·Telegram·Stripe 테스트 키.
- 이름으로 막는 파일에 `.env-*`, `id_rsa.bak`, `*.jks`, `*.keystore`, `*.kdbx`, `*.tfvars`, `.htpasswd`, `.vault-token`, `.my.cnf`, `auth.json` 등을 추가했습니다.

동작

- `token = getToken(x)`처럼 비밀값을 다루기만 하는 코드는 가리지 않습니다. 리뷰할 코드가 덜 지워집니다. 개인 키의 BEGIN·END 문구만 적힌 코드도 사이의 코드를 지우지 않습니다.
- 특정 입력(빈칸이 많은 YAML, 역슬래시가 이어진 문자열)에서 가리기가 끝나지 않던 문제를 고쳤습니다.
- 취소가 여러 번 이어지면 보낸 기록이 남지 않아 같은 요청이 다시 전송되던 문제와, `--source both`에서 한쪽만 답했을 때 다시 보내던 문제를 고쳤습니다.
- `fetch`: 페이지의 답변 끝 표시를 확인했을 때만 `complete: true`입니다. 표시 없이 글이 한동안 그대로면 `status: unconfirmed`, `complete: false`입니다.
- 공홈이 답하면 시스템 지시문을 쓰지 못했다는 뜻으로 `system_instruction_applied: false`를 넣습니다.
- `review-diff --commit`: 얕은 클론에서 저장소 전체를 변경으로 보내던 문제를 고쳤습니다. 빈 `--base`·`--commit`은 오류입니다.
- `review-diff`: git 훅이 넘긴 `GIT_DIR` 때문에 `--repo`와 다른 저장소를 읽던 문제를 고쳤습니다.
- 결과의 `diff` 목록은 각각 100개까지만 넣고, 전체 개수는 `files_count`, `excluded_count`, `untracked_not_reviewed_count`에 넣습니다.
- API가 오류 응답을 보내다 끊겨도 JSON 결과를 돌려줍니다.
- 설치된 Chromium이 여러 개면 가장 새 빌드를 씁니다. macOS의 `setup`은 쓸 수 없는 Chromium을 내려받기 전에 멈춥니다.

## Unreleased - 비밀값과 중복 전송

- 가리지 못하던 비밀값을 가립니다: JSON·YAML·코드의 `이름: 값`, `X-Api-Key`·`Cookie`·`Authorization: Basic` 헤더, `ENCRYPTION_KEY`·`DB_PASS` 등의 이름, GitLab·Hugging Face·Groq·Google OAuth 등의 토큰, `https://토큰@호스트`.
- 한 줄 JSON에 `Authorization`이나 `Cookie`가 여러 개 있어도 모두 가리고, YAML 블록(`|`, `>`)은 빈 줄 뒤까지 가립니다.
- 값 안에 `[REDACTED:`가 있으면 나머지 비밀값까지 그대로 보내던 문제를 고쳤습니다.
- BEGIN이나 END 줄이 잘린 개인키와 소문자 개인키를 프롬프트·첨부에서는 가리고 diff에서는 파일째 뺍니다.
- `credentials`, `service-account.json`, `.envrc`, `*.tfstate`, `kubeconfig` 등을 첨부와 diff에서 이름으로 막습니다.
- 같은 요청을 동시에 부르면 두 번 보낼 수 있던 문제를 고쳤습니다. 하나만 보내고 나머지는 `busy`로 끝납니다.
- Windows에서 같은 요청이 동시에 오면 가끔 `PermissionError`로 끝나던 문제를 고쳤습니다.
- 보냈지만 답을 못 받은 요청과 보냈는지 불확실한 요청은 창 안에서 다시 보내지 않습니다(`reason: unanswered`). 전송 버튼을 누른 뒤 확인에 실패했을 때 다른 백엔드로 넘어가 또 보내던 문제도 고쳤습니다.
- 내부 오류가 났을 때 옵션을 빼고 호출 전체를 다시 실행하던 코드를 없앴습니다.
- 새 프로필 폴더를 0700으로 만들고, 브라우저에 API 키, `COOKIE`, `DATABASE_URL` 같은 환경변수를 넘기지 않습니다.

## Unreleased - 이미지 도구

- `image`와 `review --save-images`가 공홈의 이미지 만들기 도구를 실제로 켜고 보냅니다. 전에는 메뉴에 있는지만 보고 일반 채팅으로 보내, 이미지를 만들지는 Gemini의 판단에 달려 있었습니다. 도구를 켜지 못하면 보내지 않고 `image_tool_unavailable`로 끝냅니다.
- `--aspect-ratio`, `--image-format`, `--resolution`을 추가했습니다. 생략하면 공홈 기본값입니다. 고를 수 없거나 다른 선택 때문에 풀린 옵션이 있으면 보내지 않고 `image_option_unavailable`로 끝냅니다.
- GIF가 정지 PNG로 저장되던 문제를 고쳤습니다. `--image-format gif`인데 GIF로 저장하지 못하면 `image_save_failed`로 알립니다.
- 결과에 `image_tool_active`와 `image_options`를 추가했습니다.

## 1.2.0 - 2026-12-25

아래의 "Unreleased" 항목도 모두 이 버전에 들어 있습니다.

- `review-diff`: git diff(커밋 전 변경, `--staged`, `--base`, `--commit`)를 리뷰합니다. 비밀값을 가리고 인증 파일·잠금 파일·바이너리를 빼며, 뺀 파일을 알려 줍니다. `--dry-run`은 보낼 내용을 그대로 보여 주고 전송하지 않습니다. 실패하면 종료 코드 1입니다.
- `--source api`: 브라우저 없이 공식 Gemini API(`GEMINI_API_KEY`)를 씁니다. 직접 고를 때만 쓰며, API와 브라우저 사이에는 자동 폴백이 없습니다. `review-diff`와 `mcp`의 기본값은 `auto`이고 `GEMINI_BRIDGE_SOURCE`로 바꿀 수 있습니다. 기존 `review`의 기본값은 그대로입니다.
- `setup`: Chromium 설치, 직접 로그인, 로그인 확인을 한 번에 합니다.
- `mcp`: MCP 서버(도구 `review_diff`, `ask_gemini`). 설치할 때 `[mcp]`가 필요합니다.
- pip나 uv로 설치하면 로그인 프로필이 `site-packages`에 저장돼 업그레이드 때 지워질 수 있던 문제를 고쳤습니다. 이제 `~/.local/share/gemini-web-bridge`에 둡니다. 저장소를 클론해서 쓰는 경우와 이미 프로필이 있는 경우는 위치가 그대로입니다.
- diff의 `+`·`-` 줄에 있는 `.env` 값에서 `,`·`;`·`#` 뒤를 가리지 못하던 문제를 고치고, `AQ.`로 시작하는 Google 키를 가립니다.
- MIT 라이선스를 추가했습니다.
- `--version`과 `--exit-code`를 추가했습니다. Python 3.11을 지원합니다.
- README를 새로 쓰고 기존 내용은 `docs/REFERENCE.md`로 옮겼습니다.

## Unreleased - AI Studio 대기 시간과 가짜 성공

- `--source auto`가 AI Studio를 사고 수준 Low로 돌립니다. High는 답변 대기의 대부분을 실제로 생각하는 데 써서 요청 하나가 몇 분씩 걸렸습니다. 결과에 `requested_thinking_level`을 추가했습니다. `--source aistudio`와 `both`는 요청한 수준을 그대로 씁니다.
- 프롬프트 첫머리에 `stop`이나 `중지`가 있으면 AI Studio 답이 다 나와도 시간 초과가 되던 문제를 고쳤습니다. 긴 대화의 스크롤 막대 버튼 이름이 프롬프트 첫머리라서 생성 중지 버튼으로 잘못 봤습니다.
- AI Studio가 생각만 하고 본문 없이 끝나면 생각한 시간("7m 23s")을 답변으로 돌려주며 성공으로 보고하던 문제를 고쳤습니다. 이제 `empty_reply`로 끝내고 `auto`면 공홈으로 넘어갑니다.
- AI Studio의 한도 초과 안내("You've reached your rate limit...")를 답변으로 돌려주며 성공으로 보고하던 문제를 고쳤습니다. 화면의 오류 요소로 구분해 문구와 언어에 상관없이 실패로 처리하고, `auto`면 공홈으로 넘어갑니다. 한도 초과는 `aistudio_rate_limited`, 그 밖의 오류는 `aistudio_model_error`입니다. 답변 끝 표시가 있는 정상 답은 문구로 오류 판정하지 않습니다. 쓰다 만 답을 버리고 공홈으로 넘어갔으면 `fallback_partial_reply_len`에 그 글자 수를 남깁니다.
- 공홈이 답을 중간에 멈췄다고 표시하면 `reply_stopped`로 실패 처리하고 쓰다 만 글은 `partial_reply`로 돌려줍니다. 전에는 성공이었습니다. `fetch`는 `status: stopped`로 알립니다.
- 답변 끝 표시가 없으면 6번이 아니라 20번 연속 같을 때까지 기다리고, `complete: false`로 돌려줍니다. 전에는 항상 `true`였습니다. 이런 답은 중복 판정 때 재사용하지 않고, 같은 요청은 다시 보내지 않고 `skipped`로 멈춥니다(`--force`면 다시 보냄).
- `--source aistudio`와 `both`의 기본 `--wait`를 180초에서 600초로 늘렸습니다.
- 감사 기록에 `thinking_level`과 `complete`를 추가했습니다.
- `auto`의 Low 답을 `--source aistudio --fallback-web`의 High 요청에 재사용하지 않도록, 중복 판정과 감사 기록에서 뒤의 경로를 `aistudio+web`으로 구분합니다.
- 폴백 프로필이 답한 직후 같은 요청을 다시 부르면 첫 프로필로 또 보내던 문제를 고쳤습니다. 이제 보내기 전에 모든 대상 프로필의 기록을 확인합니다.
- `both`에서 한쪽만 답하고 다른 쪽이 전송 뒤 실패하면, 폴백 프로필로 전부 다시 보내지 않고 받은 답을 유지합니다(`sent_no_duplicate`).

## Unreleased - 긴 입력과 답변 수신

- 긴 프롬프트를 `Input.insertText`로 넣으면 AI Studio에서 5만 자에 약 11초와 2.3GB, 8만 5천 자에서는 메모리 상한(2500MB)을 넘겨 Chromium이 종료되고 공홈으로 폴백했습니다. 이제 한 번에 넣습니다(10만 자에 약 0.1초). 줄바꿈 형식만 빼고 공백까지 원문과 같은지 전송 직전에 다시 확인하며, 다르면 입력창을 비우고 예전 방식으로 입력합니다. 그래도 다르면 보내지 않고 `input_mismatch`로 끝냅니다.
- AI Studio 답변에서 줄바꿈이 모두 사라지고 끝에 "6:13 PM·26.1s" 같은 화면 글자가 붙던 문제를 고쳤습니다. 제목, 목록, 코드 블록, 표를 마크다운으로 돌려줍니다.
- AI Studio가 본문 없이 끝나면 "Model PM 6:13 17.4s" 같은 화면 글자를 답변으로 돌려줄 수 있던 문제를 막았습니다. 페이지에 답변 끝 표시가 있는데 본문이 없을 때만 `empty_reply`로 끝내고 공홈으로 넘어갑니다. 끝났는지 확실하지 않으면 계속 기다리고, 시간이 다 되어도 다시 보내지 않습니다.
- AI Studio 대화 안의 버튼(사고 제목 등)이나 공홈의 "임시 채팅 사용 중지" 버튼 글자를 생성 중지 버튼으로 잘못 볼 수 있던 문제를 막았습니다.
- 완료 확인을 2초 간격에서 1초 간격으로 바꿨습니다. 페이지에 답변 끝 표시가 있으면 3번, 없으면 6번 연속 같을 때 완료로 봅니다.
- 전송 버튼이 활성화될 때까지 최대 5초 기다리며, 누를 때마다 같은 스크립트 안에서 입력창이 원문과 같은지 다시 대조합니다. 키보드 전송은 버튼을 누르지 않은 것이 확실할 때만 쓰고 직전에 다시 대조합니다. 눌렸는지 불명확하면(`send_unclear`) 다시 누르지도, 다른 곳에 보내지도 않습니다. 이미 생성 중인 페이지는 전송 확인을 최대 60초 기다려, 같은 프롬프트를 다른 곳에 또 보내지 않게 합니다.
- 시간 초과 때 그때까지 나온 글을 `partial_reply`로, 아직 생성 중이었는지를 `still_generating`으로 돌려줍니다.
- 메모리 상한에 걸린 호출이 `bridge_failed`로 보고되던 문제를 고쳐 `browser_memory_limit`로 알립니다.
- 결과에 단계별 소요 시간 `timings`와 `fallback_timings`를 넣고, 감사 기록에 `fallback_reason`, `reply_len`, `timings`, `fallback_timings`를 추가했습니다. 폴백 사유와 감사 기록의 오류에는 정해진 코드만 남기고(목록에 없으면 `unknown_error`), 오류 원문은 넣지 않습니다.

## Unreleased - 메모리 상한, 파일 첨부, 브라우저 자동 종료

- Linux에서 헤드리스 Chromium을 systemd scope 안에서 메모리 상한(기본 2500MB, 스왑 금지)으로 실행합니다. `--memory-max-mb`와 `GEMINI_BRIDGE_MEMORY_MAX_MB`를 추가했고 `0`이면 끕니다. 상한을 걸 수 없으면 그냥 실행합니다.
- 상한에 걸리거나 브라우저가 죽으면 대기 시간을 다 채우지 않고 `browser_memory_limit` 또는 `browser_crashed`로 끝냅니다. 결과에 `browser_memory_limit`, `browser_memory_max_mb`를 추가했습니다.
- 헤드리스 실행에 경량 플래그를 추가했습니다(V8 힙 상한, 렌더러 수 제한, 확장·백그라운드 통신·동기화 끄기).
- `review --attach <파일>`(반복 가능)로 텍스트·코드 파일을 AI Studio와 공홈에 업로드합니다. Secret Shield를 거친 0600 임시 사본만 올리고 반드시 지웁니다.
- 중복 판정 키와 감사 기록에 첨부 파일을 넣었습니다. 첨부가 없는 호출의 키와 기록은 그대로입니다.
- `timeout` 등이 보낸 SIGTERM에 브릿지만 죽고 Chromium이 계속 남아, 이후 호출이 그 브라우저를 닫지 않고 재사용하던 문제를 고쳤습니다. SIGTERM·SIGHUP·Ctrl+C에 브라우저를 닫고 `interrupted`로 끝내며, 남은 헤드리스 브라우저는 다음 호출이 닫습니다.
- 브라우저를 남겨 두는 `--keep-browser`와 유휴 종료 시간 `--idle-timeout`(기본 300초)을 추가했습니다. 기본은 호출이 끝나면 닫기입니다.
- `--attach`가 인증 정보 파일 이름(`.env`, `*.pem`, `id_rsa`, `*cookies*` 등, `attachment_sensitive_name`), 제어문자가 든 이름(`attachment_invalid_name`), 심볼릭 링크(`attachment_symlink`)를 거부합니다. 파일 종류는 연 디스크립터에서 확인하고 거기서 읽습니다.
- 남은 브라우저를 종료할 때 PID가 재사용됐으면 무관한 프로세스를 종료할 수 있던 문제를 고쳤습니다. 소유자와 시작 시간을 확인하고 pidfd로 신호를 보내며, 저장된 시작 시간이 없으면 종료하지 않습니다. macOS에서는 이전 호출이 남긴 브라우저를 CDP로만 닫습니다.
- AI Studio 화면 개편으로 Run 버튼을 못 찾아 `send_unconfirmed`로 실패하던 문제를 고쳤습니다.
- 공홈이 글 없이 이미지만 답하면 완료로 보지 못하고 타임아웃되던 문제를 고쳤습니다.
- 공홈 답변에 첨부 출처 칩 글자("note.md +1")가 섞이지 않게 했습니다.
- Chromium이 시작하자마자 종료되면 40초를 기다리지 않고 바로 실패를 알립니다.

## Unreleased - 안정성 수정

- "Error handling is missing…"처럼 Error로 시작하는 정상 리뷰를 AI Studio 오류로 보고 버린 뒤 다시 보내던 문제를 고쳤습니다.
- `source both`에서 한쪽이 전송 뒤 타임아웃됐는데 예비 프로필로 두 요청을 모두 다시 보내던 문제를 고쳤습니다. 전송 뒤에 난 다른 실패(로그아웃, 브라우저 오류)도 다시 보내지 않고 `sent_no_duplicate`로 보고합니다.
- 시도한 프로필마다 감사 기록을 남깁니다. 전에는 마지막 프로필 것만 남았습니다.
- 한 번의 시도에서 예외가 나도 폴백과 감사 기록이 동작합니다.
- `http_proxy`가 설정된 PC에서 로컬 DevTools 연결까지 프록시로 보내 시작에 실패하던 문제를 고쳤습니다.
- 페이지가 응답을 멈추면 60초(이미지 저장은 180초) 뒤 실패로 끝냅니다. 전에는 프로필 잠금을 쥔 채 멈췄습니다.
- Secret Shield가 `,`·`;`·`#`이 든 `.env` 값, `@`가 든 URL 비밀번호, http 외 URL 계정, JSON 형태의 Authorization 헤더를 놓치던 문제를 고쳤습니다.
- `login-close`가 브라우저를 닫지 못했으면 `close_timeout`으로 보고합니다.
- 중복 판정에 쓰지 않는 오래된 답변 캐시 파일을 다음 전송 때 지웁니다.

## Unreleased - Windows 지원

- 공홈(web) 답변 앞에 붙던 "Gemini의 응답"(한국어 UI 화면낭독용 숨김 머리글 `h6.screen-reader-model-response-label`)을 뺍니다. 페이지 안에서 지우고, 표시 언어가 달라 놓친 경우를 위해 Python에서도 한 번 더 지웁니다.

- Windows 11에서 돌도록 했습니다. Linux 동작은 그대로입니다.
- 잠금을 Windows에서는 `msvcrt.locking`으로 합니다(`fcntl`은 Linux에서만 import).
- Chromium을 Windows에서는 `chromium-*/chrome-win*/chrome.exe`로, Playwright 캐시는 `%LOCALAPPDATA%\ms-playwright`에서 찾습니다.
- Windows 기본 설치 폴더(프로필·감사 로그)를 `%LOCALAPPDATA%\gemini-web-bridge`로 했습니다. 동기화 폴더에 쿠키가 올라가지 않게 하기 위해서입니다. `GEMINI_BRIDGE_HOME`이 있으면 그것을 씁니다.
- `login-open`의 DISPLAY 검사를 Windows에서는 건너뜁니다. 브라우저는 새 프로세스 그룹(`CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS`)으로 띄웁니다.
- Windows에서는 `--no-sandbox`를 빼고, 헤드리스 User-Agent를 Windows 값으로 보냅니다.
- 0600 chmod는 POSIX에서만 하고, `doctor`의 감사 로그 권한은 Windows에서 `windows-acl`로 보고합니다.
- Windows에서는 표준 입출력을 UTF-8로 맞춥니다(기본 cp949로는 일부 답변 문자를 못 씁니다).
- Windows 실행은 `pip install -e .`가 만드는 `gemini-web-bridge.exe`로 합니다(`pyproject.toml`의 `cli` 진입점). cmd.exe가 인자를 다시 해석해 명령 주입·`%VAR%` 치환이 되던 `gemini-web-bridge.cmd`는 뺐습니다.
- `LOCALAPPDATA`가 없으면 저장소 폴더가 아니라 `~\AppData\Local\gemini-web-bridge`를 씁니다.
- 브릿지가 띄운 Chromium은 띄운 직후부터 책임집니다. 포트를 못 받거나 대기 중 취소돼도 CDP로 닫기를 시도하고, 시간 안에 안 끝나면 프로세스 트리째 종료(Windows `taskkill /T /F`, POSIX 프로세스 그룹 SIGTERM→SIGKILL)하고 종료를 기다립니다.
- Windows에서 저장소 폴더에 둔 번들 Chromium도 찾습니다.
- `doctor`는 Windows에서 감사 로그가 `%LOCALAPPDATA%` 밖이면 `ok: false`(`windows-acl-unchecked`)로 보고합니다.
- 프롬프트·시스템 지시 파일과 표준입력의 BOM을 지우고, UTF-8이 아니면 `invalid_prompt`로 알립니다.
- Windows 헤드리스 User-Agent를 설치된 Chromium 버전으로 만듭니다.
- `msvcrt`가 없는 환경에서도 Windows 모드 테스트가 돌도록 잠금을 있는 모듈 기준으로 고릅니다. Windows 단위 테스트를 추가했습니다.
- 중복 판정 키와 감사 기록에 요청 모델(`model`)을 넣었습니다. 다른 모델 요청은 캐시를 공유하지 않고, `model` 없는 이전 기록은 창 안에서 `audit_legacy`로 멈춥니다.
- 창 안에 캐시 파일이 있는데 감사 로그가 없거나 손상됐거나 기록이 빠졌으면 다시 보내지 않고 `dedupe_cache_unverified`(`audit_missing`, `audit_corrupt`, `audit_unmatched`)로 멈춥니다.
- 빈 답·오류성 답처럼 캐시하지 않은 성공도 창 안에서는 `skipped`로 멈춥니다(`--force`로 재전송). `source both` 성공은 두 답이 모두 정상이면 캐시합니다.
- `--no-sandbox` 권고와 적용을 Linux에서만, 이미 꺼져 있지 않을 때만 하고, 샌드박스 실패 판별을 Chromium의 실제 치명 메시지로 좁혔습니다. stderr는 앞뒤를 모두 읽습니다.

## 1.1.0 - 2026-12-21

저장소 공개 준비(이식성 정리).

- Chromium 찾는 순서를 추가했습니다: `GEMINI_BRIDGE_CHROME` 환경변수, 설치 폴더의 `chromium-*`, Playwright 캐시(`PLAYWRIGHT_BROWSERS_PATH` 또는 `~/.cache/ms-playwright`).
- 설치 폴더(프로필·감사 로그 위치)를 `GEMINI_BRIDGE_HOME`으로 바꿀 수 있게 했습니다. 지정하지 않으면 스크립트가 있는 폴더를 씁니다.
- Chromium을 못 찾을 때 오류 문구에 해결 방법을 넣었습니다.
- `requirements.txt`, `.gitignore`, README, 새 PC 세팅 가이드(`docs/SETUP_NEW_MACHINE.md`)를 추가했습니다.
- Chromium 찾기 단위 테스트를 추가했습니다.

## 1.0.0 - 2026-12-19

공홈 임시채팅 기본화.

- Gemini 웹 호출을 기본으로 임시채팅으로 엽니다. 최근 채팅 목록에 기록이 쌓이지 않습니다.
- `review`, `image`에 `--no-temp-chat`(일반 저장 채팅 사용)을 추가했습니다.
- Deep Research는 임시채팅 도구 메뉴에 없어서 일반 새 채팅으로 자동 폴백합니다. 이미지 생성은 보내기 전에 도구 메뉴를 확인하고, 없으면 일반 새 채팅으로 바꿉니다.
- 결과에 `temporary_chat`, `temporary_chat_fallback_reason`, `conversation_fetchable`을 추가했습니다. 임시채팅의 `conversation_url`은 `null`입니다.
- Deep Research가 "연구 시작"을 누르지 않고 조사 계획만 반환하던 문제를 고쳤습니다. 계획 작성 중 보이는 중지 버튼을 시작으로 잘못 판단하던 것이 원인이었습니다.

## 0.9.0 - 2026-12-18

운영본 기능 정리(이 시점까지의 누적 기능).

- AI Studio 웹 새 채팅 경로와 `No API key selected` 가드(`paid_api_key_selected`로 유료 키 전송 차단)
- `--source auto|both|web|aistudio` 백엔드 선택과 AI Studio → 공홈 자동 폴백
- 멀티 계정 프로필(`--profile`, `--fallback-profiles`)과 `profiles` 명령
- Secret Shield(전송 직전 비밀값 자동 마스킹, `--no-secret-shield`로 해제)
- 감사 로그(`audit.jsonl`, 원문 미저장)와 중복 전송 방지 캐시(`--dedupe-window`, `--force`)
- 공홈 Deep Research 모드(`--mode deep-research`)
- 이미지 생성과 저장(`image`, `review --save-images`)
- 저장된 대화 다시 받기(`fetch`)와 전송 없는 자가 진단(`doctor`)

## 0.1.0 - 2026-12 중순(정확한 날짜 기록 없음)

- 영속 Chromium 프로필을 헤드리스 CDP로 조종해 Gemini 웹 새 채팅에서 리뷰를 받는 첫 버전
- `login-open`, `login-close`, `status`, `review` 명령
