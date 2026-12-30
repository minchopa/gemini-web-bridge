# 브라우저 백엔드 참조 문서

처음이라면 [README](../README.md)부터 보세요. 이 문서는 브라우저 자동화(`--source aistudio`, `web`, `both`, `auto`)의 동작과 모든 옵션·결과 필드를 설명합니다. 브라우저 방식은 Google 약관에 걸릴 수 있으니 쓰기 전에 README의 "백엔드 고르기"를 읽으세요.

Gemini 웹(gemini.google.com)과 AI Studio 웹(aistudio.google.com)을 헤드리스 Chromium으로 조종해, 매 호출마다 새 채팅에서 코드리뷰·교차 검수·Deep Research·이미지 생성을 하고 결과를 JSON 한 개로 돌려주는 CLI 브릿지입니다. 종량제 API 키 없이 로그인된 웹 계정(구독·무료 한도)만 씁니다.

Orca의 리뷰 전용 봇(예: 웹미니)이 이 CLI를 호출하는 용도로 만들었고, 새 PC 세팅 절차는 [SETUP_NEW_MACHINE.md](SETUP_NEW_MACHINE.md)에 있습니다. 변경 이력은 [CHANGELOG.md](../CHANGELOG.md)에 따로 둡니다.

## 구성

| 파일 | 역할 |
| --- | --- |
| `gemini_web_bridge.py` | 브릿지 본체(Python 3.11 이상, 외부 의존성은 `websockets`뿐) |
| `gemini_web_bridge_api.py` | 공식 Gemini API 백엔드 |
| `gemini_web_bridge_diff.py` | `review-diff`의 git diff 수집과 프롬프트 |
| `gemini_web_bridge_mcp.py` | MCP 서버(선택 의존성 `mcp`) |
| `gemini_web_bridge_tasks.py` | MCP의 작업 맡기기(`task_*`)와 작업 프로세스 |
| `gemini-web-bridge` | 저장소 안 `.venv`의 파이썬으로 본체를 실행하는 래퍼 |
| `tests/` | 브라우저와 네트워크 없이 도는 테스트 |
| `requirements.txt` | 파이썬 의존성 |

실행 중에 만들어지는 `profiles/`(브라우저 프로필·쿠키·감사 로그·응답 캐시), `tasks/`(맡긴 작업의 상태와 결과)와 `chromium-*/`는 `.gitignore`로 제외되어 저장소에 올라가지 않습니다.

## 아키텍처

### 동작 방식

1. 프로필 폴더(`profiles/gemini/browser-profile`, 추가 계정은 `profiles/gemini-<별칭>/browser-profile`)로 Chromium을 헤드리스로 띄우고 CDP(DevTools 프로토콜)로 붙습니다. 로그인 창(`login-open`)이나 `--keep-browser`로 남겨 둔 브라우저가 있으면 거기에 새 탭만 엽니다. 호출이 끝나면 브릿지가 띄운 브라우저를 닫습니다.
2. 매 호출마다 새 탭에서 빈 새 채팅을 엽니다. 기존 대화를 이어 쓰지 않습니다(컨텍스트 격리).
3. 모델을 고르고 프롬프트를 한 번에 붙여넣어 보낸 뒤, 생성이 끝나고 답변이 몇 번 연속 같아질 때까지 기다렸다가 JSON으로 출력합니다. AI Studio 답변은 마크다운입니다. 공홈 답변도 코드 펜스와 언어, 표, 제목, 목록, 굵게, 수식 원문을 마크다운으로 복원합니다(`reply_format: "markdown"`). 복원하지 못하면 화면에 보이는 글자 그대로 돌려주고 `reply_format: "text"`입니다. 완료 판정과 `partial_reply`는 화면 글자를 씁니다.
4. 같은 계정 폴더 단위로 잠금 파일을 써서 동시 호출을 막습니다(`busy`). 기다리게 하려면 아래 `--lock-wait`를 씁니다.

### 모델 확인

모델을 고른 뒤 모델 버튼의 이름을 다시 읽습니다. 비활성 항목은 고르지 않습니다. 원하는 모델이 아니면 `model_fallback: true`와 `model_fallback_reason`을 알리고, 답이 끝난 뒤 버튼에 보이는 이름을 `answered_model`, 고른 것과 다르면 `model_changed: true`로 알립니다. `--strict-model`을 붙이면 고른 것을 확인하지 못할 때 아무것도 보내지 않고 `model_unavailable`로 끝냅니다. 중복 판정으로 캐시 답변을 다시 쓸 때도 모델을 확인한 답(`model_verified: true`, `model_fallback: false`)만 씁니다. 아니면 다시 보내지 않고 `model_unavailable`(`reason: cached_reply_from_another_model` 또는 `cached_reply_model_unverified`)이며, 새로 보내려면 `--force`를 씁니다.

### 답변 완료 판정

- 중지 버튼이 사라지고 글이 몇 번 연속 같으면 끝으로 봅니다. 페이지의 답변 끝 표시가 없으면 더 오래 기다리고 `complete: false`입니다.
- 사용자 턴, 답변 본문, 첨부 칩 안의 버튼은 중지 버튼으로 보지 않습니다. 입력 영역 밖에서는 이름이 40자 이하인 버튼만 봅니다.
- 20초 넘게 걸린 답에서 중지 버튼이 한 번도 보이지 않으면 `stop_signal_seen: false`, 경고 `stop_signal_not_seen`, `complete: false`입니다. 끝 표시가 있는데 중지 버튼이 계속 보이면 답을 돌려주되 `stop_signal_stuck`, `complete: false`입니다.
- 탭이 죽거나 연결이 끊기면 `--wait`를 다 쓰지 않고 `page_crashed`로 끝냅니다. 이미 보낸 뒤라면 마지막으로 본 글을 `partial_reply`에 남깁니다.

### 잠금 대기와 재시도

- `--lock-wait SECONDS`(`review`, `image`, `review-diff`, `fetch`, 기본 0): 같은 프로필의 다른 호출이 끝나기를 기다립니다. 기다린 시간은 `lock_waited_s`입니다. MCP 서버는 기본 120초이며 `mcp --lock-wait`로 바꿉니다.
- `busy`의 `detail`에는 잠금을 쥔 명령, PID, 시작 시각이 있습니다(`web-bridge.lock.json`).
- 같은 요청이 이미 전송 중이라 생긴 `busy`는 기다리지 않습니다(중복 전송 방지).
- `--retries N`(`review`, `image`, 기본 1): 보내지 않은 것이 확실한 일시 실패(`page_not_ready`, `new_chat_failed`, `input_missing`, `temporary_chat_lost`, `page_crashed`, `browser_crashed`)만 새 탭으로 다시 시도합니다. 시도한 횟수는 `attempts`입니다.

