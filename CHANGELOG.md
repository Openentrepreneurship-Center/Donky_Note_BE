# 변경 이력 (CHANGELOG)

모든 변경 내역을 날짜와 함께 기록합니다. 최신 항목이 위로 옵니다.

## 2026-07-21

### 요약 "다음 액션" 담당자 `[미정]` 과잉 표기 개선
- **배경**: 실제 요약 케이스(`summarize` request_id `7125ca9f28ca438aaf2c19cdeb6253d3`)에서, transcript에 담당자가 드러나 있는 액션이 `[미정]`으로 뭉개짐. 해당 스크립트는 화자가 "우리랑 나랑 하나씩 맡아서"라며 분담을 명시했는데도 담당자 미상으로 처리됨.
- **원인**: `common.py`의 "발화자 라벨(참석자N)을 실명으로 단정 금지 → 근거 없으면 [미정]" 규칙을 모델이 **"실명이 없다 = 담당자 없음 = [미정]"** 으로 과잉 적용. 발화자 라벨 자체가 유효한 담당자라는 점이 명시되지 않았음.
- **변경 파일**:
  - `app/prompts/common.py`: [인물·대상 식별] 규칙에, 실명만 특정 못 할 뿐 담당자가 드러나면 발화자 라벨(참석자N)을 담당자로 쓰고, "내가 할게"·"하나씩 맡자" 같은 분담 발화도 담당자로 잡으라고 명시. `[미정]`은 맡을 사람을 전혀 알 수 없을 때로 한정.
  - `app/prompts/planning.py`·`kpt.py`·`operations.py`·`solving.py`: 각 액션 섹션에 "담당자는 발화자 라벨(참석자N)이나 실명으로 적고, 여러 명 분담 시 모두 표기(예: [참석자1·참석자2]), 정말 드러나지 않을 때만 [미정]" 규칙 추가.
- **검증**: 프로덕션 모델(gpt-4.1)로 위 케이스 transcript를 동일 파이프라인(assemble_transcript → planning 프롬프트)으로 재요약 → 문제 액션이 `[미정]` → `[참석자1·참석자2] … 분담하여 수정 작업 진행`으로 개선됨 확인. 나머지 두 액션의 기존 담당자 표기는 유지.
- **배포 완료**: `donkey-note:latest` 재빌드 → `donkey-note-api` 컨테이너 교체(단일 워커, `--env-file .env`, 포트 `127.0.0.1:18080`, 롤백 태그 **`donkey-note:pre-assignee-fix`**). 배포 전 안전점검 — 실행 중 컨테이너 코드와 작업 트리를 직접 diff해 **차이가 프롬프트 5개 파일뿐**임을 확인(STT async 코드는 이미 프로덕션 반영 상태), requirements/env 드리프트 없음. 라이브 검증 — `https://note.donkey.ai.kr/health` 200, 배포 컨테이너 `/summarize`에 위 케이스 재호출 → **모든 액션 담당자 표기, `[미정]` 미출현** 확인.

## 2026-07-15

### 음성 URL 전사 엔드포인트 신설 — `POST /stt/transcribe-url`
- **배경**: 요청자(Supabase Edge Function)가 음성 파일 바이트를 멀티파트로 올리는 대신 **음성 파일 URL만 전달**하고, 센터 서버가 그 URL을 직접 다운로드해 전사하도록 요구. Edge Function이 대용량 바이트를 중계하지 않아도 됨.
- **범위**: **음성을 전달받는 방식만 다르고 이후는 기존과 완전히 동일.** 결과 조회는 기존 폴링 API(`GET /stt/results/{job_id}`) 그대로 사용하며, 결과 push 콜백은 만들지 않음. 기존 업로드 API(`POST /stt/transcribe`)는 무변경 유지(신규 엔드포인트 추가 방식).
- **URL 실패는 전용 에러 코드로 분리**: 음성을 받아오는 단계의 실패(요청자 조치 대상)와 전사 엔진 실패(우리 조치 대상)를 요청자가 구분할 수 있어야 함 → 폴링 응답에서
  - `502 AUDIO_DOWNLOAD_FAILED` — URL 만료·오타·권한·원본 서버 오류·연결 실패 (신설)
  - `413 AUDIO_FILE_TOO_LARGE` — 다운로드한 파일이 2GB 초과 (기존 코드 재사용, 업로드 경로와 동일 의미)
  - `500 TRANSCRIPTION_FAILED` — 음성은 정상 수신했으나 Clova 실패 (기존 의미 그대로 유지)
