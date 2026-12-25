from __future__ import annotations

from app.services.document_parser.formats.media.extract import extract_source_audio
from app.services.document_parser.formats.media.probe import MediaInfo
from app.services.document_parser.formats.media.transcriber import (
    MediaAudio,
    SpeechTranscriber,
    Transcript,
)


def transcribe_media_file(
    file_path: str,
    info: MediaInfo,
    *,
    output_dir: str,
    job_id: str | None,
    transcriber: SpeechTranscriber,
    usage_task: str,
) -> Transcript:
    """What is said in a probed media file, uploaded alone or inside a presentation.

    The transcript is empty when the file has no audio track (nothing is sent to
    ASR) or when its audio has no recognizable words, such as music.
    """
    if not info.has_audio:
        return Transcript(sentences=())
    return transcriber.transcribe(
        MediaAudio(path=extract_source_audio(file_path, output_dir), job_id=job_id),
        diarize=True,
        language_hint=None,
        usage_task=usage_task,
    )