### 전송만 하고 나오기(`--detach`)

`review --detach`는 전송이 확인되고 대화 주소(`/app/<id>`)가 생기면 답을 기다리지 않고 `status: "in_progress"`, `detached: true`, `complete: false`, `conversation_url`을 돌려줍니다. 답은 나중에 `fetch`로 읽습니다.

- Gemini 웹 전용입니다. `--source`를 생략하면 공홈을 쓰고, `aistudio`·`api`·`auto`·`both`를 직접 주면 `invalid_source`입니다(AI Studio는 탭을 닫으면 답을 잃습니다). `--save-images`와 함께 쓰면 `invalid_mode`입니다.
- 임시채팅에는 주소가 없으므로 일반 리뷰는 `--no-temp-chat`(`--temp-chat off`)을 함께 줘야 하고, 아니면 `invalid_temp_chat`입니다. Deep Research는 `require`만 거절합니다.
- Deep Research는 보낸 직후가 아니라 **Start research가 눌린 뒤**에 나옵니다.
- 주소가 끝내 생기지 않으면 평소처럼 답을 기다립니다.
- 같은 요청을 창 안에서 다시 부르면 다시 보내지 않고 `dedupe_cache_unverified`(`reason: detached`)와 `conversation_url`을 돌려줍니다.
- 탭을 닫아도 공홈이 답을 끝까지 만드는지는 실제 사이트에서 확인하지 못했습니다. `fetch` 결과의 `complete`를 확인하세요.

### `fetch`와 Deep Research 보고서 패널

공홈 대화에서 보고서 패널이 닫혀 있으면 보고서 카드나 "보고서 열기" 버튼을 눌러 연 뒤 읽습니다. 패널이 뜨기까지 최대 10초를 더 기다립니다. 보고서 카드를 눌렀는데 보고서가 보이지 않으면 채팅의 짧은 글을 `complete: false`, `status: "unconfirmed"`, 경고 `research_panel_not_read`로 돌려줍니다. 카드 이름은 실제 사이트에서 확인하지 못한 추정 선택자입니다. 보고서를 패널에서 읽었으면 `research_report: true`입니다. MCP `deep_research_result`는 이 표시가 없으면 `complete: false`, 경고 `research_report_not_found`로 돌려줍니다.

### 폴백 체인

`review --source auto --fallback-profiles sub1` 기준으로 다음 순서로 시도합니다.

1. `default` 프로필의 AI Studio 새 채팅, 사고 수준 Low(`No API key selected` 상태에서만 전송)
2. 실패하면 같은 프로필의 Gemini 웹(공홈)
3. 그래도 실패하면 `sub1` 프로필에서 1~2를 다시

`auto`는 `--model "네온 하이"`여도 AI Studio를 사고 수준 Low로 돌립니다. High는 답을 쓰기 전에 몇 분씩 생각하기 때문입니다. 결과의 `thinking_level`이 실제 수준, `requested_thinking_level`이 요청한 수준입니다. High가 필요하면 `--source aistudio`(공홈 폴백은 `--fallback-web` 추가)나 `--source both`를 쓰고 `--wait`를 600초 이상으로 잡으세요. `네온 미디엄`처럼 다른 수준을 적으면 `auto`도 그대로 따릅니다.

이 저장소 코드에 결함을 일부러 심어 비교한 결과입니다(2026-12-25, 입력마다 1~5회, 사이트 상태에 따라 달라질 수 있음).

| 입력(심은 결함) | AI Studio High | AI Studio Low | 공홈(사고 수준 높음) |
| --- | --- | --- | --- |
| 21KB(6개) | 162초, 6개 | 42~49초, 6개 | 18초, 5~6개 |
| 44KB(8개) | 193~200초, 8개 | 45~49초(5회 중 1회는 122초), 7개 | 17~19초, 4개 |
| 86KB(18개) | 214초, 17개 | 59~71초, 15~16개 | 20~22초, 7~8개 |

이미 전송된 뒤의 타임아웃(`sent_timeout_no_duplicate`)이나 그 밖의 실패(`sent_no_duplicate`), 이미지 요청 실패처럼 다시 보내면 중복 전송이 되는 경우에는 폴백하지 않고 그대로 보고합니다. AI Studio에 유료 API 키가 선택되어 있으면 `paid_api_key_selected`로 전송을 막습니다.

### 공홈 임시채팅 기본화

Gemini 웹 호출은 기본으로 임시채팅(Temporary Chat)으로 엽니다. 계정의 최근 채팅 목록에 기록이 쌓이지 않고, 이전 대화 개인화도 섞이지 않습니다.

- 결과 JSON의 `temporary_chat`이 실제 사용 여부, `temporary_chat_fallback_reason`이 일반채팅으로 바꾼 사유입니다.
- `--temp-chat prefer`(기본)는 켤 수 없으면 일반 새 채팅으로 보냅니다. `require`는 아무것도 보내지 않고 `temporary_chat_unavailable`로 끝냅니다. `off`와 `--no-temp-chat`은 일반 채팅입니다. 기본값은 환경변수 `GEMINI_BRIDGE_TEMP_CHAT`로 바꿀 수 있고, 세 값이 아니면 `invalid_temp_chat`입니다.
- `require`는 공홈에서만 지킬 수 있습니다. `--source auto`는 공홈으로 보내고, `aistudio`·`api`·`both`나 `--fallback-web`을 함께 쓰면 거절합니다. `review`의 기본 백엔드는 `aistudio`이므로 `--source web`이나 `--source auto`를 함께 주세요. Deep Research와 이미지 도구를 임시채팅에서 켤 수 없어도 일반 채팅으로 바꾸지 않습니다.
- 전송 직전에 상태를 다시 읽어 꺼져 있으면 `temporary_chat_lost`로 멈춥니다. 보낸 뒤 `/app/<id>` 주소가 생기면 저장된 것이므로 `temporary_chat: false`, 사유와 경고 `temporary_chat_not_kept`입니다.
- Deep Research는 임시채팅 도구 메뉴에 없으므로 자동으로 일반 새 채팅에서 실행됩니다(`deep_research_unavailable_in_temporary_chat`).
- 이미지 생성은 도구 메뉴의 이미지 만들기를 켜고 보냅니다. 임시채팅에서 켤 수 없으면 일반 새 채팅으로 바꿔 다시 켭니다(`image_tool_unavailable_in_temporary_chat`).
- 임시채팅에는 `/app/<id>` 주소가 없어서 `conversation_url`은 `null`, `conversation_fetchable`은 `false`입니다. 나중에 `fetch`로 다시 받아야 하는 긴 작업은 `--no-temp-chat`을 쓰세요.
- Google 안내에 따르면 임시채팅도 Google 쪽에 약 2개월 보관됩니다.
- AI Studio는 저장하지 않으면 기록이 남지 않으므로 이 동작과 무관합니다.

