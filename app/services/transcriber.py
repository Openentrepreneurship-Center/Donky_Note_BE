"""STT 전사 서비스 — Naver Clova Speech 연동.

흐름:
    enqueue_transcription(): 검증 → job 등록(processing) → 백그라운드에 Clova 호출 예약
    백그라운드 워커: Clova 동기 호출 → 응답 정규화 → text 후처리 → 결과 저장
    fetch_transcription_result(): in-memory store 조회

job 저장은 프로세스 내 dict (MVP). 재시작 시 유실되며, 운영 시 Redis/DB로 승격.
"""

from __future__ import annotations

import threading
import urllib.parse
import uuid
from dataclasses import dataclass, field

from fastapi import UploadFile

from app.services import audit_log, clova_client
from app.services.clova_client import ClovaConfigError, ClovaRequestError
from app.services.postprocess import postprocess_segments

MAX_AUDIO_SIZE_BYTES = 2 * 1024 * 1024 * 1024  # 2GB (Clova 장문 인식 파일 한도)
# 길이 한도는 Clova async(Batch) 기준 최대 6시간. 단 5~6시간 WAV 고음질은 2GB를
# 넘길 수 있으므로 MP3/M4A 등 압축 포맷 업로드를 권장한다.
SUPPORTED_AUDIO_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "audio/wav",
        "audio/x-wav",
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/x-m4a",
        "audio/webm",
        "audio/ogg",
    }
)

STATUS_PROCESSING = "processing"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"


class TranscriberError(Exception):
    """전사 처리 중 발생한 일반 오류."""


class AudioFileRequiredError(TranscriberError):
    """오디오 파일이 누락되었거나 파일명이 비정상."""


class UnsupportedAudioFormatError(TranscriberError):
    """지원하지 않는 Content-Type."""

    def __init__(self, content_type: str | None) -> None:
        super().__init__(f"unsupported content type: {content_type}")
        self.content_type = content_type


class AudioFileTooLargeError(TranscriberError):
    """업로드 용량 제한 초과."""

    def __init__(self, max_bytes: int = MAX_AUDIO_SIZE_BYTES) -> None:
        super().__init__(f"audio file too large (max {max_bytes} bytes)")
        self.max_bytes = max_bytes


class TranscriptionFailedError(TranscriberError):
    """전사 작업 실패."""


class TranscriptionTimeoutError(TranscriberError):
    """전사 처리 타임아웃."""


class JobNotFoundError(TranscriberError):
    """존재하지 않는 job_id."""


class TranscriptionInProgressError(TranscriberError):
    """전사 작업 진행 중."""


@dataclass
class TranscribeJob:
    job_id: str
    status: str
    message: str | None = None


@dataclass
class TranscriptResult:
    job_id: str
    status: str
    text: str
    segments: list[dict] = field(default_factory=list)


@dataclass
class _JobRecord:
    status: str
    text: str = ""
    segments: list[dict] = field(default_factory=list)
    error: str | None = None
    filename: str | None = None
    token: str | None = None  # async 제출 시 Clova 결과 추적 token (디버깅용)


_JOBS: dict[str, _JobRecord] = {}
_JOBS_LOCK = threading.Lock()
# async 제출 token → job_id 역인덱스. callback URL 쿼리(jobId)가 유실돼도
# body의 token으로 job을 되찾기 위한 폴백.
_TOKEN_INDEX: dict[str, str] = {}


def _store_job(job_id: str, record: _JobRecord) -> None:
    with _JOBS_LOCK:
        _JOBS[job_id] = record


def _get_job(job_id: str) -> _JobRecord | None:
    with _JOBS_LOCK:
        return _JOBS.get(job_id)


def _index_token(token: str, job_id: str) -> None:
    with _JOBS_LOCK:
        _TOKEN_INDEX[token] = job_id


def _job_id_for_token(token: str) -> str | None:
    with _JOBS_LOCK:
        return _TOKEN_INDEX.get(token)


def _validate_upload(audio_file: UploadFile, content_length: int | None) -> None:
    if not audio_file.filename:
        raise AudioFileRequiredError("audio_file is required")
    if audio_file.content_type not in SUPPORTED_AUDIO_CONTENT_TYPES:
        raise UnsupportedAudioFormatError(audio_file.content_type)
    if content_length is not None and content_length > MAX_AUDIO_SIZE_BYTES:
        raise AudioFileTooLargeError()


def _finalize_completed(
    job_id: str, filename: str | None, clova_result
) -> None:
    """전사 결과 후처리 → job 완료 저장 + 감사 로그."""
    processed = postprocess_segments(clova_result.segments, skip_diarization=True)
    _store_job(
        job_id,
        _JobRecord(
            status=STATUS_COMPLETED,
            text=processed.text,
            segments=processed.segments,
            filename=filename,
        ),
    )
    audit_log.log_stt_result(
        job_id=job_id,
        status=STATUS_COMPLETED,
        text=processed.text,
        segments=processed.segments,
    )


def _finalize_failed(job_id: str, filename: str | None, error: str) -> None:
    _store_job(
        job_id,
        _JobRecord(status=STATUS_FAILED, error=error, filename=filename),
    )
    audit_log.log_stt_result(job_id=job_id, status=STATUS_FAILED, error=error)


