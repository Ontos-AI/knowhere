from __future__ import annotations

import json
import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

_MINUTE_MS = 60_000


class _FakeClient:
    def __init__(self, replies: list[object]) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []
        self.usage_tasks: list[str] = []
        self.temperatures: list[float] = []

    def chat_completion_with_usage(
        self,
        *,
        messages: list[dict[str, str]],
        temperature: float,
        usage_task: str,
        **_options: object,
    ) -> tuple[str, dict[str, int]]:
        self.prompts.append(messages[1]["content"])
        self.usage_tasks.append(usage_task)
        self.temperatures.append(temperature)
        reply = self._replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply), {}


class _RecordingJudge:
    def __init__(self, answer: str | None) -> None:
        self._answer = answer
        self.states: list[dict[str, object]] = []
        self.allowed: list[object] = []

    def choose(self, *, state, questions, required_ids, allowed):
        self.states.append(dict(state))
        self.allowed.append(allowed)
        if self._answer is None:
            return None
        return {question_id: self._answer for question_id in required_ids}


def _segments(starts_minutes: list[int]) -> list[object]:
    from app.services.document_parser.formats.media.segments import TranscriptSegment

    return [
        TranscriptSegment(
            start_ms=minute * _MINUTE_MS,
            end_ms=minute * _MINUTE_MS + 30_000,
            text=f"S1: segment at {minute}",
            speakers=("S1",),
        )
        for minute in starts_minutes
    ]


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: _FakeClient) -> object:
    from app.services.document_parser.formats.media import chapters

    # Patch through the function globals: contract fixtures may reload modules.
    monkeypatch.setattr(
        "shared.services.ai.openai_compatible_client_sync.get_openai_client",
        lambda **_kwargs: client,
    )
    return chapters


def test_one_window_maps_boundaries_to_per_segment_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(
        [[{"start": 0, "title": "Intro"}, {"start": 2, "title": " Pricing "}]]
    )
    chapters = _patch_client(monkeypatch, client)
    titles = chapters.chapter_titles(_segments([0, 5, 10, 59]))
    assert titles == ["Intro", "Intro", "Pricing", "Pricing"]
    assert client.usage_tasks == [chapters.CHAPTER_USAGE_TASK]
    assert client.temperatures == [0.0]
    assert "[0] 00:00:00-00:00:30\nS1: segment at 0" in client.prompts[0]
    assert "[3] 00:59:00-00:59:30" in client.prompts[0]


def test_long_media_is_chaptered_in_sixty_minute_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(
        [
            [{"start": 0, "title": "Part A"}],
            [{"start": 2, "title": "Part B"}, {"start": 3, "title": "Part C"}],
        ]
    )
    chapters = _patch_client(monkeypatch, client)
    judge = _RecordingJudge("separate")
    titles = chapters.chapter_titles(_segments([0, 30, 60, 90]), judge=judge)
    assert titles == ["Part A", "Part A", "Part B", "Part C"]
    assert len(client.prompts) == 2
    assert "[0]" in client.prompts[0] and "[2]" not in client.prompts[0]
    assert client.prompts[1].startswith("[2] 01:00:00")


@pytest.mark.parametrize(
    "reply",
    [
        [],
        {"start": 0, "title": "Not a list"},
        [{"start": 1, "title": "Skips the first segment"}],
        [{"start": 0, "title": "A"}, {"start": 0, "title": "B"}],
        [{"start": 0, "title": "A"}, {"start": 9, "title": "Out of range"}],
        [{"start": True, "title": "Bool start"}],
        [{"start": 0, "title": "  "}],
        [{"start": "0", "title": "String start"}],
    ],
)
def test_invalid_chapters_keep_the_transcript_flat(
    monkeypatch: pytest.MonkeyPatch,
    reply: object,
) -> None:
    chapters = _patch_client(monkeypatch, _FakeClient([reply]))
    assert chapters.chapter_titles(_segments([0, 5])) is None