### 이미지 도구와 옵션

`image`와 `review --save-images`는 공홈의 `+`(업로드 및 도구) → 이미지 만들기를 켜고, 입력창에 이미지 칩이 보이는 것을 확인한 뒤에만 보냅니다. 한국어와 영어 화면을 지원합니다.

| 옵션 | 값 | 공홈 이름 |
| --- | --- | --- |
| `--aspect-ratio` | `1:1`, `9:16`, `3:4`, `4:3`, `16:9` | 가로세로 비율 |
| `--image-format` | `image`, `gif` | 형식 |
| `--resolution` | `1k`, `2k` | 해상도 |

- 생략한 옵션은 건드리지 않으므로 공홈 기본값을 씁니다.
- 공홈은 GIF를 고르면 해상도와 일부 비율(2026-12-25 기준 `1:1` 포함)을 막습니다. 이런 조합은 보내지 않고 오류로 끝냅니다.
- 전송 직전에 도구와 옵션을 화면에서 다시 읽습니다. 결과의 `image_tool_active`와 `image_options`가 그 값이며, `null`은 공홈 기본값입니다.
- 시간이 다 돼도 화면에 불러온 이미지가 있으면 저장하고 `ok: true`, `complete: false`, 경고 `image_wait_timed_out`입니다.
- 저장한 이미지마다 `method`(`kept` 페이지가 보여 준 원본, `fetch` 다시 받음, `canvas` 다시 그림)와 `reencoded`가 있습니다. 다시 그린 것이 있으면 `image_reencoded`, `--resolution`과 긴 변이 맞지 않으면 `image_resolution_mismatch` 경고입니다.
- 도구를 켜지 못하면 `image_tool_unavailable`(`reason`에 이유), 옵션을 고르지 못하면 `image_option_unavailable`(`image_option`에 옵션 이름, 알 수 있으면 `available`에 지금 고를 수 있는 값)로 끝냅니다. 둘 다 전송 전이라 `--fallback-profiles`가 있으면 다음 프로필로 넘어갑니다.
- 이미지를 저장하지 않는 호출에 옵션을 주면 `invalid_image_option`입니다.

### Secret Shield

전송 직전에 프롬프트와 시스템 지시문에서 비밀값처럼 보이는 문자열을 `[REDACTED:종류]`로 바꿉니다. 대상은 OpenAI·Anthropic·GitHub·GitLab·Google·AWS·Slack·Stripe·Hugging Face·Groq·SendGrid·Vault·DigitalOcean·Telegram 키, JWT, PEM 개인키(BEGIN이나 END 줄이 잘린 것과 소문자 포함), 비밀 이름이 붙은 값(`KEY=값`, JSON·YAML의 `이름: 값`, 코드의 문자열과 기본값, `--password 값`, XML), URL 안 자격증명과 토큰, `Authorization`·`Cookie`·`X-Api-Key` 헤더 등입니다. 따옴표 없는 `이름: 값`은 코드와 구분하기 어려워, 줄 전체가 그 형식이거나 값에 숫자가 있을 때만 가립니다. 공백이 든 따옴표 없는 값은 네 글자씩 네 묶음인 Google 앱 비밀번호만 가립니다. `getToken(x)`나 `settings.api_key` 같은 코드는 남깁니다. 가린 뒤에도 개인키 조각이 보이면 `private_key_found`나 `attachment_private_key`로 멈춥니다. 기본으로 켜져 있고 `--no-secret-shield`로 끌 수 있습니다. 결과 JSON에 `secrets_masked`(개수)와 `masked_types`가 붙습니다. 이것은 안전망일 뿐이니 보내기 전에 직접 비밀값을 빼는 것이 원칙입니다.

### 파일 첨부

`review --attach <파일>`은 긴 코드·문서를 입력창에 붙여넣지 않고 파일로 올립니다. 여러 개면 `--attach`를 반복합니다(최대 10개, 파일당 20MB). AI Studio와 공홈 모두 페이지의 파일 입력에 CDP `DOM.setFileInputFiles`로 넣고, 모든 파일의 업로드가 끝난 것을 확인한 뒤에만 프롬프트를 보냅니다.

- UTF-8 텍스트·코드 파일만 됩니다. 이미지·PDF 같은 바이너리는 안의 비밀값을 가릴 수 없어서 `attachment_not_text`로 막습니다(`--no-secret-shield`여도 같습니다).
- 첨부에도 Secret Shield를 적용합니다. 원본은 올리지도 고치지도 않고, 가린 사본(권한 0600, 원래 파일 이름)을 임시 폴더에 만들어 올린 뒤 성공·실패와 관계없이 지웁니다. 강제 종료(SIGKILL)로 남은 사본은 다음 첨부 때 지웁니다.
- 파일을 못 쓰면 전송 전에 멈춥니다: `attachment_not_found`, `attachment_not_a_file`, `attachment_unreadable`, `attachment_too_large`, `attachment_empty`, `attachment_not_text`, `attachment_invalid_name`, `attachment_sensitive_name`, `attachment_symlink`, `too_many_attachments`. 오류에는 파일 이름만 나오고 내용은 나오지 않습니다.
- 인증 정보가 든 파일로 보이는 이름은 `--no-secret-shield`여도 `attachment_sensitive_name`으로 막습니다: `.env`, `.env.*`, `*.env`, `id_rsa` 같은 SSH 개인 키, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `cookies.json`, `session.json`, `secrets*`, `*cookies*`, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `.envrc`, `.pgpass`, `*.ppk`, `credentials`, `*credentials.json`, `service-account*.json`, `client_secret*.json`, `secret.txt`, `*.tfstate`, `*.tfvars`, `*.jks`, `*.kdbx`, `.htpasswd`, `auth.json`, `kubeconfig`, `.kube/config`, `.docker/config.json` 등. `review-diff`와 MCP의 `ask_gemini`도 같은 목록을 쓰며 폴더 이름에도 적용합니다. 대소문자는 가리지 않습니다. `secrets.py`, `cookies.ts`, `.env.example`도 막히므로 필요하면 다른 이름으로 복사해 첨부하세요.
- 이름에 줄바꿈 같은 제어문자가 있으면 `attachment_invalid_name`, 심볼릭 링크면 `attachment_symlink`로 막습니다. 상위 폴더가 링크인 것은 괜찮습니다. 일반 파일인지는 연 파일에서 확인하고 바로 그 파일에서 읽으므로, 검사 뒤에 경로를 바꿔치기해도 다른 파일이 올라가지 않습니다(Windows에는 링크를 따라가지 않고 여는 옵션이 없어 열기 직전에만 링크를 검사합니다).
- 사이트가 파일을 안 받으면 `attachment_rejected`, `attachment_upload_timeout`, `attachment_input_missing`입니다. 아직 보내기 전이므로 폴백 체인은 다음 순서로 넘어갑니다.
- AI Studio는 계정에서 처음 파일을 올릴 때 업로드 권리와 데이터 활용에 대한 확인 창을 띄웁니다. 계정 주인이 판단할 동의라서 브릿지는 누르지 않고 `attachment_consent_required`를 돌려줍니다. 쓰려면 `login-open`으로 AI Studio를 열어 아무 파일이나 한 번 첨부하고 내용을 읽은 뒤 직접 확인하세요. `--source auto`면 그 전에도 공홈으로 넘어갑니다.

