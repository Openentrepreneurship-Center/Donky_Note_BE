"""Naver Clova Speech (Long Sentence) HTTP 클라이언트.

파일 길이에 따라 두 경로로 분기한다. (2026-07-14 실인증 검증 완료)

    - 짧은 파일(기본 30분 미만): completion=sync — 한 번의 요청 응답에 결과가
      인라인으로 담겨온다(segments/speakers/text). 82분 파일 sync 처리 45초 확인.
    - 긴 파일(30분 이상) 또는 길이 불명: completion=async — 결과를 응답으로
      주지 않고 callback URL로 POST 해준다. Clova async는 최대 6시간 지원.

⚠️ async는 폴링으로 결과를 받을 수 없다(실측: GET /recognizer/{token} 은 상태만
반환하고 segments는 항상 빈 배열). 반드시 callback 또는 resultToObs 로 받아야 하며,
본 구현은 callback 방식을 쓴다.

sync/async 어느 쪽이든 파일 하나를 통째로 넘기므로 화자분리는 전역 일관.

환경변수:
    CLOVA_SPEECH_INVOKE_URL       - 도메인별 invoke URL
    CLOVA_SPEECH_API_KEY          - 시크릿 키
    CLOVA_SYNC_MAX_SECONDS        - 이 미만이면 sync (기본 1800초=30분)
    CLOVA_SYNC_TIMEOUT_SECONDS    - sync 호출 타임아웃 (기본 600초)
    CLOVA_UPLOAD_TIMEOUT_SECONDS  - async 제출(업로드) 대기 상한 (기본 1800초)
    CLOVA_DETECT_MAX_BYTES        - 이 크기 초과는 길이감지 스킵→async (기본 256MB)
    CLOVA_CALLBACK_BASE_URL       - Clova가 결과를 POST할 우리 공개 베이스 URL
                                    (async 사용 시 필수. 미설정이면 async 제출 불가)
    CLOVA_CALLBACK_SECRET         - callback 검증용 공유 시크릿 (선택, 권장)
"""

from __future__ import annotations

import io
import json
import os
from dataclasses import dataclass

import httpx


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# 30분 미만은 sync(즉답), 이상은 async(callback). idle timeout 리스크 회피 위해 보수적.
CLOVA_SYNC_MAX_SECONDS = _env_float("CLOVA_SYNC_MAX_SECONDS", 1800.0)
CLOVA_SYNC_TIMEOUT_SECONDS = _env_float("CLOVA_SYNC_TIMEOUT_SECONDS", 600.0)
CLOVA_UPLOAD_TIMEOUT_SECONDS = _env_float("CLOVA_UPLOAD_TIMEOUT_SECONDS", 1800.0)
# 대용량은 길이감지 시 BytesIO가 전체를 복사해 순간 메모리 2배 → OOM 회피 위해 스킵.
CLOVA_DETECT_MAX_BYTES = int(_env_float("CLOVA_DETECT_MAX_BYTES", 256 * 1024 * 1024))

# sync 응답은 result=COMPLETED, async callback payload는 result=SUCCEEDED (2026-07-14 실측).
_TERMINAL_SUCCESS = {"COMPLETED", "OK", "SUCCEEDED", "SUCCESS"}


class ClovaConfigError(RuntimeError):
    """Clova 환경변수 누락."""


class ClovaRequestError(RuntimeError):
    """Clova API 호출 실패."""


@dataclass
class ClovaTranscription:
    text: str
    segments: list[dict]
    raw: dict


def _load_config() -> tuple[str, str]:
    invoke_url = os.environ.get("CLOVA_SPEECH_INVOKE_URL")
    api_key = os.environ.get("CLOVA_SPEECH_API_KEY")
    if not invoke_url or not api_key:
        raise ClovaConfigError(
            "CLOVA_SPEECH_INVOKE_URL / CLOVA_SPEECH_API_KEY 환경변수가 필요합니다."
        )
    return invoke_url.rstrip("/"), api_key


def callback_config() -> tuple[str | None, str | None]:
    """(공개 베이스 URL, 시크릿) 반환. 베이스 URL 없으면 async 불가."""
    base = os.environ.get("CLOVA_CALLBACK_BASE_URL")
    secret = os.environ.get("CLOVA_CALLBACK_SECRET")
    return (base.rstrip("/") if base else None), (secret or None)


def _detect_duration_seconds(audio_bytes: bytes) -> float | None:
    """오디오 헤더에서 재생시간(초) 추출. 실패/미지원 시 None (→ async 폴백)."""
    try:
        from mutagen import File as MutagenFile

        parsed = MutagenFile(io.BytesIO(audio_bytes))
        if parsed is not None and parsed.info is not None:
            length = getattr(parsed.info, "length", None)
            if length and length > 0:
                return float(length)
    except Exception:  # noqa: BLE001 — 파싱 실패는 길이 불명으로 간주
        return None
    return None