- **변경 파일**:
  - `app/services/transcriber.py`: `enqueue_transcription_from_url`(job 등록 후 즉시 job_id 반환), `_run_url_transcription`(백그라운드 워커: 다운로드 → 감사 로그 → 기존 `_run_transcription` 재사용), `_download_audio`(httpx 스트리밍), `_filename_from_url`, `_resolve_content_type`, `AudioDownloadError`, `AUDIO_DOWNLOAD_TIMEOUT_SECONDS`(기본 1800초). 실패 원인 구분자 `FAIL_AUDIO_DOWNLOAD/FAIL_AUDIO_TOO_LARGE/FAIL_TRANSCRIPTION`을 `_JobRecord.error_code`에 저장 → `fetch_transcription_result`가 원인별로 다른 예외를 다시 던짐.
  - `app/schemas.py`: `TranscribeUrlRequest`(`audio_url` 단일 필드). 응답은 기존 `TranscribeResponse` 재사용.
  - `app/main.py`: `POST /stt/transcribe-url` 신설. `ERROR_CODE_AUDIO_DOWNLOAD_FAILED` 추가 및 `/stt/results` 조회에 502/413 매핑. OpenAPI 설명에 두 전사 진입점 명시.
  - `app/services/audit_log.py`: `log_stt_result`에 `error_code` 필드 추가(S3 실패 로그에서 원인 구분).
  - `.env.example`: `AUDIO_DOWNLOAD_TIMEOUT_SECONDS` 추가.
- **설계 결정**:
  - **다운로드도 백그라운드**: 2GB까지 받을 수 있어 요청 스레드에서 받으면 응답이 막힘 → job 등록 후 즉시 job_id 반환. 그래서 URL이 잘못돼도 `POST /stt/transcribe-url` 응답 자체는 200이며, 실패는 폴링 시 위 에러 코드로 드러남.
  - **URL 검증 없음**(요청자 신뢰 전제, 협의된 결정). 단 2GB(Clova 파일 한도) 초과는 스트리밍 도중 중단해 메모리 방어. 서명 URL 대응 위해 파일명은 쿼리 제외한 경로에서 추출(퍼센트 디코딩).
  - **content-type**: 응답 헤더 우선, 없거나 "내용 미상"(`application/octet-stream` / S3의 `binary/octet-stream`)이면 확장자로 추정(Clova에 넘길 값 확보). ⚠️ 확장자 없는 키(UUID 등) + 스토리지가 content-type을 모르는 조합이면 `application/octet-stream`으로 Clova에 넘어감 → **URL의 키에는 확장자를 남기는 것을 권장**.
  - **URL은 스토리지 무관**: 단순 HTTP GET이라 Supabase 서명 URL / S3 presigned·퍼블릭 / CloudFront 모두 동작(검증 없음). 단 `s3://` 같은 비 HTTP 스킴은 불가(→ `AUDIO_DOWNLOAD_FAILED`). 리다이렉트는 따라감(`follow_redirects=True`).
  - 다운로드 단계의 예상 밖 예외도 `AUDIO_DOWNLOAD_FAILED`로 분류 — 아직 Clova에 넘기기 전이라 전사 실패로 보고하면 원인 오도.
  - 감사 로그(`log_stt_request`/`log_stt_audio`)는 다운로드가 끝나야 크기·포맷을 알 수 있어 업로드 경로와 달리 워커 안에서 호출.