### 브라우저 수명과 메모리 상한

- 새로 만드는 프로필 폴더는 소유자만 열 수 있습니다(0700, Linux·macOS). 이미 있는 폴더의 권한은 바꾸지 않습니다.
- 브라우저에는 `GEMINI_API_KEY`처럼 이름이 비밀값으로 보이는 환경변수를 넘기지 않습니다.
- 헤드리스 Chromium은 호출이 끝나면 자식 프로세스와 crashpad까지 닫습니다. `timeout` 같은 도구가 보내는 SIGTERM, SIGHUP, Ctrl+C를 받아도 닫고 임시 파일을 지운 뒤 `interrupted`와 종료 코드 128+신호 번호로 끝냅니다(Linux·macOS). Linux에서는 브릿지가 SIGKILL로 죽어도 브라우저가 같이 종료됩니다.
- 예전 버전이나 비정상 종료가 남긴 헤드리스 브라우저를 발견하면 재사용하지 않고 닫은 뒤 새로 띄웁니다. 로그인 창은 닫지 않습니다.
- 남은 브라우저를 강제 종료할 때는 소유자와 시작 시간이 기록과 같은 프로세스에만 신호를 보냅니다. Linux에서는 pidfd로 대상을 고정해, 그사이 같은 PID를 받은 다른 프로세스를 건드리지 않습니다. 시작 시간 기록이 없으면 강제 종료하지 않습니다. macOS는 시작 시간을 기록하지 않으므로 CDP로 닫기만 하고, Windows는 저장해 둔 브라우저 id가 응답할 때만 `taskkill`을 씁니다.
- 연속 호출에서 시작 시간을 아끼려면 `--keep-browser`를 씁니다. 마지막 호출 뒤 `--idle-timeout`초(기본 300) 동안 쓰지 않으면 저절로 닫힙니다. 바로 닫으려면 `login-close`를 실행합니다. 남아 있는 동안에는 `--keep-browser` 없는 호출도 그 브라우저를 씁니다.
- Linux에서 systemd 사용자 세션이 있으면 `systemd-run --user --scope`로 메모리 상한을 겁니다. 기본 2500MB이고 `--memory-max-mb` 또는 `GEMINI_BRIDGE_MEMORY_MAX_MB`로 바꾸며 `0`이면 끕니다. 상한을 스왑으로 우회하지 못하게 스왑도 막습니다. 넘으면 브라우저만 종료되고 호출은 기다리지 않고 `browser_memory_limit`로 끝납니다.
- 상한을 걸 수 없는 환경에서는 그냥 실행하고 결과의 `browser_memory_limit`에 `unavailable`로 알립니다. Chromium은 세션 버스가 있으면 자기 scope로 옮겨 가 상한을 벗어나므로, 상한을 걸 때는 Chromium에만 버스 주소를 막고 실행 뒤 실제 적용 여부를 확인합니다.
- 헤드리스 실행에는 V8 힙 상한(1024MB), 렌더러 프로세스 수 제한, 확장·백그라운드 통신·동기화 끄기 플래그를 씁니다. 로그인 창에는 쓰지 않습니다.
- 헤드리스 시작에 실패하면 `browser_start_failed`이고, 원인을 알면 `reason`(`sandbox_unavailable`, `missing_libraries`, `profile_in_use`)을 붙입니다. 비정상 종료가 남긴 `SingletonLock`·`SingletonSocket`·`SingletonCookie` 때문일 수 있으면, 쓰는 프로세스가 없는 것을 확인하고 지운 뒤 한 번 더 시도합니다(Linux·macOS).
- 없는 `--profile` 이름은 `no_profile`이며 폴더를 만들지 않습니다.

### 감사 로그와 중복 전송 방지