def use_sync(audio_bytes: bytes) -> bool:
    """길이 기준 sync/async 판정. 대용량·길이불명은 async(False)."""
    if len(audio_bytes) > CLOVA_DETECT_MAX_BYTES:
        return False
    duration = _detect_duration_seconds(audio_bytes)
    return duration is not None and duration < CLOVA_SYNC_MAX_SECONDS


def _normalize_segments(raw_segments: list[dict]) -> list[dict]:
    """Clova segment → 내부 표준 schema (start/end 초 단위, speaker 라벨)."""
    normalized: list[dict] = []
    for idx, seg in enumerate(raw_segments):
        start_ms = seg.get("start", 0)
        end_ms = seg.get("end", start_ms)
        speaker_obj = seg.get("speaker") or {}
        speaker_label = speaker_obj.get("label") or speaker_obj.get("name") or "1"
        normalized.append(
            {
                "index": idx,
                "timestamp": {
                    "start": round(start_ms / 1000.0, 3),
                    "end": round(end_ms / 1000.0, 3),
                },
                "text": seg.get("text", ""),
                "speaker": f"참석자{speaker_label}",
            }
        )
    return normalized


def build_transcription(body: dict) -> ClovaTranscription:
    """Clova 결과 body(sync 응답 또는 callback payload) → ClovaTranscription.

    sync 응답과 callback payload는 동일한 결과 구조(segments/speakers/text)를
    가진다(2026-07-14 sync 실측 확인). 실패 상태면 ClovaRequestError.
    """
    state = (body.get("result") or "").upper()
    if state and state not in _TERMINAL_SUCCESS:
        raise ClovaRequestError(
            f"clova result not completed: {body.get('result')} / {body.get('message')}"
        )
    raw_segments = body.get("segments") or []
    return ClovaTranscription(
        text=body.get("text", ""),
        segments=_normalize_segments(raw_segments),
        raw=body,
    )


def _build_files(
    audio_bytes: bytes, filename: str, content_type: str, params: dict
) -> dict:
    return {
        "media": (filename, audio_bytes, content_type),
        "params": (None, json.dumps(params), "application/json"),
    }


def transcribe_sync(
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    *,
    language: str = "ko-KR",
    enable_diarization: bool = True,
) -> ClovaTranscription:
    """completion=sync — 응답 본문에 인라인으로 담긴 결과를 즉시 반환(짧은 파일)."""
    invoke_url, api_key = _load_config()
    params: dict = {"language": language, "completion": "sync"}
    if enable_diarization:
        params["diarization"] = {"enable": True}
    headers = {"X-CLOVASPEECH-API-KEY": api_key}
    files = _build_files(audio_bytes, filename, content_type, params)

    try:
        with httpx.Client(timeout=CLOVA_SYNC_TIMEOUT_SECONDS) as client:
            resp = client.post(
                f"{invoke_url}/recognizer/upload", headers=headers, files=files
            )
    except httpx.HTTPError as exc:
        raise ClovaRequestError(f"clova sync request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise ClovaRequestError(
            f"clova sync returned {resp.status_code}: {resp.text[:500]}"
        )
    try:
        body = resp.json()
    except ValueError as exc:
        raise ClovaRequestError(f"clova sync non-json body: {exc}") from exc
    return build_transcription(body)


def submit_async(
    audio_bytes: bytes,
    filename: str,
    content_type: str,
    *,
    callback_url: str,
    language: str = "ko-KR",
    enable_diarization: bool = True,
) -> str:
    """completion=async — callback URL 지정 후 제출. 결과 추적용 token 반환.

    결과는 응답이 아니라 callback_url 로 POST 된다(폴링 불가).
    """
    invoke_url, api_key = _load_config()
    params: dict = {
        "language": language,
        "completion": "async",
        "callback": callback_url,
    }
    if enable_diarization:
        params["diarization"] = {"enable": True}
    headers = {"X-CLOVASPEECH-API-KEY": api_key}
    files = _build_files(audio_bytes, filename, content_type, params)

    try:
        with httpx.Client(timeout=CLOVA_UPLOAD_TIMEOUT_SECONDS) as client:
            resp = client.post(
                f"{invoke_url}/recognizer/upload", headers=headers, files=files
            )
    except httpx.HTTPError as exc:
        raise ClovaRequestError(f"clova submit failed: {exc}") from exc

    if resp.status_code >= 400:
        raise ClovaRequestError(
            f"clova submit returned {resp.status_code}: {resp.text[:500]}"
        )
    try:
        body = resp.json()
    except ValueError as exc:
        raise ClovaRequestError(f"clova submit non-json body: {exc}") from exc

    token = body.get("token")
    if not token:
        raise ClovaRequestError(
            f"clova submit missing token: result={body.get('result')} "
            f"message={body.get('message')}"
        )
    return token