- **검증**: 로컬 HTTP 서버로 **실제 파일 서빙 → 실제 다운로드** E2E(Clova만 가짜) 19종 통과 — 다운로드 바이트 일치(1MB), 한글·공백 파일명+쿼리스트링 URL에서 파일명 복원, content-type 해석, 기존 폴링 API로 completed·segments 조회, **404 URL → 502 AUDIO_DOWNLOAD_FAILED / 연결거부 → 502 / 한도초과 → 413 / Clova 실패 → 500 TRANSCRIPTION_FAILED 4종이 서로 구분됨**, `audio_url` 누락 시 422, **기존 업로드 API 회귀 없음**.
- **미결(기존과 동일한 제약)**: job store가 in-memory dict라 단일 워커 전제 유지.
- **배포 완료 (v0.3.0 → v0.4.0)**: `donkey-note:latest` 재빌드 → `donkey-note-api` 컨테이너 교체(단일 워커, `--env-file .env`, 롤백 태그 **`donkey-note:pre-url-api`**). 라이브(https://note.donkey.ai.kr) 검증 — OpenAPI에 `/stt/transcribe-url` 노출, `audio_url` 누락 422, 잘못된 URL → 502 `AUDIO_DOWNLOAD_FAILED`.
- **라이브 실전 왕복 성공**: 실제 음성 URL → 서버 다운로드 → Clova async 제출 → **콜백 수신(`result=SUCCEEDED`, segments=11) → completed**, 화자분리 5명 정규화 확인. 기존 업로드 API도 실호출 회귀 없음(completed, segments=11). S3 감사 로그 적재 확인(request/result/audio `source.mp3` 각 3건).

### ⚠️ 배포 중 발생·수정: `.env` 인라인 주석이 값에 섞여 async 전사 전면 실패
- **사고**: 신규 컨테이너를 `--env-file .env`로 띄웠더니 **모든 async(긴 파일) 전사가 Clova 400 `ERROR_REQUEST_PARAMETER: 잘못된 URL입니다`로 실패.** 원인은 코드가 아니라 환경변수 — `docker --env-file`은 **인라인 주석을 값의 일부로** 넘긴다. `CLOVA_CALLBACK_BASE_URL=https://note.donkey.ai.kr   # 배포 서버 공개 베이스 URL` → 값 전체가 URL로 들어가 Clova가 거부. 라이브 실전 테스트로 즉시 발견·복구(다운타임 중 sync 짧은 파일은 정상, async만 영향).
- **왜 사전 점검을 통과했나**: 배포 전 "기존 컨테이너 env vs .env" 드리프트 비교를 **주석을 떼고** 했음 → docker의 실제 해석과 다른 기준으로 비교해 오염을 못 봄. **교훈: env 비교는 배포 도구가 실제로 넘기는 값(`docker inspect`)으로 검증할 것.**
- **동일 계열 잠복 버그**: python-dotenv는 값이 비고 주석만 있으면(`KEY=   # 설명`) **주석 문자열 자체를 값으로** 읽는다. `.env.example`의 `CLOVA_CALLBACK_SECRET`이 이 상태였음 → 그대로 복사해 쓰면 콜백 시크릿 불일치로 **Clova 콜백이 403 거부되어 긴 파일 전사가 조용히 전부 실패**할 뻔함.
- **조치**: `.env`·`.env.example` 전 키의 인라인 주석을 윗줄로 이동(**값은 무변경** — dotenv 파싱 결과 동일함을 검증, 신규 컨테이너 env가 배포 전 운영 env와 16/16 일치 확인). `.env.example` 상단에 "값 뒤 같은 줄 주석 금지" 경고 추가. 두 파일 모두 dotenv 해석 == docker 해석임을 전수 검사로 확인.
- **후속 제안(미적용)**: `.env` 오염은 조용히 기본값 폴백으로 이어져 발견이 늦다(`CLOVA_UPLOAD_TIMEOUT_SECONDS=3600  # ...`은 float 파싱 실패 → 기본 1800으로 조용히 강등돼 있었음). 기동 시 필수 env 형식 검증(fail-fast) 추가 검토.

## 2026-07-14

### 요약 라우터 모델 gpt-4o-mini → gpt-4.1-mini (긴 전사 토큰 한계 방어)
- **배경**: `summarizer.py`는 전사 전체를 한 번에 LLM에 넣는다(청킹 없음). 82분 전사 실측 = 5만자/32.6K토큰(397토큰/분) → **5시간 환산 약 119K 토큰**. 라우터가 gpt-4o-mini(컨텍스트 128K)라 5시간이면 시스템 프롬프트·출력 여유까지 더해 **128K 초과 위험**(요약 gpt-4.1은 1M이라 무관).
- **변경**: `.env`/`.env.example` `OPENAI_ROUTER_MODEL=gpt-4o-mini → gpt-4.1-mini`(컨텍스트 1M, 저렴). 이제 라우터·요약 둘 다 1M → 5~6시간(약 12만 토큰)도 12%로 여유(약 25시간 분량까지).
- **검증**: 라이브(v0.3.0) `/summarize` 실호출 — 라우터 operations 분류·요약 정상 생성 확인.
- **후속(품질)**: 토큰은 들어가지만 초장문 1회 요약은 "lost in the middle"로 세부 누락 가능 → 3시간+는 구간별→계층 요약이 품질에 유리(별도 작업). Clova diarization 3인→9화자 과분리도 요약 품질 영향.

### STT Clova Speech 길이 기반 sync/async(callback) 분기 — 최대 6시간 녹음 지원
- **배경**: 4~5시간 회의녹음 지원 필요. 기존 `completion: "sync"`는 Clova 한계상 최대 2시간이고, 커넥션 장시간 유지(앞단 idle timeout) 문제로 긴 음성 처리 불가.
- **결정**: 파일 길이로 경로 분기. **30분 미만은 sync**(응답에 결과 인라인), **30분 이상·대용량·길이불명은 async**(최대 6시간). sync/async 모두 파일 하나를 통째로 넘기므로 화자분리 전역 일관(청크 분할·stitching 불필요). sync 임계 30분은 idle timeout 회피용 보수값(82분 파일 sync 처리 45초 실측 → 30분은 훨씬 짧아 안전).
- **⚠️ 실인증 검증으로 설계 교정(중요)**: 최초엔 async를 "제출→token→폴링으로 결과 수신"으로 구현했으나, **실제 Clova로 검증한 결과 폴링으론 결과를 못 받음**을 확인. `GET /recognizer/{token}`은 상태만 주고 segments는 항상 빈 배열, async submit은 `callback` 또는 `resultToObs` 필수(둘 다 없으면 400). → **callback 방식으로 전면 재설계.** 실측 안 했으면 전 async 요청이 빈 결과로 나갈 뻔함.
- **async(callback) 흐름**: 제출 시 `callback={공개URL}/stt/clova-callback?jobId=..&secret=..` 지정 → Clova가 완료 시 그 URL로 결과(segments) POST → 신설 webhook이 정규화 후 job 완료 저장. 클라이언트는 여전히 `GET /stt/results/{job_id}` 폴링(계약 유지). 장시간 백그라운드 폴링 스레드 없음.
- **변경 파일**:
  - `app/services/clova_client.py`: `transcribe_sync`(인라인 결과) / `submit_async`(callback 지정 후 token 반환) / `build_transcription`(sync·callback 공통 정규화) / `use_sync`(길이·용량 판정) / `callback_config`. 폴링 로직·`ClovaTimeoutError` 제거.
  - `app/services/transcriber.py`: `_run_transcription`가 `use_sync`로 분기 — sync는 즉시 완료, async는 `submit_async`(callback URL 구성) 후 processing 유지. `complete_from_callback` 추가(Clova callback 수신 처리). `_JobRecord.token` 추가.
  - `app/main.py`: `POST /stt/clova-callback` webhook 신설(OpenAPI 미노출, secret 검증). 클라이언트용 API는 무변경.
  - `requirements.txt`: `mutagen==1.47.0` 추가(디코딩 없이 메타데이터로 길이 추출, ffmpeg 불필요).
  - `.env.example`: `CLOVA_SYNC_MAX/TIMEOUT_SECONDS`, `CLOVA_DETECT_MAX_BYTES`, `CLOVA_UPLOAD_TIMEOUT_SECONDS`, `CLOVA_CALLBACK_BASE_URL`(async 필수), `CLOVA_CALLBACK_SECRET`.
- **메모리 방어**: 길이 감지(mutagen)는 `io.BytesIO`로 전체 복사해 순간 메모리 2배 → `CLOVA_DETECT_MAX_BYTES`(256MB) 초과는 감지 스킵하고 async(대용량=긴 파일). 감지 실패(미지원·깨진 헤더)는 async 폴백이라 오판이 correctness를 깨지 않음.
- **콜백 payload result=SUCCEEDED 버그 실측 교정**: 라이브 배포 후 실제 콜백을 받아보니 payload의 `result`가 `SUCCEEDED`(sync 응답은 `COMPLETED`)라 성공 판정 집합에서 빠져 전 async가 실패 처리됨 → `_TERMINAL_SUCCESS`에 `SUCCEEDED/SUCCESS` 추가. `complete_from_callback`에 콜백 수신 구조 로깅 추가(`[clova-callback]`).
- **실인증 검증 완료(type6_122m_3people.mp3, 82분)**:
  - sync 실호출 → 981 segments 인라인, `_normalize_segments` 정규화 정상(speaker.label 기반).
  - **async 콜백 왕복 프로덕션 실측 성공** — 라이브(https://note.donkey.ai.kr, v0.3.0)에 업로드 → async 제출 → Clova가 실제로 `/stt/clova-callback` 호출 → **segments=981 콜백으로 수신 → job COMPLETED**. 콜백 body 구조: `result=SUCCEEDED`, keys=[segments, speakers, text, confidence, ...], segments=981.
  - FastAPI TestClient E2E 11종(sync 완료, async 제출→callback 수신→완료, secret 검증/jobId 유실 시 token 폴백/실패 payload, base URL 미설정 실패, 대용량 스킵, 415/413/404/409, 동시 30건 레이스 없음).
- **배포**: Docker 이미지 재빌드(mutagen 포함) → `donkey-note-api` 컨테이너 교체(단일 워커, 롤백 태그 `donkey-note:pre-callback`). `.dockerignore` 신설(.env·대용량 제외). 앱 버전 0.2.0→0.3.0.
- **후속 과제(미포함)**: (1) job store가 in-memory dict라 **callback이 제출과 다른 워커에 도달하면 job을 못 찾음** → 멀티워커 배포엔 Redis/DB 승격 필수(단일 워커면 동작). (2) async 실패 시 callback이 안 올 수 있어 무기한 processing 가능 → job TTL/reaper 필요. (3) Clova diarization이 3인 회의를 9화자로 과분리 관측 → 화자수 힌트(diarization 파라미터) 튜닝 별도 이슈.

## 2026-06-26

### 요약 출력 모바일 가독성 우선 — common.py 작성 규칙 재조정
- **배경**: 결과물을 모바일에서 보는데, 기존 출력이 불릿당 두세 문장씩 길어(평균 48자, 80자 초과 불릿 다수) 스크롤·가독성이 나빴음. 구조(섹션 골격)는 유지하면서 본문 밀도만 낮추는 것이 목표.
- **변경 파일**: `app/prompts/common.py` (5개 프레임워크 공통 규칙이라 한 번 고치면 전부 일관 적용).
  - `[구체성]` → "핵심은 살리되 세부 근거는 압축": 누가·무엇을(핵심)은 절대 생략 금지하되, 근거·구체속성(경력·전공·성적·어학)은 결정적일 때만 한두 단어로. 결론 먼저, 근거는 "(∵ ...)"로 짧게.
  - `[누락 방지]` → "빠짐없이"의 범위를 핵심 안건·대상·결정으로 한정(세부까지 다 담으라는 뜻 아님)으로 명확화.
  - `[작성 원칙]` → "모바일 가독성 우선": 불릿 1문장(최대 2문장), 유사·중복 제안 과감히 병합, 빈 섹션 "- 해당 내용 없음" 한 줄 + 이미 항목 있는 섹션엔 덧붙이지 말 것(이중 불릿 글리치 방어).
- **검증**: case.txt 재요약(planning, gpt-4.1, temp 0) A/B — 불릿 평균 48.4→37.3자(-23%), 80자 초과 불릿 4→0개, 이중 불릿 글리치 1→0건. 원문 371줄 전수 대조 결과 할루시네이션 없음(핵심 누락도 없이 6시 마감·RNR·챌린지 스코어 포착). 남은 잔결함: "선택된 방향"에서 근거 빈약한 합의(CTO 억지 배정)가 결정으로 약간 격상되는 서법 경계 1건.

## 2026-06-23

### 요약 모델 gpt-4o → gpt-4.1 + 장황함/화자추론 방어
- **배경**: case.txt A/B 테스트 결과 gpt-4.1이 4o보다 누락을 크게 줄임. 이지용 '센터 분위기' 근거, 6시 마감, 전원 컨택 결정 등 그동안 못 잡던 것을 포착.
- **부작용 두 가지를 프롬프트로 보정**:
  1. gpt-4.1이 원문을 길게 인용해 장황해짐 → `common.py` [작성 원칙]에 "원문 장문 인용 금지·자기 문장 압축", "유사 제안 불릿 합치기" 추가.
  2. 화자 라벨을 실명으로 단정(예: "[진우]=참석자3" 후 보고 담당 배정 = 할루시네이션) → `common.py` [인물·대상 식별]에 "발화자 라벨과 실명을 근거 없이 동일인 단정 금지, 근거 없으면 [미정]" 추가.
- **변경 파일**: `.env`, `.env.example` (`OPENAI_SUMMARY_MODEL=gpt-4.1`), `app/prompts/common.py`.
- **검증**: 재요약 시 누락 개선 유지 + 장황함·진우 오배정 해소 확인.
  - 남은 잔결함: 6시 마감이 보수적으로 누락될 때 있음, 기타 논의 말미에 이중 불릿 글리치(모델 출력 quirk).

### 요약 temperature 0 고정 (재현성·충실도)
- **변경**: `app/services/summarizer.py` 요약 호출 `temperature` 0.2 → 0 (라우터는 기존 0 유지).
- **이유**: 요약은 창작이 아닌 추출 작업. 0으로 두면 (1) 같은 입력에 결과 재현, (2) 모델의 임의 보완(할루시네이션) 감소. 앞서 v2/v3 출력이 run마다 달라지던 변동 제거.
- **검증**: case.txt 재요약 시 보류/미결에 이지용 튜링 매니저 보류·홍은서 근거 부족이 안정적으로 포착됨.

### 공통 규칙 일반화 — 프레임워크 전반 적용 (common.py)
- **배경**: 앞선 개선을 planning.py에만 넣었는데, 해당 규칙(제안의 근거·동기 포착, 대상 구체 속성, 절차적 합의 인정, 빈약한 근거 노출)은 5개 프레임워크 공통 문제임.
- **변경 내용**:
  - `app/prompts/common.py`:
    - [구체성]에 "제안·배치·평가의 근거·동기 포착", "대상의 구체 속성(경력·전공·성적·이력·어학) 기재" 추가.
    - [결정의 범위와 근거] 블록 신설 — 진행 방식 합의(보고/접촉/착수)도 명시 합의 시 결정으로 인정, 빈약한 근거는 보완 말고 그대로 노출.
  - `app/prompts/planning.py`: 위와 중복되는 일반 규칙(대상 배경·이력, 빈약 근거 보완금지)을 common으로 이관하고 제거. planning 고유 부분(배경 산출물, 보류 철회안)만 유지.
- **검증/한계**: case.txt 재요약 결과, 구조는 의도대로 반영되나 이 transcript에 한해 출력 개선이 미미·불안정함.
  - 원인: (1) temperature 0.2로 인한 run 간 변동, (2) 핵심 사실(이지용 '동아리 분위기' 근거, 6시 마감, RNR)이 STT에서 심하게 깨져 흩어져 있어 모델이 일관되게 못 뽑음.
  - 결론: 이 케이스의 실질 병목은 프롬프트가 아니라 **STT 품질**. 다음 레버는 STT 후처리(고유명사·화자 교정).

### 요약 품질 개선 — 누락 해결 (모델 업그레이드 + planning 프롬프트 보강)
- **배경**: `case.txt`(인턴 후보 배치 기획 회의) 요약 결과가 핵심 논의를 떨궈 sparse했음.
  - 회의 목적(교수님 보고용 RNR 작성), 이지용 '튜링 매니저' 보류 논의, 홍은서 배치 근거가 빈약하다는 사실이 누락됨.
  - 홍은서 항목이 "적극 활용될 것"으로 단정조 격상(서법 위반)됨.
- **원인**:
  1. 요약 모델이 `gpt-4o-mini` — 노이즈 심한 STT 회의록에서 애매한 논의를 과도하게 생략.
  2. 직전 커밋의 할루시네이션 억제 규칙이 강해, 약한 모델이 "애매하면 생략"으로 과교정.
- **변경 내용**:
  - `.env`, `.env.example`: `OPENAI_SUMMARY_MODEL` `gpt-4o-mini` → `gpt-4o` (라우터는 mini 유지).
  - `app/prompts/planning.py` (`OUTPUT_FORMAT`):
    - 논의 배경: 회의 목적·산출물(보고 대상/문서)·기한·대상 범위를 명시 추출하도록 지시.
    - 주요 아이디어/제안: 대상의 배경·이력(경력·전공·성적 등)을 근거로 함께 기재.
    - 선택된 방향(Decision): 본안뿐 아니라 절차적 합의(전원 컨택, 보고 기한 등)도 포함.
    - 보류/미결: 근거 빈약·철회·반대된 안까지 포착하도록 명시.
    - 다음 액션: 기한·마감 동반 기재. 빈약한 근거를 그럴듯하게 보완 금지 규칙 추가.
- **검증**: `donkey-note:latest` 이미지로 `tools/eval_summary.py case.txt` 재실행.
  - 보류/미결에 이지용 튜링 매니저 보류·홍은서 근거 부족이 정상 포착됨. 홍은서 서법 정상화 확인.
  - 남은 한계: 논의 배경의 '6시 마감·교수님 보고용 RNR·후보 5명' 등은 원문 STT가 심하게 깨져 있어 여전히 부분 반영.