- 감사 로그는 5MB가 넘으면 `audit.jsonl.1`로 넘기고 새로 씁니다(직전 파일 하나만 보관). 중복 판정은 두 파일을 모두 읽습니다. 어느 중복 판정 창보다도 오래된 캐시 답변은 다음 호출 때 지웁니다.
- 모든 호출은 `profiles/gemini/audit.jsonl`(권한 0600)에 기록을 시도합니다. 프롬프트 원문은 저장하지 않고 SHA-256과 길이만 남깁니다. 첨부는 개수, 파일 이름, 크기, 가린 뒤 내용의 SHA-256을 남깁니다. 답변은 길이와 완료 확인 여부만, 폴백은 사유와 단계별 소요 시간을 남깁니다. 기록에 실패해도 이미 끝난 전송 결과는 그대로 반환하며 자동으로 다시 보내지 않고, 결과 JSON의 `record_warnings`와 stderr 경고로 기록 실패를 알립니다.
- 같은 프롬프트, 같은 시스템 지시(마스킹 후 해시), 같은 첨부 파일(이름과 가린 뒤 내용), 같은 모드·백엔드, 같은 요청 모델(`--model`, 대소문자·공백·기호 차이는 무시)로 짧은 시간 안에 다시 부르면 브라우저를 띄우지 않고 캐시된 성공 결과를 돌려줍니다(`deduped: true`). 기본 창은 일반 60초, Deep Research 3600초이고 `--dedupe-window 0` 또는 `--force`로 끕니다. 캐시 저장에 실패해도 응답은 그대로 반환하고 자동 재전송하지 않으며 stderr와 `record_warnings`로 알립니다.
- 성공한 전송마다 `request_id`를 만들어 감사 기록과 캐시 파일에 같이 남깁니다. 중복 판정 때는 창 안의 가장 최근 성공 기록과 캐시의 `request_id`가 일치할 때만 캐시 답변을 돌려줍니다. 캐시가 없거나 손상됐거나 다른 요청의 것이면(예: 캐시 교체 실패 뒤 옛 캐시가 남은 경우) 이전 답을 돌려주지도, 자동으로 다시 보내지도 않고 `dedupe_cache_unverified` 오류와 `reason`(`missing`, `corrupt`, `mismatch`, `cache_legacy`, `audit_legacy`, `skipped`, `detached`, `audit_missing`, `audit_corrupt`, `audit_unmatched`)을 반환합니다. 이전 대화를 확인한 뒤 다시 보내려면 `--force`를 씁니다.
- 보냈지만 쓸 수 있는 답을 받지 못한 요청(시간 초과, 연결 끊김 등)과 전송 버튼을 누른 뒤 보냈는지 확인하지 못한 요청도 창 안에서는 다시 보내지 않고 `dedupe_cache_unverified`(`reason: unanswered`)로 멈춥니다. 대화 주소가 있으면 `conversation_url`에 넣으므로 `fetch`로 늦은 답을 받을 수 있습니다. 전송 전 실패와 사이트가 거절한 요청(사용 한도 초과 등)은 바로 다시 보낼 수 있습니다.
- 판정부터 기록까지 요청별 잠금(`request-<해시>.lock`)을 잡습니다. 같은 요청을 동시에 여러 번 부르면 하나만 보내고 나머지는 `busy`로 끝나며, 다른 프로필로 넘어가지 않습니다. 이미지 요청에는 쓰지 않습니다. `--force`와 `--dedupe-window 0`은 이 판정을 건너뜁니다.
- 강제 종료(SIGKILL)된 호출은 기록을 남기지 못하므로 다시 부르면 또 보낼 수 있습니다.
- 감사 로그가 없거나 손상됐거나 해당 기록이 빠졌는데 창 안에 쓰인 캐시 파일이 있으면, 이미 보낸 요청을 대조할 수 없으므로 다시 보내지 않고 같은 오류(`audit_missing`, `audit_corrupt`, `audit_unmatched`)로 멈춥니다.
- 빈 답·오류성 답·`complete: false`인 답처럼 재사용할 수 없는 성공(`source both`에서 한쪽 답만 그런 경우 포함)도 실제로 전송된 것이므로 창 안에서는 다시 보내지 않고 `skipped`로 멈춥니다. 이때 캐시에는 답 없이 전송 사실만 남깁니다. 창이 지나면 다시 보낼 수 있습니다. `--save-images` 요청은 중복 판정을 하지 않으며 일반 텍스트 요청의 판정에도 쓰이지 않습니다.
- 이전 버전이 만든 `request_id`나 `model` 없는 캐시·감사 기록은 모델과 상관없이 재사용도 재전송도 하지 않고 같은 오류(`cache_legacy`, `audit_legacy`)로 처리합니다. 창이 지나면 저절로 풀립니다.

### Google 차단 화면

`/sorry/` 주소나 사람이 풀어야 하는 CAPTCHA가 보이면 `google_blocked`로 끝냅니다. 그 뒤 1시간은 `review`, `image`, `review-diff`, `fetch`, `status`, `doctor`와 맡긴 작업이 브라우저를 열지 않고 같은 오류로 끝나며, 남은 시간은 `blocked_for_s`와 `retry_after_s`입니다. 프로필끼리 공유하고, `--retries`와 보조 계정 폴백도 멈춥니다. `--source api`는 영향을 받지 않습니다.

`login-open`은 쓸 수 있으니 창에서 상태를 직접 확인할 수 있습니다. 풀린 것을 확인했다면 브릿지 폴더의 `google-blocked.json`을 지우면 바로 다시 쓸 수 있습니다. 실제 차단은 겪어 보지 않아 가짜 페이지로만 시험했습니다.

### 작업 맡기기(MCP `task_*`)

`task_start`는 작업마다 별도 프로세스를 띄우고 작업 번호(`task.id`)를 바로 돌려줍니다. 정상 환경에서는 2초 안이며, 컴퓨터가 몹시 바쁘거나 systemd가 응답하지 않으면 더 걸릴 수 있습니다. 프로세스는 MCP 서버의 자식이 아니고 Linux에서는 systemd 범위도 따로 써서, 서버나 터미널이 꺼져도 끝까지 갑니다. 컴퓨터를 끄거나 로그아웃하면 멈출 수 있습니다.

| `task.status` | 뜻 |
| --- | --- |
| `queued` | 차례를 기다림. `tasks_ahead`는 앞에 남은 작업 수 |
| `running` | 브라우저를 열었거나 API를 부르는 중 |
| `done`, `failed`, `cancelled` | 끝남. 기다리는 도구와 같은 결과 필드가 함께 옴 |

- 전송 여부는 `task.sent`(`no`, `yes`, `unclear`)입니다. 전송 버튼을 누르기 전에 `unclear`를 먼저 저장하므로, 프로세스가 죽어도 보냈을 수 있는지 알 수 있습니다. 죽은 작업은 `task_lost`로 끝나고 다시 보내지 않습니다.
- 브라우저를 쓰는 작업은 맡긴 순서대로 하나씩 처리합니다. `--source api` 작업은 기다리지 않습니다. 끝나지 않은 작업은 20개까지입니다(`task_queue_full`).
- 맡길 때 읽은 파일과 diff를 보냅니다. 차례를 기다리는 동안 고친 내용은 들어가지 않습니다.
- 내용이 똑같은 요청은 진행 중이거나 전송된 지 한 시간 안이면 앞선 작업을 돌려줍니다(`task.existing: true`). 전송 전에 실패한 작업은 그냥 다시 맡기면 됩니다. `again: true`는 끝난 작업을 무시하고 다시 보냅니다. 이미지도 같습니다.
- `task_cancel`의 `task.cancel`: `not_sent`(아무것도 보내지 않음), `already_sent`(전송됨. 답은 받지 않음), `send_unclear`, `already_finished`(이미 끝나 결과를 줌), `stopping`(아직 멈추는 중).
- `task_result`의 `wait`는 최대 50초입니다. 목록에는 같은 `--root`의 작업만 나오지만, 번호를 알면 다른 프로젝트 폴더에서도 결과를 읽고 취소할 수 있습니다. 중복 확인도 폴더를 가리지 않아서, 같은 질문이면 다른 폴더에서 맡긴 작업의 번호가 돌아올 수 있습니다.
- 프롬프트는 파이프로 넘기며 디스크에 쓰지 않습니다. 직접 준 `title`과 Gemini의 답은 브릿지 폴더의 `tasks/`(0700, 파일 0600)에 7일, 최대 200건 남고 다음 작업을 맡길 때 정리됩니다. 전송됐거나 불확실한 작업은 200건을 넘어도 한 시간은 지우지 않습니다.