def _build_callback_url(job_id: str) -> str:
    """Clova가 결과를 POST할 우리 callback URL 구성. 베이스 미설정이면 에러."""
    base, secret = clova_client.callback_config()
    if not base:
        raise ClovaConfigError(
            "CLOVA_CALLBACK_BASE_URL 미설정 — async(긴 파일) 결과 수신 불가"
        )
    query = {"jobId": job_id}
    if secret:
        query["secret"] = secret
    return f"{base}/stt/clova-callback?{urllib.parse.urlencode(query)}"


def _submit_async_job(
    job_id: str, audio_bytes: bytes, filename: str, content_type: str
) -> None:
    """긴 파일: async 제출. 결과는 나중에 callback으로 도착(폴링 아님)."""
    callback_url = _build_callback_url(job_id)
    token = clova_client.submit_async(
        audio_bytes, filename, content_type, callback_url=callback_url
    )
    # 제출 성공 — job은 processing 유지(결과 대기), token 기록 + 역인덱스.
    _store_job(
        job_id,
        _JobRecord(status=STATUS_PROCESSING, filename=filename, token=token),
    )
    _index_token(token, job_id)


def _run_transcription(
    job_id: str,
    audio_bytes: bytes,
    filename: str,
    content_type: str,
) -> None:
    """백그라운드 워커: 길이에 따라 sync(즉시 완료) 또는 async(callback 대기) 분기."""
    try:
        if clova_client.use_sync(audio_bytes):
            clova_result = clova_client.transcribe_sync(
                audio_bytes, filename, content_type
            )
            _finalize_completed(job_id, filename, clova_result)
        else:
            _submit_async_job(job_id, audio_bytes, filename, content_type)
    except (ClovaConfigError, ClovaRequestError) as exc:
        _finalize_failed(job_id, filename, str(exc))
    except Exception as exc:  # noqa: BLE001 — 백그라운드 실패는 모두 기록
        _finalize_failed(job_id, filename, f"unexpected error: {exc}")


def complete_from_callback(job_id: str, body: dict) -> str | None:
    """Clova callback 수신 처리: 결과 정규화 → job 완료/실패 저장.

    async 제출한 긴 파일의 결과가 Clova → 우리 callback URL 로 POST 될 때 호출.
    job_id(callback URL 쿼리)가 없거나 미상이면 body의 token으로 역해석.
    처리한 job_id를 반환하고, 끝내 매핑 못 하면 None(호출부가 무시 ack).
    """
    # 콜백 수신 구조 로깅(운영 관측용): result 상태·키·segment 개수.
    print(
        f"[clova-callback] jobId={job_id!r} result={body.get('result')!r} "
        f"keys={sorted(body.keys())} segments={len(body.get('segments') or [])}",
        flush=True,
    )
    resolved = job_id if (job_id and _get_job(job_id) is not None) else None
    if resolved is None:
        token = body.get("token")
        if token:
            resolved = _job_id_for_token(token)
    if resolved is None:
        return None  # 알 수 없는 job — 저장하지 않음

    record = _get_job(resolved)
    filename = record.filename if record else None
    try:
        clova_result = clova_client.build_transcription(body)
        _finalize_completed(resolved, filename, clova_result)
    except (ClovaConfigError, ClovaRequestError) as exc:
        _finalize_failed(resolved, filename, str(exc))
    except Exception as exc:  # noqa: BLE001
        _finalize_failed(resolved, filename, f"unexpected error: {exc}")
    return resolved


def enqueue_transcription(
    audio_file: UploadFile,
    *,
    content_length: int | None = None,
    background_runner=None,
) -> TranscribeJob:
    """오디오 파일 검증 → job 생성 → 백그라운드 전사 예약.

    background_runner: callable(job_id, audio_bytes, filename, content_type) -> None
        FastAPI BackgroundTasks.add_task 어댑터. None이면 동기 실행(테스트용).
    """
    _validate_upload(audio_file, content_length)

    audio_bytes = audio_file.file.read()
    if len(audio_bytes) > MAX_AUDIO_SIZE_BYTES:
        raise AudioFileTooLargeError()

    job_id = uuid.uuid4().hex
    _store_job(
        job_id,
        _JobRecord(status=STATUS_PROCESSING, filename=audio_file.filename),
    )
    audit_log.log_stt_request(
        job_id=job_id,
        filename=audio_file.filename,
        content_type=audio_file.content_type,
        size_bytes=len(audio_bytes),
    )
    audit_log.log_stt_audio(
        job_id=job_id,
        filename=audio_file.filename,
        content_type=audio_file.content_type,
        audio_bytes=audio_bytes,
    )

    runner_args = (
        job_id,
        audio_bytes,
        audio_file.filename,
        audio_file.content_type or "application/octet-stream",
    )
    if background_runner is None:
        _run_transcription(*runner_args)
    else:
        background_runner(_run_transcription, *runner_args)

    return TranscribeJob(
        job_id=job_id,
        status=STATUS_PROCESSING,
        message=f"queued '{audio_file.filename}'",
    )


def fetch_transcription_result(job_id: str) -> TranscriptResult:
    """job_id로 전사 결과 조회."""
    record = _get_job(job_id)
    if record is None:
        raise JobNotFoundError("unknown job_id")
    if record.status == STATUS_PROCESSING:
        raise TranscriptionInProgressError("transcription is still in progress")
    if record.status == STATUS_FAILED:
        raise TranscriptionFailedError(record.error or "transcription failed")

    return TranscriptResult(
        job_id=job_id,
        status=record.status,
        text=record.text,
        segments=record.segments,
    )