def test_failed_llm_call_in_any_window_keeps_the_whole_file_flat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(
        [[{"start": 0, "title": "Part A"}], RuntimeError("provider down")]
    )
    chapters = _patch_client(monkeypatch, client)
    judge = _RecordingJudge("merge")
    assert chapters.chapter_titles(_segments([0, 61]), judge=judge) is None
    assert len(client.prompts) == 2
    assert judge.states == []


def test_no_segments_has_no_chapters(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient([])
    chapters = _patch_client(monkeypatch, client)
    assert chapters.chapter_titles([]) is None
    assert client.prompts == []


def _two_window_reply() -> list[object]:
    return [
        [{"start": 0, "title": "Intro"}, {"start": 1, "title": "Pricing"}],
        [{"start": 3, "title": "Pricing tiers"}, {"start": 5, "title": "Q&A"}],
    ]


def test_window_edge_merge_relabels_next_windows_first_chapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chapters = _patch_client(monkeypatch, _FakeClient(_two_window_reply()))
    judge = _RecordingJudge("merge")
    titles = chapters.chapter_titles(_segments([0, 20, 50, 61, 70, 90]), judge=judge)
    assert titles == ["Intro", "Pricing", "Pricing", "Pricing", "Pricing", "Q&A"]
    assert len(judge.states) == 1
    state = judge.states[0]
    previous = state["previous_chapter"]
    following = state["next_chapter"]
    assert previous["title"] == "Pricing"
    assert previous["transcript"].startswith("[1] 00:20:00-00:20:30")
    assert "[2] 00:50:00" in previous["transcript"]
    assert "[0]" not in previous["transcript"] and "[3]" not in previous["transcript"]
    assert following["title"] == "Pricing tiers"
    assert following["transcript"].startswith("[3] 01:01:00-01:01:30")
    assert "[4] 01:10:00" in following["transcript"]
    assert "[5]" not in following["transcript"]
    assert judge.allowed == [{"chapter_boundary": frozenset({"merge", "separate"})}]


@pytest.mark.parametrize("answer", ["separate", None])
def test_window_edge_stays_split_on_separate_or_no_answer(
    monkeypatch: pytest.MonkeyPatch,
    answer: str | None,
) -> None:
    chapters = _patch_client(monkeypatch, _FakeClient(_two_window_reply()))
    judge = _RecordingJudge(answer)
    titles = chapters.chapter_titles(_segments([0, 20, 50, 61, 70, 90]), judge=judge)
    assert titles == ["Intro", "Pricing", "Pricing", "Pricing tiers", "Pricing tiers", "Q&A"]
    assert len(judge.states) == 1


def test_window_edge_with_identical_titles_needs_no_judgment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(
        [
            [{"start": 0, "title": "Lecture"}],
            [{"start": 1, "title": "Lecture"}],
        ]
    )
    chapters = _patch_client(monkeypatch, client)
    judge = _RecordingJudge("separate")
    titles = chapters.chapter_titles(_segments([0, 61]), judge=judge)
    assert titles == ["Lecture", "Lecture"]
    assert judge.states == []


def test_previous_chapter_is_bounded_by_its_own_window_after_a_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient(
        [
            [{"start": 0, "title": "Lecture"}],
            [{"start": 1, "title": "Lecture continued"}],
            [{"start": 2, "title": "Wrap-up"}],
        ]
    )
    chapters = _patch_client(monkeypatch, client)
    judge = _RecordingJudge("merge")
    titles = chapters.chapter_titles(_segments([0, 61, 122]), judge=judge)
    assert titles == ["Lecture", "Lecture", "Lecture"]
    assert len(judge.states) == 2
    second_previous = judge.states[1]["previous_chapter"]
    assert second_previous["title"] == "Lecture"
    assert second_previous["transcript"].startswith("[1] 01:01:00")
    assert "[0]" not in second_previous["transcript"]