## 설치

```bash
git clone <저장소 주소> ~/Projects/gemini-web-bridge
cd ~/Projects/gemini-web-bridge
uv venv .venv --python 3.12
uv pip install -p .venv -r requirements.txt
uv pip install -p .venv playwright
.venv/bin/python -m playwright install chromium
.venv/bin/python -m unittest discover -s tests
```

Chromium은 다음 순서로 찾습니다.

1. 환경변수 `GEMINI_BRIDGE_CHROME`에 적은 실행 파일
2. 데이터 폴더(기본은 저장소 폴더) 안의 `chromium-*/chrome-linux64/chrome`
3. Playwright 캐시(`PLAYWRIGHT_BROWSERS_PATH` 또는 `~/.cache/ms-playwright`)의 `chromium-*/chrome-linux64/chrome`

프로필·감사 로그는 저장소를 클론해서 쓰면 저장소 폴더에, pip나 uv로 설치하면 `$XDG_DATA_HOME/gemini-web-bridge`(기본 `~/.local/share/gemini-web-bridge`)에 둡니다. 다른 곳에 두려면 `GEMINI_BRIDGE_HOME`에 폴더를 지정합니다. Linux x86_64와 Windows 11(x64)에서 확인했습니다.

Linux에서는 Chromium 샌드박스를 기본으로 켭니다. 호스트가 샌드박스를 지원하지 않아 시작에 실패하면(`login-open`은 브라우저가 실행 직후 종료되는 경우도 감지합니다) 오류 메시지에 해결 방법이 나오며, 신뢰하는 환경에서만 `--no-sandbox` 또는 `GEMINI_BRIDGE_NO_SANDBOX=1`로 명시적으로 끌 수 있습니다. 이 옵션은 Linux에서만 적용되고, 이미 켜져 있거나 Linux가 아니면 다시 권하지 않습니다.

### Windows

Windows에서는 `pip install -e .`로 만들어지는 실행 파일 `gemini-web-bridge.exe`를 씁니다. 배치 파일(`.cmd`) 래퍼는 두지 않습니다. cmd.exe가 인자를 다시 해석해서 프롬프트 속 `"`·`&`·`|`·`%VAR%`가 명령 실행이나 환경변수 치환으로 바뀌기 때문입니다. `.exe`는 인자를 그대로 파이썬에 넘깁니다.

저장소가 Google Drive·OneDrive 같은 동기화 폴더에 있어도 쿠키와 가상환경이 클라우드로 올라가지 않도록, 기본 위치가 Linux와 다릅니다.

- 데이터 폴더(프로필·감사 로그·응답 캐시): `GEMINI_BRIDGE_HOME`이 없으면 `%LOCALAPPDATA%\gemini-web-bridge`, `LOCALAPPDATA`도 없으면 `%USERPROFILE%\AppData\Local\gemini-web-bridge`입니다. 저장소 폴더로는 내려가지 않습니다.
- Chromium: `chromium-*\chrome-win*\chrome.exe`를 데이터 폴더, 저장소 폴더, Playwright 캐시(`PLAYWRIGHT_BROWSERS_PATH` 또는 `%LOCALAPPDATA%\ms-playwright`) 순서로 찾습니다.
- 헤드리스 User-Agent는 설치된 Chromium 버전(`chrome-win64\<버전>.manifest`)으로 만듭니다.
- 잠금은 `msvcrt`로 합니다. 권한 0600 대신 `%LOCALAPPDATA%`의 기본 NTFS ACL(본인만 접근)에 맡깁니다. `doctor`의 `audit`은 감사 로그가 `%LOCALAPPDATA%` 안이면 `windows-acl`·`ok: true`이고, 밖이면 `windows-acl-unchecked`·`ok: false`입니다(ACL 자체는 읽지 않습니다).
- `login-open`에는 DISPLAY가 필요 없습니다.
- 프롬프트 파일과 표준입력은 UTF-8로 읽고 BOM은 지웁니다. UTF-8이 아니면 `invalid_prompt`로 멈춥니다. PowerShell 5.1에서 파이프로 넘길 때는 먼저 `$OutputEncoding = [Text.UTF8Encoding]::new($false)`를 실행하세요. 긴 프롬프트는 `--prompt-file`이 가장 안전합니다.

```powershell
py -3 -m venv "$env:LOCALAPPDATA\gemini-web-bridge\.venv"
$py = "$env:LOCALAPPDATA\gemini-web-bridge\.venv\Scripts\python.exe"
& $py -m pip install -r requirements.txt playwright
& $py -m pip install -e .
& $py -m playwright install chromium
& $py -m unittest discover -s tests
$gwb = "$env:LOCALAPPDATA\gemini-web-bridge\.venv\Scripts\gemini-web-bridge.exe"
& $gwb profiles
```

다른 프로그램에서 부를 때는 `gemini-web-bridge.exe`나 `python.exe gemini_web_bridge.py`를 인자 배열로 직접 실행하세요(셸을 거치지 않게).

## 로그인(계정마다 1회)

```bash
./gemini-web-bridge login-open --profile default
# 열린 Chromium 창에서 Google 계정에 직접 로그인하고 gemini.google.com, aistudio.google.com을 한 번씩 엽니다.
./gemini-web-bridge login-close --profile default
./gemini-web-bridge status --source both --profile default
```

Windows(PowerShell)에서는 이렇게 합니다.

```powershell
$gwb = "$env:LOCALAPPDATA\gemini-web-bridge\.venv\Scripts\gemini-web-bridge.exe"
& $gwb login-open --profile default
& $gwb login-close --profile default
& $gwb status --source both --profile default
```

보조 계정은 `--profile sub1`처럼 별칭을 바꿔 같은 절차를 반복합니다. Linux에서 `login-open`은 화면(DISPLAY)이 있는 데스크톱 세션에서 실행해야 합니다.

`login-open`은 브라우저를 띄운 뒤 2초 동안 곧바로 종료되는지 확인합니다. 바로 종료되면 `ok: false`, `error: browser_start_failed`와 함께 `reason`(`sandbox_unavailable`, `missing_libraries`, `no_display`, `profile_in_use`, `exited_immediately`), `exit_code`, 조치 안내를 돌려줍니다. Chromium의 stderr는 원인 판별에만 쓰고 결과에는 원문·경로·쿠키를 넣지 않습니다. 샌드박스 문제면 신뢰하는 환경에서만 `--no-sandbox` 또는 `GEMINI_BRIDGE_NO_SANDBOX=1`로 다시 실행하세요.

## 사용법

```bash
# 기본 코드리뷰: AI Studio → 공홈 → 보조 계정 순 폴백
./gemini-web-bridge review --source auto --fallback-profiles sub1 --prompt-file /tmp/review.txt --model "네온 하이" --wait 180

# 백엔드 지정, 교차 검수
./gemini-web-bridge review --source aistudio --prompt-file /tmp/review.txt --wait 600
./gemini-web-bridge review --source web --prompt-file /tmp/review.txt
./gemini-web-bridge review --source both --prompt-file /tmp/review.txt --wait 600

# 긴 코드·문서는 파일로 첨부
./gemini-web-bridge review "첨부한 코드를 리뷰해 주세요." --source auto --attach src/main.py --attach docs/spec.md

# 메모리 상한 변경, 브라우저를 10분 유휴까지 남겨 두고 연속 호출
./gemini-web-bridge review --prompt-file /tmp/review.txt --memory-max-mb 3000 --keep-browser --idle-timeout 600

# 공홈을 일반(저장되는) 채팅으로
./gemini-web-bridge review --source web --no-temp-chat --prompt-file /tmp/review.txt

# 임시채팅이 아니면 보내지 않기, 다른 호출이 끝나기를 2분까지 기다리기
./gemini-web-bridge review --source web --temp-chat require --lock-wait 120 --prompt-file /tmp/review.txt

# Deep Research(공홈, 기본 대기 600초)
./gemini-web-bridge review --mode deep-research --prompt-file /tmp/research.txt --wait 600

# 전송만 하고 나온 뒤 나중에 읽기
./gemini-web-bridge review --mode deep-research --detach --prompt-file /tmp/research.txt
./gemini-web-bridge review --detach --no-temp-chat --prompt-file /tmp/review.txt

# 이미지 생성 후 저장
./gemini-web-bridge image "흰 배경의 파란 원 아이콘" --out-dir ./out
./gemini-web-bridge image "해 질 녘 바다" --out-dir ./out --aspect-ratio 16:9 --resolution 2k

# 프로필 목록, 상태, 전송 없는 자가 진단, 저장된 대화 다시 받기
./gemini-web-bridge profiles
./gemini-web-bridge status --source web
./gemini-web-bridge doctor --profile default
./gemini-web-bridge doctor --deep --exit-code
./gemini-web-bridge fetch "https://gemini.google.com/app/<대화ID>" --wait 30
```

프롬프트는 인자, `--prompt-file`, 또는 `-`(표준입력)로 줄 수 있습니다. `--wait`의 기본값은 180초이고, `--source aistudio`(생략 시 기본)·`both`와 Deep Research는 600초입니다. AI Studio에는 `--system-instruction` 또는 `--system-file`로 시스템 지시문을 넣을 수 있습니다.

## 자가 진단(`doctor`)

`doctor`는 로그인, 입력창, 모델 버튼, API 키 선택 상태와 이 PC의 상태를 확인합니다. 아무것도 보내지 않습니다.

| 옵션 | 추가로 하는 일 |
| --- | --- |
| `--deep` | 실제 호출이 쓰는 스크립트로 임시채팅 켰다 끄기, 모델 메뉴, 도구 메뉴, 이미지 칩, 파일 입력, AI Studio의 Thinking Level·Run 버튼·시스템 지시문 버튼을 확인합니다. 보내기 버튼 확인용 초안은 입력했다가 지우며 전송하지 않습니다 |
| `--canary` | **공홈에 짧은 메시지 하나를 실제로 보내** 중지 버튼과 답변 끝 표시가 보이는지 확인합니다. 직접 고를 때만 합니다 |

- 항목은 `checks`에 `{id, ok, detail, fix}`로 나옵니다. `ok`가 `null`이면 건너뛴 것입니다. `summary`는 개수, `broken`은 실패한 `id` 목록입니다.
- `env.*` 항목은 Chromium, 떠 있는 브라우저, 남은 `Singleton*` 파일, 프로필 권한, 응답 캐시, 감사 로그를 봅니다. `audit_summary`에는 백엔드별 마지막 성공·실패 시각과 오류 코드 수가 있습니다.
- `--exit-code`를 함께 주면 `--deep`·`--canary`에서 `broken`이 있을 때도 1로 끝납니다.
- Deep Research 시작·보고서 패널처럼 전송해야 나타나는 화면은 확인하지 않습니다. 계정에 없는 도구도 실패로 나올 수 있습니다.

## 결과 JSON 읽기

`review`, `image`, `review-diff`, `fetch`, `status`, `doctor`와 MCP 도구의 결과는 [결과 스키마 v1](result.schema.json)(`./gemini-web-bridge schema`)을 따릅니다. 성공이든 실패든 `schema_version`, `ok`, `error`, `detail`, `source`, `used_source`, `mode`, `profile`, `sent`, `send_unclear`, `complete`, `deduped`, `timings`, `stage`, `retryable`, `retry_after_s`, `next_action`, `warnings`, `answered_model`, `model_changed`, `model_fallback_reason`이 항상 있고 값이 없으면 `null`입니다. 나머지 키는 명령과 상황에 따라 붙습니다.

| 필드 | 뜻 |
| --- | --- |
| `ok`, `complete` | 성공 여부와 답변 완료 여부. `ok: true`인데 `complete: false`면 페이지의 답변 끝 표시를 확인하지 못한 것이라 잘렸을 수 있음. Deep Research는 `true`를 주며, `fetch`는 끝 표시 없이 글이 한동안 그대로면 `status: unconfirmed`. `status`, `doctor`처럼 답이 없는 성공은 `null` |
| `retryable`, `retry_after_s` | 같은 호출을 그대로 다시 해도 되는지와 권장 대기 초 |
| `next_action` | `none`, `login_required`(`login-open`), `wait_and_retry`, `fetch_conversation`(`conversation_url`을 `fetch`), `use_force`(이미 보냈을 수 있음. 대화를 확인하고 필요하면 `--force`, 작업은 `again`), `fix_input`, `check_task`(작업이 진행 중. 나중에 `task_result`) |
| `stage` | 실패한 단계 |
| `warnings` | 성공·실패와 별개로 알아 둘 것의 코드 목록(`record_warnings` 포함) |
| `attempts`, `lock_waited_s` | 시도 횟수, 잠금을 기다린 초 |
| `answered_model`, `model_changed`, `model_fallback_reason` | 답한 뒤 확인한 모델, 고른 것과 다른지, 원하는 모델을 못 쓴 이유 |
| `system_instruction_applied` | 시스템 지시문을 넣었는지. 공홈에는 넣을 곳이 없어, 지시문을 줬는데 공홈이 답하면 `false` |
| `reply`, `reply_format` | 답변 본문과 형식(`markdown`, `text`) |
| `status`, `detached` | `--detach`와 `fetch`의 진행 상태(`in_progress`, `complete`, `stopped`, `unconfirmed`), 답을 기다리지 않고 나왔는지 |
| `model_verified` | 요청한 모델을 화면에서 확인했는지(`--strict-model`의 캐시 재사용 기준) |
| `checks`, `summary`, `broken`, `signals`, `audit_summary` | `doctor`의 점검 결과, `--canary`가 본 생성 신호, 백엔드별 기록 요약 |
| `partial_reply`, `still_generating`, `reply_ended` | 시간 초과 때 화면에 있던 글, 아직 생성 중이었는지, 페이지에 답변 끝 표시가 있었는지. 완성된 답이 아니며 잘렸을 수 있음 |
| `timings`, `fallback_timings` | 단계별 소요 초(`browser`, `page`, `setup`, `input`, `send`, `reply`, `close`, `total`). 실패하면 마지막 항목이 실패한 단계 |
| `fallback_partial_reply_len` | AI Studio가 답을 쓰다가 실패해 공홈으로 넘어갔을 때, 버린 부분 답의 글자 수 |
| `used_source`, `fallback_triggered`, `fallback_reason` | 실제 쓴 백엔드와 폴백 여부, 사유 코드(원문 오류는 넣지 않음) |
| `used_profile`, `profile_fallback_triggered` | 실제 쓴 계정 프로필 |
| `selected_model`, `model_fallback`, `thinking_level`, `requested_thinking_level` | 실제 고른 모델과 사고 수준, `auto`가 수준을 낮췄으면 원래 요청한 수준 |
| `temporary_chat`, `temporary_chat_fallback_reason` | 공홈 임시채팅 사용 여부와 사유 |
| `image_tool_active`, `image_options` | 이미지 요청에서 전송 직전에 확인한 이미지 도구 상태와 선택된 옵션(`null`은 공홈 기본값) |
| `conversation_url`, `conversation_fetchable` | 대화 주소(임시채팅이면 `null`) |
| `usage`, `finish_reason`, `http_status` | `--source api`의 토큰 수, 생성이 끝난 이유, 실패한 HTTP 상태 코드 |
| `diff` | `review-diff`가 보낸 파일(`files`), 뺀 파일과 이유(`excluded`), 리뷰하지 않은 새 파일(`untracked_not_reviewed`). 각각 100개까지이며 전체 개수는 `files_count` 등에 있음 |
| `deduped` | 캐시된 결과를 돌려줬는지 |
| `request_id` | 이 답을 만든 전송의 식별자(중복 판정 때 감사 기록·캐시와 대조) |
| `record_warnings` | 감사 로그·캐시 저장 실패 코드 목록(응답은 이미 처리됨) |
| `secrets_masked`, `masked_types` | Secret Shield가 가린 개수와 종류 |
| `attachments` | 올린 첨부의 이름, 크기, SHA-256(가린 뒤 기준) |
| `browser_memory_limit`, `browser_memory_max_mb` | 메모리 상한 적용 여부(`applied`, `disabled`, `unavailable`, `not_applied`)와 값 |
| `send_unclear` | 전송 버튼이 눌렸는지 알 수 없음. 보냈을 수 있으므로 다른 백엔드나 프로필로 다시 보내지 않음 |
| `error`, `reason`, `detail` | 실패 사유(`logged_out`, `busy`, `paid_api_key_selected`, `aistudio_rate_limited`(AI Studio 사용 한도 초과, `auto`면 공홈으로 넘어감), `timeout`, `empty_reply`(생각만 하고 본문 없이 생성이 끝난 경우 포함), `reply_stopped`(공홈이 답을 중간에 멈췄다고 표시함, 쓰다 만 글은 `partial_reply`), `input_mismatch`(입력창이 원문과 달라 보내지 않음), `browser_start_failed`, `dedupe_cache_unverified`, `browser_memory_limit`, `browser_crashed`, `interrupted`, `image_tool_unavailable`, `image_option_unavailable`, `attachment_*` 등)와 세부 원인 |

### 종료 코드

`review`, `image`, `status`, `doctor`, `fetch`는 예전처럼 실패해도 종료 코드가 0이고 JSON의 `ok`로만 알립니다. `--exit-code`를 붙이면 `ok`가 `false`일 때 1로 끝납니다. `review-diff`는 항상 그렇습니다. 신호를 받아 멈추면 128+신호 번호입니다.

### `--source api`의 오류

| `error` | 뜻 |
| --- | --- |
| `api_key_missing`, `api_auth_failed` | `GEMINI_API_KEY`가 없거나 거부됨(새 키는 1분쯤 401이 날 수 있음) |
| `api_rate_limited`, `api_payment_required` | 한도 초과, 결제 필요 |
| `invalid_model`, `api_model_not_found` | 모델 ID 형식이 틀리거나 없는 모델 |
| `api_blocked` | 안전 정책 등으로 답이 중단됨. 이유는 `finish_reason`이나 `detail` |
| `api_unreachable`, `api_request_failed` | 연결 실패, 그 밖의 오류 |

429, 500, 503은 답이 만들어지지 않은 것이므로 두 번까지 다시 시도합니다. 시간 초과나 연결 끊김은 이미 과금됐을 수 있어 다시 보내지 않습니다.

## 테스트

```bash
.venv/bin/python -m py_compile gemini_web_bridge.py
.venv/bin/python -m unittest discover -s tests -v
```

단위 테스트는 가짜 CDP 세션으로 돌아서 브라우저나 계정이 필요 없습니다. 실제 웹 화면은 Google이 수시로 바꾸므로, 화면이 바뀌면 `doctor`로 선택자 상태를 먼저 확인하세요.

## 주의

- 이 도구는 사용자가 직접 로그인한 본인 계정의 웹 화면을 자동으로 조작합니다. 각 서비스의 이용 약관과 사용 한도를 지켜 쓰세요.
- 계정 비밀번호나 쿠키를 코드·설정 파일에 넣지 마세요. 로그인은 항상 `login-open` 창에서 직접 합니다.
- `profiles/` 폴더에는 로그인 세션이 들어 있으니 다른 사람과 공유하거나 저장소에 올리지 마세요.
- 여러 사람이 각자 계정으로 나눠 쓰는 PC에서는 쓰지 마세요. 브라우저가 켜져 있는 동안 같은 PC의 다른 계정 사용자로부터 로그인 세션을 보호하지 못합니다. 혼자 쓰는 PC에서 쓰세요.
