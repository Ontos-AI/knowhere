"""Phase B scope enrichment task contracts."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.services.document_agent.manifest import (
    PageAnatomyMap,
    PageFeature,
    PageLabel,
    TocResult,
)
from app.services.page_memory._utils import build_hierarchy_scopes
from app.services.page_memory.page_assets import PageAsset
from app.services.page_memory.page_renderer import PageRenderResult
from app.services.page_memory.page_tagger import PageTagResult
from app.services.page_memory.phase_a import (
    PHASE_B_ANATOMY_REL,
    PHASE_B_BLACKBOARD_REL,
    PHASE_B_BODY_TEXT_REL,
    PHASE_B_FULL_TEXT_REL,
    PHASE_B_MANIFEST_REL,
    PHASE_B_SOURCE_PDF_REL,
    PHASE_B_TITLE_VECTORS_REL,
    build_phase_a_manifest,
)
from app.services.page_memory.skeleton_extractor import SectionSkeleton
from shared.core.celery_app import celery_app
from shared.models.database.document import (
    Document,
    DocumentChunk,
    DocumentPageEmbedding,
    DocumentScopeEnrichment,
    DocumentSection,
)
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.services.retrieval.publication_service import RetrievalPublicationService
from shared.testing.contract_runtime import (
    get_contract_database_url,
)


@pytest.mark.parametrize("rollback", [False, True])
def test_directory_event_commits_with_initial_outline_once_and_dispatches_after_commit(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    rollback: bool,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service
    from shared.models.database.webhook import WebhookEvent
    from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    dispatched: list[str] = []

    def record_dispatch(_self: SyncJobWebhookOutbox, event_id: str | None) -> None:
        assert event_id is not None
        with Session(engine) as observer:
            event = observer.get(WebhookEvent, event_id)
            assert event is not None
            revision = observer.get(JobResult, event.payload["job_result_id"])
            assert revision is not None
            assert (
                revision.document_metadata["initial_directory"]["directory_version"]
                == 1
            )
        dispatched.append(event_id)

    monkeypatch.setattr(
        SyncJobWebhookOutbox, "enqueue_event_id_after_commit", record_dispatch
    )
    try:
        with Session(engine) as db:
            document_id, job_id, revision_id = _seed_text_baseline(
                db, suffix=f"directory-{rollback}"
            )
        _start_progressive_revision(
            engine, document_id=document_id, job_id=job_id, revision_id=revision_id
        )
        _, target = service._load_and_validate_structure_target(
            job_result_id=revision_id
        )
        assert target is not None

        if rollback:
            create_event = SyncJobWebhookOutbox.create_event

            def reject_flush(
                outbox: SyncJobWebhookOutbox,
                db: Session,
                **arguments: Any,
            ) -> None:
                create_event(outbox, db, **arguments)
                raise RuntimeError("directory outbox insert rejected")

            monkeypatch.setattr(SyncJobWebhookOutbox, "create_event", reject_flush)

        arguments = {
            "job_result_id": revision_id,
            "target": target,
            "build": _chapter_build(located=True),
            "phase_b_artifacts": {},
        }
        if rollback:
            with pytest.raises(RuntimeError, match="outbox insert rejected"):
                service._record_found_directory(**arguments)
        else:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(
                    executor.map(
                        lambda _index: service._record_found_directory(**arguments),
                        range(2),
                    )
                )
            # The first call finishes the stage; the second no longer holds it.
            assert sorted(results) == [False, True]

        with Session(engine) as db:
            events = list(
                db.scalars(select(WebhookEvent).where(WebhookEvent.job_id == job_id))
            )
            revision = db.get(JobResult, revision_id)
            assert revision is not None
            if rollback:
                assert events == []
                assert "initial_directory" not in revision.document_metadata
                assert revision.document_metadata["enrichment_status"] == "text"
                assert list(_scope_rows(db, revision_id)) == []
                assert _directory_titles(db, revision_id) == {}
                assert dispatched == []
            else:
                assert len(events) == 1
                event = events[0]
                snapshot = revision.document_metadata["initial_directory"]
                assert event.payload["event"] == "job.document.directory_ready"
                assert event.payload["status"] == "completed"
                assert event.payload["event_id"] == event.id
                assert (
                    event.payload["directory_committed_at"]
                    == snapshot["directory_committed_at"]
                )
                assert snapshot["job_result_id"] == revision_id
                assert snapshot["namespace"] == target.namespace
                assert [
                    (section["section_title"], section["page_nums"])
                    for section in snapshot["sections"]
                ] == [("Ch1", [1, 2]), ("Ch2", [3, 4])]
                assert dispatched == [event.id]
                assert "result_url" not in event.payload
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "fence", ["claim", "archived", "revision", "namespace", "owner"]
)
def test_directory_event_rejects_stale_publication(
    worker_contract_environment: None,
    fence: str,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service
    from shared.models.database.webhook import WebhookEvent

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    try:
        with Session(engine) as db:
            document_id, job_id, revision_id = _seed_text_baseline(
                db, suffix=f"dir-fence-{fence}"
            )
            document = db.get(Document, document_id)
            job = db.get(Job, job_id)
            revision = db.get(JobResult, revision_id)
            assert document is not None and job is not None and revision is not None
            revision.document_metadata = {"structure_claim_generation": "current"}
            target = service._build_claimed_target(
                document=document,
                job=job,
                job_metadata=dict(job.job_metadata or {}),
                source_file_name="doc.pdf",
                claim_generation="current",
            )
            if fence == "claim":
                revision.document_metadata = {"structure_claim_generation": "newer"}
            elif fence == "archived":
                document.status = "archived"
            elif fence == "revision":
                document.current_job_result_id = None
            elif fence == "namespace":
                document.namespace = "moved"
            else:
                from dataclasses import replace

                target = replace(target, user_id="another-owner")
            db.commit()
        recorded: bool = service._record_found_directory(
            job_result_id=revision_id,
            target=target,
            build=_chapter_build(located=True),
            phase_b_artifacts={},
        )
        assert recorded is False
        with Session(engine) as db:
            assert list(_scope_rows(db, revision_id)) == []
            assert _directory_titles(db, revision_id) == {}
            assert (
                list(
                    db.scalars(
                        select(WebhookEvent).where(WebhookEvent.job_id == job_id)
                    )
                )
                == []
            )
    finally:
        engine.dispose()


class _InMemoryResultStorage:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.uploaded_raw: dict[str, bytes] = {}
        self.uploaded_zips: list[str] = []

    def download_raw_to_temp(
        self,
        *,
        job_id: str,
        relative_path: str,
        raw_prefix: str | None = None,
        suffix: str,
        temp_dir: str,
    ) -> str:
        del job_id, raw_prefix
        if relative_path not in self.files:
            raise FileNotFoundError(relative_path)
        target = Path(temp_dir) / f"_dl_{Path(relative_path).name}{suffix}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.files[relative_path])
        return str(target)

    def upload_raw_file(
        self,
        *,
        job_id: str,
        relative_path: str,
        local_file_path: str,
        raw_prefix: str | None = None,
    ) -> None:
        del job_id, raw_prefix
        payload = Path(local_file_path).read_bytes()
        self.uploaded_raw[relative_path] = payload
        self.files[relative_path] = payload

    def upload(
        self,
        *,
        job_id: str,
        result_dir: str,
        zip_file_path: str,
        artifact_refs: set[str] | None = None,
        snapshot_id: str | None = None,
    ) -> Any:
        del result_dir, artifact_refs, snapshot_id
        from shared.services.storage.result_storage import UploadedResultBundle

        zip_key = f"results/{job_id}.zip"
        self.uploaded_zips.append(zip_key)
        Path(zip_file_path).unlink(missing_ok=True)
        return UploadedResultBundle(
            zip_key=zip_key,
            raw_prefix=f"results/{job_id}/",
            raw_files={},
        )


def _seed_published_coarse_doc(
    session: Session,
    *,
    suffix: str,
    scope_states: list[tuple[str, int, int, str]],
) -> tuple[str, str, str]:
    from sqlalchemy import text

    user_id = f"enrich-user-{suffix}"
    job_id = f"enrich-job-{suffix}"
    revision_id = f"enrich-rev-{suffix}"
    session.execute(
        text(
            'INSERT INTO "user" (id, name, email) '
            "VALUES (:id, :name, :email) ON CONFLICT (id) DO NOTHING"
        ),
        {"id": user_id, "name": "Enrich User", "email": f"{user_id}@test.local"},
    )
    job = Job(
        job_id=job_id,
        user_id=user_id,
        job_type="document_ingestion",
        status="done",
        source_type="file",
        webhook_enabled=False,
        job_metadata={
            "namespace": f"ns-{suffix}",
            "parse_track": "page_memory",
            "source_file_name": "doc.pdf",
            "result_raw_prefix": f"results/{job_id}/",
            "enrichment_status": "coarse",
            "page_memory_phase_b": [
                PHASE_B_SOURCE_PDF_REL,
                PHASE_B_MANIFEST_REL,
                PHASE_B_ANATOMY_REL,
                PHASE_B_FULL_TEXT_REL,
                PHASE_B_BODY_TEXT_REL,
            ],
            "parsing_params": {"top_summary_use_llm": False},
            "stages": {
                "token_usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                    "calls": 1,
                    "duration_ms": 20,
                    "by_task": {
                        "document_agent.coarse_profile": {
                            "prompt_tokens": 10,
                            "completion_tokens": 4,
                            "total_tokens": 14,
                            "calls": 1,
                            "duration_ms": 20,
                        }
                    },
                },
                "timing_ms": {"worker.parse.document": 1200},
            },
        },
    )
    session.add(job)
    session.flush()
    job_result = JobResult(
        id=revision_id,
        job_id=job_id,
        delivery_mode="url",
        result_s3_key=f"results/{job_id}_coarse.zip",
        result_size=10,
        inline_payload={"checksum": "coarse"},
    )
    session.add(job_result)
    session.flush()

    published = RetrievalPublicationService().publish_document_state(
        session,
        job_id=job_id,
        job_result_id=revision_id,
        chunks=[
            {
                "chunk_id": f"coarse-{scope_id}",
                "type": "page",
                "content": f"raw {scope_id}",
                "path": f"doc.pdf/{scope_id}",
                "metadata": {
                    "scope_id": scope_id,
                    "enrichment_state": "coarse",
                    "page_nums": [page_start, page_end],
                },
            }
            for scope_id, page_start, page_end, _state in scope_states
        ],
        update_namespace_snapshot=False,
    )
    assert published is not None and published.document_id is not None
    for scope_id, page_start, page_end, state in scope_states:
        session.add(
            DocumentScopeEnrichment(
                document_id=published.document_id,
                job_result_id=revision_id,
                scope_id=scope_id,
                page_start=page_start,
                page_end=page_end,
                state=state,
            )
        )
    session.commit()
    return published.document_id, job_id, revision_id


def _seed_text_baseline(session: Session, *, suffix: str) -> tuple[str, str, str]:
    """Publish the four page rows of a text baseline, before its tree is found."""
    from sqlalchemy import text

    user_id = f"text-user-{suffix}"
    job_id = f"text-job-{suffix}"
    revision_id = f"text-rev-{suffix}"
    session.execute(
        text(
            'INSERT INTO "user" (id, name, email) '
            "VALUES (:id, :name, :email) ON CONFLICT (id) DO NOTHING"
        ),
        {"id": user_id, "name": "Text User", "email": f"{user_id}@test.local"},
    )
    job = Job(
        job_id=job_id,
        user_id=user_id,
        job_type="document_ingestion",
        status="done",
        source_type="file",
        webhook_enabled=False,
        job_metadata={
            "namespace": f"ns-{suffix}",
            "parse_track": "page_memory",
            "ingestion_mode": "progressive",
            "source_file_name": "doc.pdf",
            "result_raw_prefix": f"results/{job_id}/",
            "enrichment_status": "text",
            "stages": {
                "token_usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                    "calls": 1,
                    "duration_ms": 20,
                    "by_task": {
                        "document_agent.coarse_profile": {
                            "prompt_tokens": 10,
                            "completion_tokens": 4,
                            "total_tokens": 14,
                            "calls": 1,
                            "duration_ms": 20,
                        }
                    },
                },
                "timing_ms": {"worker.parse.document": 800},
            },
            "page_memory_phase_b": [
                PHASE_B_SOURCE_PDF_REL,
                PHASE_B_BLACKBOARD_REL,
                PHASE_B_FULL_TEXT_REL,
                PHASE_B_BODY_TEXT_REL,
            ],
        },
    )
    session.add(job)
    session.flush()
    job_result = JobResult(
        id=revision_id,
        job_id=job_id,
        delivery_mode="url",
        document_metadata={"enrichment_status": "text"},
        result_s3_key=f"results/{job_id}_m0.zip",
        result_size=10,
        inline_payload={"checksum": "m0"},
    )
    session.add(job_result)
    session.flush()
    published = RetrievalPublicationService().publish_document_state(
        session,
        job_id=job_id,
        job_result_id=revision_id,
        chunks=[
            {
                "chunk_id": f"m0-{suffix}-p{p}",
                "type": "page",
                "content": f"p{p} text",
                "path": f"doc.pdf/p{p}",
                "metadata": {
                    "scope_id": f"p{p}-{p}",
                    "enrichment_state": "text",
                    "page_nums": [p],
                    "page_assets": [
                        {
                            "page_num": p,
                            "artifact_ref": f"page_citation_assets/page-{p}.png",
                            "content_type": "image/png",
                        }
                    ],
                },
            }
            for p in range(1, 5)
        ],
        update_namespace_snapshot=False,
    )
    assert published is not None and published.document_id is not None
    session.commit()
    return published.document_id, job_id, revision_id


def _start_progressive_revision(
    engine: Any, *, document_id: str, job_id: str, revision_id: str
) -> None:
    """Give a text baseline its progressive state and a directory webhook."""
    from shared.models.schemas.progressive_ingestion import StoredSnapshot
    from shared.services.jobs.progressive_ingestion import (
        initialize_baseline_state,
        write_progressive_state,
    )

    with Session(engine) as session:
        job = session.get(Job, job_id)
        revision = session.get(JobResult, revision_id)
        assert job is not None and revision is not None
        job.webhook_enabled = True
        job.webhook_url = "https://hooks.contract.test/directory"
        revision.document_metadata = write_progressive_state(
            revision.document_metadata,
            initialize_baseline_state(
                snapshot=StoredSnapshot(
                    snapshot_id="baseline",
                    stage="baseline",
                    job_id=job_id,
                    job_result_id=revision_id,
                    document_id=document_id,
                    checksum="a" * 64,
                    archive_key="baseline.zip",
                ),
                missing_pages=[1, 2, 3, 4],
            ),
        )
        session.commit()


def _chapter_build(*, located: bool, phase_b_refs: list[str] | None = None) -> Any:
    """A tree of two chapters; their pages and Fine units exist once located."""
    from app.services.page_memory.directory_tree import DirectorySection
    from app.services.page_memory.scope_enrichment_service import (
        DocumentDirectoryBuild,
    )

    chapters = [("Ch1", 1, 2), ("Ch2", 3, 4)]
    return DocumentDirectoryBuild(
        phase_b_refs=phase_b_refs or [PHASE_B_SOURCE_PDF_REL],
        sections=[
            DirectorySection(
                path=f"doc.pdf/{title}",
                title=title,
                level=1,
                page_start=start if located else None,
                page_end=end if located else None,
            )
            for title, start, end in chapters
        ],
        scopes={f"p{start}-{end}": (start, end) for _, start, end in chapters}
        if located
        else {},
        section_scopes={
            f"doc.pdf/{title}": f"p{start}-{end}" for title, start, end in chapters
        }
        if located
        else {},
        unlocated_titles=0 if located else len(chapters),
    )


def _scope_rows(session: Session, revision_id: str) -> list[DocumentScopeEnrichment]:
    return list(
        session.scalars(
            select(DocumentScopeEnrichment)
            .where(DocumentScopeEnrichment.job_result_id == revision_id)
            .order_by(DocumentScopeEnrichment.scope_id)
        )
    )


def _directory_titles(
    session: Session, revision_id: str
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Each tree title of a revision: its section id and what it records."""
    return {
        section.section_metadata["directory_title"]["path"]: (
            section.section_id,
            section.section_metadata["directory_title"],
        )
        for section in session.scalars(
            select(DocumentSection).where(DocumentSection.job_result_id == revision_id)
        )
        if "directory_title" in (section.section_metadata or {})
    }


def _build_storage_inputs() -> dict[str, bytes]:
    import json

    skeletons = [
        SectionSkeleton(
            section_path="doc.pdf/Parent",
            title="Parent",
            level=1,
            start_page=1,
            end_page=2,
            parent_path="doc.pdf",
        ),
        SectionSkeleton(
            section_path="doc.pdf/Parent/OnlyChild",
            title="OnlyChild",
            level=2,
            start_page=1,
            end_page=2,
            parent_path="doc.pdf/Parent",
        ),
        SectionSkeleton(
            section_path="doc.pdf/Parent/OnlyChild/GrandA",
            title="GrandA",
            level=3,
            start_page=1,
            end_page=2,
            parent_path="doc.pdf/Parent/OnlyChild",
        ),
        SectionSkeleton(
            section_path="doc.pdf/Parent/OnlyChild/GrandB",
            title="GrandB",
            level=3,
            start_page=1,
            end_page=2,
            parent_path="doc.pdf/Parent/OnlyChild",
        ),
        SectionSkeleton(
            section_path="doc.pdf/Other",
            title="Other",
            level=1,
            start_page=3,
            end_page=4,
            parent_path="doc.pdf",
        ),
    ]
    scopes = [
        build_hierarchy_scopes(
            skeletons=skeletons[:4],
            filename="doc.pdf",
            page_count=4,
        )[0],
        build_hierarchy_scopes(
            skeletons=skeletons[4:],
            filename="doc.pdf",
            page_count=4,
        )[0],
    ]
    manifest = build_phase_a_manifest(
        filename="doc.pdf",
        page_count=4,
        skeletons=skeletons,
        coarse_scopes=scopes,
        next_title_by_path={"doc.pdf/Parent/OnlyChild/GrandB": "Other"},
        toc_pages=[],
    )
    anatomy = PageAnatomyMap(
        job_id="j1",
        file_path="source.pdf",
        page_count=4,
        page_features=[
            PageFeature(
                page=page,
                raw_text_length=20,
                text_density=0.5,
                image_coverage=0.1,
                image_count=1,
                orientation="portrait",
                width=600.0,
                height=800.0,
            )
            for page in range(1, 5)
        ],
        page_labels=[PageLabel(page=page, kind="portrait") for page in range(1, 5)],
        toc_result=TocResult(toc_pages=[]),
    )
    return {
        PHASE_B_SOURCE_PDF_REL: b"%PDF-1.4",
        PHASE_B_MANIFEST_REL: json.dumps(manifest).encode("utf-8"),
        PHASE_B_ANATOMY_REL: json.dumps(anatomy.to_dict()).encode("utf-8"),
        PHASE_B_FULL_TEXT_REL: json.dumps(
            {"1": "page one text", "2": "page two text", "3": "p3", "4": "p4"}
        ).encode("utf-8"),
        PHASE_B_BODY_TEXT_REL: json.dumps(
            {"1": "body one", "2": "body two", "3": "b3", "4": "b4"}
        ).encode("utf-8"),
    }


def _install_fake_scope_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    # No vision model configured: the fake pipeline makes no VLM calls.
    monkeypatch.setattr("shared.core.config.settings.IMAGE_MODEL", "")

    def fake_render(
        *,
        output_dir: str,
        scope_id: str,
        pages: list[int],
        page_texts: dict[int, str],
        **kwargs: object,
    ) -> list[PageRenderResult]:
        del kwargs
        out: list[PageRenderResult] = []
        render_dir = Path(output_dir) / "pages" / scope_id
        render_dir.mkdir(parents=True, exist_ok=True)
        for page in pages:
            img_path = render_dir / f"page-{page}.png"
            Image.new("RGB", (40, 50), color="white").save(img_path)
            out.append(
                PageRenderResult(
                    page_index=page,
                    image_path=str(img_path),
                    raw_text=page_texts.get(page, ""),
                    width=600.0,
                    height=800.0,
                    is_landscape=False,
                )
            )
        return out

    def fake_tag(
        *, pages: list[PageRenderResult], **kwargs: object
    ) -> list[PageTagResult]:
        del kwargs
        from shared.services.ai.token_tracking import record_tokens

        record_tokens(
            {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
            model="test-tag-model",
            task="page_memory.tag",
            duration_ms=15,
        )
        return [
            PageTagResult(
                page_index=item.page_index,
                summary=f"summary p{item.page_index}",
                strategy_used="fake",
                has_asset=item.page_index == 1,
            )
            for item in pages
        ]

    def fake_assets(
        *,
        rendered_pages: list[PageRenderResult],
        output_dir: str,
        **kwargs: object,
    ) -> dict[int, list[PageAsset]]:
        del kwargs
        if not rendered_pages:
            return {}
        page = rendered_pages[0].page_index
        img_dir = Path(output_dir) / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        img_file = img_dir / f"page-{page}-fig-1.png"
        from PIL import Image as PilImage

        PilImage.new("RGB", (20, 20), color="blue").save(img_file)
        return {
            page: [
                PageAsset(
                    asset_id=f"asset_p{page}_1",
                    page_index=page,
                    asset_index=1,
                    kind="figure",
                    title="Figure 1",
                    summary="chart summary",
                    entities=[],
                    bbox_px=[0, 0, 20, 20],
                    width_px=40,
                    height_px=50,
                    width_pt=600.0,
                    height_pt=800.0,
                    image_uri=f"images/{img_file.name}",
                )
            ]
        }

    import app.services.page_memory.page_assets as page_assets_mod
    import app.services.page_memory.page_renderer as page_renderer_mod
    import app.services.page_memory.page_tagger as page_tagger_mod

    monkeypatch.setattr(page_renderer_mod, "render_document_pages", fake_render)
    monkeypatch.setattr(page_tagger_mod, "tag_pages", fake_tag)
    monkeypatch.setattr(
        page_assets_mod, "extract_page_assets_from_renders", fake_assets
    )


def test_enrichment_task_routes_and_does_not_fail_job() -> None:
    from app.core.tasks.enrichment_tasks import (
        build_page_memory_structure,
        enrich_page_memory_scope,
        locate_page_memory_directory,
        run_chunk_final_enrichment,
    )

    assert enrich_page_memory_scope.name == (
        "app.core.tasks.enrichment_tasks.enrich_page_memory_scope"
    )
    assert build_page_memory_structure.name == (
        "app.core.tasks.enrichment_tasks.build_page_memory_structure"
    )
    assert run_chunk_final_enrichment.name == (
        "app.core.tasks.enrichment_tasks.run_chunk_final_enrichment"
    )
    assert locate_page_memory_directory.name == (
        "app.core.tasks.enrichment_tasks.locate_page_memory_directory"
    )
    assert celery_app.conf.task_routes[
        "app.core.tasks.enrichment_tasks.locate_page_memory_directory"
    ] == {"queue": "document_ingestion_high"}
    assert locate_page_memory_directory.finalize_job_on_failure is False
    assert celery_app.conf.task_routes[
        "app.core.tasks.enrichment_tasks.build_page_memory_structure"
    ] == {"queue": "document_ingestion_medium"}
    assert celery_app.conf.task_routes[
        "app.core.tasks.enrichment_tasks.run_chunk_final_enrichment"
    ] == {"queue": "document_ingestion_medium"}
    assert celery_app.conf.task_routes[
        "app.core.tasks.enrichment_tasks.enrich_page_memory_scope"
    ] == {"queue": "document_ingestion_high"}
    assert celery_app.conf.task_routes[
        "app.core.tasks.enrichment_tasks.recover_progressive_revision"
    ] == {"queue": "document_ingestion_low"}
    assert "app.core.tasks.enrichment_tasks.*" not in celery_app.conf.task_routes
    assert enrich_page_memory_scope.finalize_job_on_failure is False
    assert build_page_memory_structure.finalize_job_on_failure is False
    assert run_chunk_final_enrichment.finalize_job_on_failure is False
    assert (
        enrich_page_memory_scope._extract_job_id(("rev-1", "p1-2"), {}) is None  # noqa: SLF001
    )


def test_execute_scope_enrichment_claims_runs_subtree_and_completes_when_all_refined(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory.scope_enrichment_service import (
        execute_scope_enrichment,
    )

    del worker_contract_environment
    _install_fake_scope_pipeline(monkeypatch)

    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    storage = _InMemoryResultStorage(_build_storage_inputs())

    try:
        with Session(engine) as session:
            doc_id, job_id, revision_id = _seed_published_coarse_doc(
                session,
                suffix="ok",
                scope_states=[("p1-2", 1, 2, "queued"), ("p3-4", 3, 4, "refined")],
            )

        result = execute_scope_enrichment(
            job_result_id=revision_id,
            scope_id="p1-2",
            result_storage_factory=lambda: storage,
        )
        assert result["status"] == "refined"
        assert result["all_refined"] is True
        assert any(
            reference.startswith("images/") and reference.endswith("-page-1-fig-1.png")
            for reference in storage.uploaded_raw
        )
        assert any(
            reference.startswith("page_citation_assets/")
            and reference.endswith("-page-1.png")
            for reference in storage.uploaded_raw
        )
        assert storage.uploaded_zips == [f"results/{job_id}.zip"]

        with Session(engine) as session:
            db_chunks = list(
                session.scalars(
                    select(DocumentChunk)
                    .where(DocumentChunk.document_id == doc_id)
                    .where(DocumentChunk.job_result_id == revision_id)
                    .order_by(DocumentChunk.sort_order, DocumentChunk.id)
                ).all()
            )
            p1_2_chunks = [
                c
                for c in db_chunks
                if (c.chunk_metadata or {}).get("scope_id") == "p1-2"
            ]
            p3_4_chunks = [
                c
                for c in db_chunks
                if (c.chunk_metadata or {}).get("scope_id") == "p3-4"
            ]
            page_chunks = [c for c in p1_2_chunks if c.chunk_type == "page"]
            asset_chunks = [c for c in p1_2_chunks if c.chunk_type == "image"]
            assert [c.source_chunk_path for c in page_chunks] == [
                "doc.pdf/Parent/GrandA",
                "doc.pdf/Parent/GrandB",
            ]
            assert {
                (c.chunk_metadata or {}).get("enrichment_state") for c in page_chunks
            } == {"refined"}
            assert len(asset_chunks) == 1
            assert [c.chunk_id for c in p3_4_chunks] == ["coarse-p3-4"]

            row = session.execute(
                select(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision_id)
                .where(DocumentScopeEnrichment.scope_id == "p1-2")
            ).scalar_one()
            assert row.state == "refined"
            assert row.attempts == 1
            assert row.refined_at is not None

            job = session.execute(select(Job).where(Job.job_id == job_id)).scalar_one()
            assert (job.job_metadata or {}).get("enrichment_status") == "complete"
            usage = ((job.job_metadata or {}).get("stages") or {}).get(
                "token_usage"
            ) or {}
            assert usage.get("total_tokens") == 24
            assert usage.get("calls") == 2
            assert usage.get("duration_ms") == 35
            assert (
                usage.get("by_task", {})
                .get("document_agent.coarse_profile", {})
                .get("calls")
                == 1
            )
            assert (
                usage.get("by_task", {}).get("page_memory.tag", {}).get("total_tokens")
                == 10
            )
            assert ((job.job_metadata or {}).get("stages") or {}).get(
                "timing_ms", {}
            ).get("worker.parse.document") == 1200
            job_result = session.execute(
                select(JobResult).where(JobResult.id == revision_id)
            ).scalar_one()
            assert job_result.result_s3_key == f"results/{job_id}.zip"
            assert (job_result.result_size or 0) > 0
            assert (job_result.inline_payload or {}).get("checksum") not in (
                None,
                "",
                "coarse",
            )

        second = execute_scope_enrichment(
            job_result_id=revision_id,
            scope_id="p1-2",
            result_storage_factory=lambda: storage,
        )
        assert second["status"] == "skipped"
        with Session(engine) as session:
            job = session.execute(select(Job).where(Job.job_id == job_id)).scalar_one()
            usage = ((job.job_metadata or {}).get("stages") or {}).get(
                "token_usage"
            ) or {}
            assert usage.get("total_tokens") == 24
            assert usage.get("calls") == 2
    finally:
        engine.dispose()


def test_execute_scope_enrichment_aborts_when_revision_is_superseded(
    worker_contract_environment: None,
) -> None:
    from app.services.page_memory.scope_enrichment_service import (
        execute_scope_enrichment,
    )

    del worker_contract_environment

    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    try:
        with Session(engine) as session:
            doc_id, _job_id, revision_id = _seed_published_coarse_doc(
                session,
                suffix="stale",
                scope_states=[("p1-2", 1, 2, "queued")],
            )
            newer_job = Job(
                job_id="enrich-job-stale-newer",
                user_id="enrich-user-stale",
                job_type="document_ingestion",
                status="done",
                source_type="file",
                webhook_enabled=False,
            )
            session.add(newer_job)
            session.flush()
            newer = JobResult(
                id="enrich-rev-stale-newer",
                job_id=newer_job.job_id,
                document_id=doc_id,
                delivery_mode="url",
            )
            session.add(newer)
            session.flush()
            doc = session.execute(
                select(Document).where(Document.document_id == doc_id)
            ).scalar_one()
            doc.current_job_result_id = newer.id
            session.commit()

        called = False

        def fail_if_called(*args: object, **kwargs: object) -> None:
            nonlocal called
            called = True

        result = execute_scope_enrichment(
            job_result_id=revision_id,
            scope_id="p1-2",
            scope_publisher=fail_if_called,
        )
        assert result["status"] == "aborted"
        assert called is False

        with Session(engine) as session:
            row = session.execute(
                select(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision_id)
                .where(DocumentScopeEnrichment.scope_id == "p1-2")
            ).scalar_one()
            assert row.state == "failed"
    finally:
        engine.dispose()


def test_execute_scope_enrichment_reclaims_stale_running_scope(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from app.services.page_memory.scope_enrichment_service import (
        execute_scope_enrichment,
    )
    from shared.core.config import app_config
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    _install_fake_scope_pipeline(monkeypatch)

    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    storage = _InMemoryResultStorage(_build_storage_inputs())
    published_calls: list[dict[str, Any]] = []

    def fake_scope_publisher(
        db: Session,
        *,
        scope: Any,
        scope_id: str,
        chunks: list[dict[str, Any]],
        section_summaries: dict[str, str],
    ) -> None:
        del db, scope, chunks, section_summaries
        published_calls.append({"scope_id": scope_id})

    try:
        with Session(engine) as session:
            _doc_id, _job_id, revision_id = _seed_published_coarse_doc(
                session,
                suffix="zombie",
                scope_states=[("p1-2", 1, 2, "running")],
            )
            # Simulate a crashed/OOM worker: the row is stuck in ``running`` with
            # a claim watermark older than the Celery hard time limit, so no live
            # task can still own it.
            stale_at = utc_now_naive() - timedelta(
                seconds=app_config.TASK_TIME_LIMIT_SECONDS + 60
            )
            session.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision_id)
                .where(DocumentScopeEnrichment.scope_id == "p1-2")
                .values(updated_at=stale_at)
            )
            session.commit()

        result = execute_scope_enrichment(
            job_result_id=revision_id,
            scope_id="p1-2",
            result_storage_factory=lambda: storage,
            scope_publisher=fake_scope_publisher,
        )
        assert result["status"] == "refined"
        assert len(published_calls) == 1

        with Session(engine) as session:
            row = session.execute(
                select(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision_id)
                .where(DocumentScopeEnrichment.scope_id == "p1-2")
            ).scalar_one()
            assert row.state == "refined"
            assert row.attempts == 1
    finally:
        engine.dispose()


def test_execute_scope_enrichment_skips_fresh_running_scope(
    worker_contract_environment: None,
) -> None:
    from app.services.page_memory.scope_enrichment_service import (
        execute_scope_enrichment,
    )

    del worker_contract_environment

    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    try:
        with Session(engine) as session:
            _doc_id, _job_id, revision_id = _seed_published_coarse_doc(
                session,
                suffix="fresh-running",
                scope_states=[("p1-2", 1, 2, "running")],
            )

        called = False

        def fail_if_called(*args: object, **kwargs: object) -> None:
            nonlocal called
            called = True

        result = execute_scope_enrichment(
            job_result_id=revision_id,
            scope_id="p1-2",
            scope_publisher=fail_if_called,
        )
        assert result["status"] == "skipped"
        assert called is False

        with Session(engine) as session:
            row = session.execute(
                select(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision_id)
                .where(DocumentScopeEnrichment.scope_id == "p1-2")
            ).scalar_one()
            assert row.state == "running"
    finally:
        engine.dispose()


def test_zip_regeneration_failure_does_not_mark_job_complete(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.document_ingestion import scope_refinement
    from app.services.page_memory.scope_enrichment_service import (
        execute_scope_enrichment,
    )

    del worker_contract_environment
    _install_fake_scope_pipeline(monkeypatch)
    monkeypatch.setattr(
        scope_refinement,
        "regenerate_and_upload_full_package",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("zip boom")),
    )

    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    storage = _InMemoryResultStorage(_build_storage_inputs())
    try:
        with Session(engine) as session:
            _doc_id, job_id, revision_id = _seed_published_coarse_doc(
                session,
                suffix="zip-fail",
                scope_states=[("p1-2", 1, 2, "queued")],
            )
        result = execute_scope_enrichment(
            job_result_id=revision_id,
            scope_id="p1-2",
            result_storage_factory=lambda: storage,
        )
        assert result["status"] == "refined"
        with Session(engine) as session:
            job = session.execute(select(Job).where(Job.job_id == job_id)).scalar_one()
            assert (job.job_metadata or {}).get("enrichment_status") == "coarse"
    finally:
        engine.dispose()


def test_sweeper_reenqueues_only_revisions_stuck_at_text(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from sqlalchemy import update

    from shared.core import celery_app as celery_app_mod
    from shared.services.jobs.lifecycle.scope_enrichments import (
        BUILD_STRUCTURE_TASK_NAME,
        sweep_progressive_enrichments_sync,
    )
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    sent: list[tuple[str, list[object]]] = []

    class _FakeCelery:
        def send_task(
            self,
            name: str,
            args: list[object] | None = None,
            **kwargs: object,
        ) -> None:
            del kwargs
            sent.append((name, list(args or [])))

    monkeypatch.setattr(celery_app_mod, "get_celery_app", lambda: _FakeCelery())
    stale = utc_now_naive() - timedelta(hours=1)
    try:
        with Session(engine) as session:
            _doc, stuck_job, stuck_rev = _seed_published_coarse_doc(
                session,
                suffix="sweep-text",
                scope_states=[("p1-2", 1, 2, "refined")],
            )
            _doc, done_job, done_rev = _seed_published_coarse_doc(
                session,
                suffix="sweep-done",
                scope_states=[("p1-2", 1, 2, "refined")],
            )
            for job_id, status in ((stuck_job, "text"), (done_job, "complete")):
                job = session.execute(
                    select(Job).where(Job.job_id == job_id)
                ).scalar_one()
                job.job_metadata = {
                    **dict(job.job_metadata or {}),
                    "enrichment_status": status,
                }
            session.flush()
            session.execute(
                update(Job)
                .where(Job.job_id.in_([stuck_job, done_job]))
                .values(updated_at=stale)
            )
            session.commit()

        sweep_progressive_enrichments_sync()

        structure_sends = [
            args for name, args in sent if name == BUILD_STRUCTURE_TASK_NAME
        ]
        assert [stuck_rev] in structure_sends
        assert [done_rev] not in structure_sends
    finally:
        engine.dispose()


def test_enqueue_failure_reverts_unsent_scopes_to_coarse_and_sweeper_retries_failed_scopes(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core import celery_app as celery_app_mod
    from shared.services.jobs.lifecycle.scope_enrichments import (
        ENRICH_SCOPE_TASK_NAME,
        HIGH_ENRICHMENT_QUEUE,
        HIGH_ENRICHMENT_TASK_PRIORITY,
        sweep_progressive_enrichments_sync,
    )
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    hit_at = utc_now_naive()

    try:
        with Session(engine) as session:
            _doc_id, _job_id, revision_id = _seed_published_coarse_doc(
                session,
                suffix="enq-revert",
                scope_states=[
                    ("p1-4", 1, 4, "coarse"),
                    ("p5-6", 5, 6, "coarse"),
                    ("p7-8", 7, 8, "coarse"),
                ],
            )
            rows = {
                r.scope_id: r
                for r in session.scalars(
                    select(DocumentScopeEnrichment).where(
                        DocumentScopeEnrichment.job_result_id == revision_id
                    )
                ).all()
            }
            rows["p1-4"].state = "failed"
            rows["p1-4"].attempts = 1
            rows["p1-4"].last_hit_at = hit_at
            rows["p7-8"].last_hit_at = hit_at
            session.commit()

        sent_by_sweep: list[tuple[str, list[object], str | None, int | None]] = []

        class _OkCelery:
            def send_task(
                self,
                name: str,
                args: list[object] | None = None,
                queue: str | None = None,
                priority: int | None = None,
                **kwargs: object,
            ) -> None:
                del kwargs
                sent_by_sweep.append((name, list(args or []), queue, priority))

        monkeypatch.setattr(celery_app_mod, "get_celery_app", lambda: _OkCelery())
        sweep_res = sweep_progressive_enrichments_sync()
        assert sweep_res["status"] == "success"
        retried_for_rev = [
            (str(args[1]), queue, priority)
            for name, args, queue, priority in sent_by_sweep
            if name == ENRICH_SCOPE_TASK_NAME and args and str(args[0]) == revision_id
        ]
        assert sorted(retried_for_rev) == [
            ("p1-4", HIGH_ENRICHMENT_QUEUE, HIGH_ENRICHMENT_TASK_PRIORITY),
            ("p7-8", HIGH_ENRICHMENT_QUEUE, HIGH_ENRICHMENT_TASK_PRIORITY),
        ]
        with Session(engine) as session:
            rows = {
                r.scope_id: r
                for r in session.scalars(
                    select(DocumentScopeEnrichment).where(
                        DocumentScopeEnrichment.job_result_id == revision_id
                    )
                ).all()
            }
            assert rows["p5-6"].state == "coarse"
            assert rows["p5-6"].priority is None
            assert rows["p5-6"].last_hit_at is None
            assert rows["p1-4"].state == "queued"
            assert rows["p1-4"].priority == "high"
            assert rows["p7-8"].state == "queued"
            assert rows["p7-8"].priority == "high"
    finally:
        engine.dispose()


def test_execute_structure_enrichment_finds_the_tree_and_leaves_page_rows(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from app.services.page_memory import scope_enrichment_service as ses_mod
    from app.services.page_memory.scope_enrichment_service import (
        execute_structure_enrichment,
    )
    from shared.core import celery_app as celery_app_mod
    from shared.services.jobs.lifecycle.scope_enrichments import (
        sweep_progressive_enrichments_sync,
    )

    del worker_contract_environment

    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine = create_engine(database_url)
    sent_tasks: list[tuple[str, list[object]]] = []

    class _FakeCelery:
        def send_task(
            self,
            name: str,
            args: list[object] | None = None,
            **kwargs: object,
        ) -> None:
            del kwargs
            sent_tasks.append((name, list(args or [])))

    monkeypatch.setattr(celery_app_mod, "get_celery_app", lambda: _FakeCelery())

    skeletons = [
        SectionSkeleton(
            "doc.pdf/Ch1", 1, 1, 2, "Ch1", "doc.pdf", {"path_titles": ["Ch1"]}
        ),
        SectionSkeleton(
            "doc.pdf/Ch2", 1, 3, 4, "Ch2", "doc.pdf", {"path_titles": ["Ch2"]}
        ),
    ]
    anatomy = PageAnatomyMap(
        job_id="j-struct",
        file_path="source.pdf",
        page_count=4,
        page_features=[],
        page_labels=[],
        toc_result=TocResult(toc_pages=[]),
    )
    from types import SimpleNamespace

    fake_profile = SimpleNamespace(
        page_count=4,
        anatomy=anatomy,
        page_full_text_cache={1: "p1 text", 2: "p2 text", 3: "p3 text", 4: "p4 text"},
        page_body_text_cache={1: "p1 body", 2: "p2 body", 3: "p3 body", 4: "p4 body"},
    )
    call_order: list[str] = []

    def _resume_and_record(**_kw: object) -> object:
        from shared.services.ai.token_tracking import record_tokens

        call_order.append("resume_profile")
        record_tokens(
            {"prompt_tokens": 6, "completion_tokens": 1, "total_tokens": 7},
            model="test-toc-model",
            task="document_agent.toc_anchor_confirm",
            duration_ms=11,
        )
        return SimpleNamespace()

    monkeypatch.setattr(ses_mod, "_resume_coordinator", _resume_and_record)
    monkeypatch.setattr(ses_mod, "_profile_of", lambda _coordinator: fake_profile)
    import app.services.page_memory.page_renderer as page_renderer_mod
    import app.services.page_memory.skeleton_extractor as skel_mod
    from shared.core.config import settings
    from shared.services.ai import embedding as embedding_pkg
    from shared.services.ai.embedding import DEFAULT_EMBEDDING_DIM

    monkeypatch.setattr(skel_mod, "extract_section_skeletons", lambda **_kw: skeletons)
    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    from shared.services.ai.embedding import multimodal_client

    # The client keeps the settings it was imported with.
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", "test-key")

    # Any render lands in call_order, so the order check below also proves the
    # structure stage embeds the saved M0 images without rendering pages again.
    def _fake_defer_render(
        *,
        output_dir: str,
        scope_id: str,
        pages: list[int],
        page_texts: dict[int, str],
        **_kw: object,
    ) -> list[PageRenderResult]:
        call_order.append(f"render:{scope_id}")
        render_dir = Path(output_dir) / "pages" / scope_id
        render_dir.mkdir(parents=True, exist_ok=True)
        out: list[PageRenderResult] = []
        for page in pages:
            img_path = render_dir / f"page-{page}.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([page]))
            out.append(
                PageRenderResult(
                    page_index=page,
                    image_path=str(img_path),
                    raw_text=page_texts.get(page, ""),
                    width=600.0,
                    height=800.0,
                    is_landscape=False,
                )
            )
        return out

    vec_one = [1.0] + [0.0] * (DEFAULT_EMBEDDING_DIM - 1)
    monkeypatch.setattr(page_renderer_mod, "render_document_pages", _fake_defer_render)
    monkeypatch.setattr(
        embedding_pkg,
        "embed_images",
        lambda inputs, **_kw: (
            call_order.append("embed_images") or [vec_one for _ in inputs]
        ),
    )

    storage = _InMemoryResultStorage(
        {
            PHASE_B_SOURCE_PDF_REL: b"%PDF-1.4",
            PHASE_B_BLACKBOARD_REL: json.dumps({"page_count": 4}).encode("utf-8"),
            PHASE_B_FULL_TEXT_REL: json.dumps(
                {"1": "p1 text", "2": "p2 text", "3": "p3 text", "4": "p4 text"}
            ).encode("utf-8"),
            PHASE_B_BODY_TEXT_REL: json.dumps(
                {"1": "p1 body", "2": "p2 body", "3": "p3 body", "4": "p4 body"}
            ).encode("utf-8"),
            # Page images M0 saved for citations; the structure stage embeds these.
            **{
                f"page_citation_assets/page-{page}.png": b"\x89PNG\r\n\x1a\n" + bytes([page])
                for page in range(1, 5)
            },
        }
    )

    try:
        with Session(engine) as session:
            doc_id, job_id, revision_id = _seed_text_baseline(session, suffix="struct")

        result = execute_structure_enrichment(
            job_result_id=revision_id,
            result_storage_factory=lambda: storage,
        )
        assert result["status"] == "coarse"
        assert result["scope_count"] == 2
        # The saved M0 images are embedded before the TOC; no page is rendered again.
        assert call_order == ["embed_images", "resume_profile"]
        assert PHASE_B_MANIFEST_REL not in storage.uploaded_raw
        assert any(
            reference.startswith("phase_b/") and reference.endswith("/manifest.json")
            for reference in storage.uploaded_raw
        )
        assert any(
            reference.startswith("phase_b/") and reference.endswith("/anatomy.json")
            for reference in storage.uploaded_raw
        )
        assert sent_tasks == []

        with Session(engine) as session:
            chunks_after = list(
                session.scalars(
                    select(DocumentChunk)
                    .where(DocumentChunk.document_id == doc_id)
                    .where(DocumentChunk.job_result_id == revision_id)
                    .order_by(DocumentChunk.sort_order)
                ).all()
            )
            # The page rows of the text baseline stay as they were published.
            assert [
                (
                    c.source_chunk_path,
                    c.chunk_type,
                    c.chunk_metadata["scope_id"],
                    c.chunk_metadata["enrichment_state"],
                )
                for c in chunks_after
            ] == [(f"doc.pdf/p{p}", "page", f"p{p}-{p}", "text") for p in range(1, 5)]
            titles = _directory_titles(session, revision_id)
            assert {
                path: (record["page_start"], record["page_end"], record["scope_id"])
                for path, (_section_id, record) in titles.items()
            } == {"doc.pdf/Ch1": (1, 2, "p1-2"), "doc.pdf/Ch2": (3, 4, "p3-4")}
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            assert revision.document_metadata["enrichment_status"] == "coarse"
            assert (
                revision.document_metadata["initial_directory"]["directory_version"]
                == 1
            )
            emb_rows = list(
                session.scalars(
                    select(DocumentPageEmbedding)
                    .where(DocumentPageEmbedding.document_id == doc_id)
                    .where(DocumentPageEmbedding.job_result_id == revision_id)
                    .order_by(DocumentPageEmbedding.page_num)
                ).all()
            )
            assert [r.page_num for r in emb_rows] == [1, 2, 3, 4]
            assert [r.chunk_id for r in emb_rows] == [
                chunk.chunk_id for chunk in chunks_after
            ]
            scope_rows = _scope_rows(session, revision_id)
            assert [(r.scope_id, r.state) for r in scope_rows] == [
                ("p1-2", "coarse"),
                ("p3-4", "coarse"),
            ]
            assert all(r.priority is None and r.last_hit_at is None for r in scope_rows)
            job = session.execute(select(Job).where(Job.job_id == job_id)).scalar_one()
            assert (job.job_metadata or {}).get("enrichment_status") == "coarse"
            usage = ((job.job_metadata or {}).get("stages") or {}).get(
                "token_usage"
            ) or {}
            assert usage.get("total_tokens") == 21
            assert usage.get("calls") == 2
            assert usage.get("duration_ms") == 31
            assert (
                usage.get("by_task", {})
                .get("document_agent.toc_anchor_confirm", {})
                .get("total_tokens")
                == 7
            )
            assert ((job.job_metadata or {}).get("stages") or {}).get(
                "timing_ms", {}
            ).get("worker.parse.document") == 800

        # Reset to text while structure_claimed_at is still fresh: both a duplicate
        # structure task and sweep must skip it rather than re-running or re-enqueuing.
        with Session(engine) as session:
            job = session.execute(select(Job).where(Job.job_id == job_id)).scalar_one()
            jr = session.execute(
                select(JobResult).where(JobResult.id == revision_id)
            ).scalar_one()
            job.job_metadata = {
                **dict(job.job_metadata or {}),
                "enrichment_status": "text",
            }
            jr.document_metadata = {
                **dict(jr.document_metadata or {}),
                "enrichment_status": "text",
            }
            session.commit()

        dup_res = execute_structure_enrichment(
            job_result_id=revision_id,
            result_storage_factory=lambda: storage,
        )
        assert dup_res["status"] == "skipped"
        sweep_while_claimed = sweep_progressive_enrichments_sync(
            structure_timeout_seconds=0
        )
        assert revision_id not in sweep_while_claimed["reenqueued_structures"]
        assert all(
            str(rev_id) != revision_id
            for rev_id, _scope_id in sweep_while_claimed["retried_scopes"]
        )
    finally:
        engine.dispose()


def _install_located_tree(
    monkeypatch: pytest.MonkeyPatch, *, engine: Any, suffix: str
) -> tuple[str, str, _InMemoryResultStorage]:
    """Record an unlocated two-chapter tree for a progressive revision."""
    from app.services.page_memory import scope_enrichment_service as service
    from shared.core.config import settings

    # No page vectors: the locate has no page-image search to run.
    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", False)
    with Session(engine) as session:
        doc_id, job_id, revision_id = _seed_text_baseline(session, suffix=suffix)
    _start_progressive_revision(
        engine, document_id=doc_id, job_id=job_id, revision_id=revision_id
    )
    _, target = service._load_and_validate_structure_target(job_result_id=revision_id)
    assert target is not None
    assert service._record_found_directory(
        job_result_id=revision_id,
        target=target,
        build=_chapter_build(located=False),
        phase_b_artifacts={},
    )
    storage = _InMemoryResultStorage({PHASE_B_SOURCE_PDF_REL: b"%PDF-1.4"})
    return job_id, revision_id, storage


def _take_locate_claim(engine: Any, revision_id: str) -> str | None:
    from shared.services.jobs.lifecycle.directory_titles import (
        take_directory_locate_claim,
    )
    from shared.utils.utc_now import utc_now_naive

    with Session(engine) as session:
        claim_generation = take_directory_locate_claim(
            session, job_result_id=revision_id, now=utc_now_naive()
        )
        session.commit()
    return claim_generation


def test_execute_directory_locate_records_pages_units_and_a_new_directory_version(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service
    from shared.models.database.webhook import WebhookEvent
    from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox
    from shared.services.jobs.progressive_ingestion import read_progressive_state

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    dispatched: list[str | None] = []
    monkeypatch.setattr(
        SyncJobWebhookOutbox,
        "enqueue_event_id_after_commit",
        lambda _self, event_id: dispatched.append(event_id),
    )
    requested: list[set[str] | None] = []

    def locate(*, add_dir: str, section_paths: set[str] | None, **_kw: object) -> Any:
        requested.append(section_paths)
        manifest = Path(add_dir) / PHASE_B_MANIFEST_REL
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("{}")
        (Path(add_dir) / PHASE_B_TITLE_VECTORS_REL).write_bytes(b"vectors")
        return _chapter_build(
            located=True,
            phase_b_refs=[
                PHASE_B_SOURCE_PDF_REL,
                PHASE_B_MANIFEST_REL,
                PHASE_B_TITLE_VECTORS_REL,
            ],
        )

    monkeypatch.setattr(service, "locate_directory_pages", locate)
    try:
        job_id, revision_id, storage = _install_located_tree(
            monkeypatch, engine=engine, suffix="locate-ok"
        )
        with Session(engine) as session:
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            state = read_progressive_state(revision.document_metadata)
            assert state is not None
            assert state.stages["structure"]["status"] == "complete"
            assert state.stages["structure"]["unlocated_titles"] == 2
            assert state.stages["vector_repair"]["status"] == "complete"
            assert _scope_rows(session, revision_id) == []
            section_id = _directory_titles(session, revision_id)["doc.pdf/Ch1"][0]

        claim_generation = _take_locate_claim(engine, revision_id)
        assert claim_generation is not None
        result = service.execute_directory_locate(
            job_result_id=revision_id,
            section_ids=[section_id],
            claim_generation=claim_generation,
            result_storage_factory=lambda: storage,
        )

        assert result == {
            "status": "located",
            "job_result_id": revision_id,
            "scope_count": 2,
            "unlocated_titles": 0,
        }
        assert requested == [{"doc.pdf/Ch1"}]
        with Session(engine) as session:
            assert {
                path: (record["page_start"], record["page_end"], record["scope_id"])
                for path, (_id, record) in _directory_titles(
                    session, revision_id
                ).items()
            } == {"doc.pdf/Ch1": (1, 2, "p1-2"), "doc.pdf/Ch2": (3, 4, "p3-4")}
            assert [
                (row.scope_id, row.state) for row in _scope_rows(session, revision_id)
            ] == [("p1-2", "coarse"), ("p3-4", "coarse")]
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            metadata = revision.document_metadata
            assert "directory_locate_claim" not in metadata
            assert metadata["latest_directory"]["directory_version"] == 2
            assert [
                (section["page_nums"], section["page_range_open"])
                for section in metadata["latest_directory"]["sections"]
            ] == [([1, 2], False), ([3, 4], False)]
            state = read_progressive_state(metadata)
            assert state is not None
            assert state.stages["structure"]["unlocated_titles"] == 0
            stored_manifest = metadata["page_memory_phase_b_artifacts"][
                PHASE_B_MANIFEST_REL
            ]
            assert stored_manifest in storage.uploaded_raw
            # The vectors title locating embedded are stored for its next run.
            assert PHASE_B_TITLE_VECTORS_REL in metadata["page_memory_phase_b"]
            assert (
                metadata["page_memory_phase_b_artifacts"][PHASE_B_TITLE_VECTORS_REL]
                in storage.uploaded_raw
            )
            events = list(
                session.scalars(
                    select(WebhookEvent).where(WebhookEvent.job_id == job_id)
                )
            )
            assert sorted(event.payload["directory_version"] for event in events) == [
                1,
                2,
            ]
            assert sorted(dispatched) == sorted(event.id for event in events)
    finally:
        engine.dispose()


def test_directory_marks_a_chapter_whose_range_is_still_open(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chapter located alone lists its first page and says its range is open."""
    from app.services.page_memory import scope_enrichment_service as service
    from app.services.page_memory.directory_tree import DirectorySection
    from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    monkeypatch.setattr(
        SyncJobWebhookOutbox,
        "enqueue_event_id_after_commit",
        lambda _self, _event_id: None,
    )

    def locate(*, add_dir: str, **_kw: object) -> Any:
        manifest = Path(add_dir) / PHASE_B_MANIFEST_REL
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("{}")
        # Ch1 is found; Ch2, where its range ends, is not. Ch3 is no longer searched.
        return service.DocumentDirectoryBuild(
            phase_b_refs=[PHASE_B_SOURCE_PDF_REL, PHASE_B_MANIFEST_REL],
            sections=[
                DirectorySection(
                    path="doc.pdf/Ch1", title="Ch1", level=1, page_start=1, page_end=None
                ),
                DirectorySection(
                    path="doc.pdf/Ch2", title="Ch2", level=1, page_start=None, page_end=None
                ),
                DirectorySection(
                    path="doc.pdf/Ch3",
                    title="Ch3",
                    level=1,
                    page_start=None,
                    page_end=None,
                    searched_out=True,
                ),
            ],
            scopes={},
            section_scopes={},
            unlocated_titles=1,
        )

    monkeypatch.setattr(service, "locate_directory_pages", locate)
    try:
        _job_id, revision_id, storage = _install_located_tree(
            monkeypatch, engine=engine, suffix="locate-open"
        )
        with Session(engine) as session:
            section_id = _directory_titles(session, revision_id)["doc.pdf/Ch1"][0]
        claim_generation = _take_locate_claim(engine, revision_id)
        assert claim_generation is not None
        service.execute_directory_locate(
            job_result_id=revision_id,
            section_ids=[section_id],
            claim_generation=claim_generation,
            result_storage_factory=lambda: storage,
        )
        with Session(engine) as session:
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            assert [
                (
                    section["page_nums"],
                    section["page_range_open"],
                    section["page_search_ended"],
                )
                for section in revision.document_metadata["latest_directory"]["sections"]
            ] == [([1], True, False), ([], False, False), ([], False, True)]
    finally:
        engine.dispose()


def test_execute_directory_locate_skips_a_claim_it_does_not_hold(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    called: list[bool] = []
    monkeypatch.setattr(
        service, "locate_directory_pages", lambda **_kw: called.append(True)
    )
    try:
        _job_id, revision_id, storage = _install_located_tree(
            monkeypatch, engine=engine, suffix="locate-busy"
        )
        held = _take_locate_claim(engine, revision_id)
        assert held is not None
        assert _take_locate_claim(engine, revision_id) is None
        with Session(engine) as session:
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            before = dict(revision.document_metadata)

        result = service.execute_directory_locate(
            job_result_id=revision_id,
            section_ids=None,
            claim_generation="another-claim",
            result_storage_factory=lambda: storage,
        )

        assert result == {"status": "skipped", "job_result_id": revision_id}
        assert called == []
        with Session(engine) as session:
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            assert revision.document_metadata == before
            assert before["directory_locate_claim"]["generation"] == held
            assert _scope_rows(session, revision_id) == []
    finally:
        engine.dispose()


def test_failing_directory_locate_releases_its_claim(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )

    def fail(**_kw: object) -> None:
        raise RuntimeError("locate boom")

    monkeypatch.setattr(service, "locate_directory_pages", fail)
    try:
        _job_id, revision_id, storage = _install_located_tree(
            monkeypatch, engine=engine, suffix="locate-fail"
        )

        claim_generation = _take_locate_claim(engine, revision_id)
        assert claim_generation is not None
        with pytest.raises(RuntimeError, match="locate boom"):
            service.execute_directory_locate(
                job_result_id=revision_id,
                section_ids=None,
                claim_generation=claim_generation,
                result_storage_factory=lambda: storage,
            )

        with Session(engine) as session:
            revision = session.get(JobResult, revision_id)
            assert revision is not None
            assert "directory_locate_claim" not in revision.document_metadata
            assert "latest_directory" not in revision.document_metadata
            assert _scope_rows(session, revision_id) == []
        assert _take_locate_claim(engine, revision_id) is not None
    finally:
        engine.dispose()


def test_sweeper_recovers_committed_queued_scope_without_broker_delivery(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from shared.core import celery_app as celery_app_mod
    from shared.core.config import app_config
    from shared.services.jobs.lifecycle.scope_enrichments import (
        sweep_progressive_enrichments_sync,
    )
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    sent: list[list[object]] = []

    class Broker:
        def send_task(self, name: str, args: list[object], **kwargs: object) -> None:
            del name, kwargs
            sent.append(args)

    monkeypatch.setattr(celery_app_mod, "get_celery_app", lambda: Broker())
    try:
        with Session(engine) as session:
            _, _, revision = _seed_published_coarse_doc(
                session, suffix="queued-gap", scope_states=[("p1-2", 1, 2, "queued")]
            )
            session.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision)
                .values(
                    updated_at=utc_now_naive()
                    - timedelta(seconds=app_config.TASK_TIME_LIMIT_SECONDS + 1)
                )
            )
            session.commit()
        sweep_progressive_enrichments_sync()
        assert [revision, "p1-2"] in sent
    finally:
        engine.dispose()


def test_late_scope_failure_cannot_override_recovered_claim(
    worker_contract_environment: None,
) -> None:
    from app.services.page_memory.scope_enrichment_service import (
        _claim_and_validate_scope,
    )
    from shared.services.jobs.lifecycle.scope_enrichments import (
        mark_scope_enrichment_failed,
    )
    from datetime import timedelta
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    try:
        with Session(engine) as session:
            _, _, revision = _seed_published_coarse_doc(
                session, suffix="late-failure", scope_states=[("p1-2", 1, 2, "queued")]
            )
        _, first = _claim_and_validate_scope(job_result_id=revision, scope_id="p1-2")
        assert first is not None
        with Session(engine) as session:
            session.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision)
                .values(updated_at=utc_now_naive() - timedelta(hours=2))
            )
            session.commit()
        _, second = _claim_and_validate_scope(job_result_id=revision, scope_id="p1-2")
        assert second is not None
        assert first.claim_generation != second.claim_generation
        mark_scope_enrichment_failed(
            job_result_id=revision,
            scope_id="p1-2",
            claim_generation=first.claim_generation,
        )
        with Session(engine) as session:
            row = session.scalars(
                select(DocumentScopeEnrichment).where(
                    DocumentScopeEnrichment.job_result_id == revision
                )
            ).one()
            assert row.state == "running"
            assert row.claim_generation == second.claim_generation
    finally:
        engine.dispose()


def test_final_upload_failure_recovers_without_reparsing_completed_scopes(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service
    from app.services.document_ingestion import scope_refinement
    from shared.models.schemas.progressive_ingestion import StoredSnapshot
    from shared.services.jobs.progressive_ingestion import (
        initialize_baseline_state,
        write_progressive_state,
        read_progressive_state,
    )

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    storage = _InMemoryResultStorage(_build_storage_inputs())
    try:
        with Session(engine) as db:
            doc_id, job_id, revision = _seed_published_coarse_doc(
                db,
                suffix="recover-final-upload",
                scope_states=[("p1-2", 1, 2, "refined")],
            )
            result = db.get(JobResult, revision)
            state = initialize_baseline_state(
                snapshot=StoredSnapshot(
                    snapshot_id="baseline",
                    stage="baseline",
                    job_id=job_id,
                    job_result_id=revision,
                    document_id=doc_id,
                    checksum="a" * 64,
                    archive_key="immutable/baseline.zip",
                ),
                missing_pages=[],
            )
            state.stages["structure"]["status"] = "complete"
            result.document_metadata = write_progressive_state(
                result.document_metadata, state
            )
            db.commit()
            target = service._build_claimed_target(
                document=db.get(Document, doc_id),
                job=db.get(Job, job_id),
                job_metadata=dict(db.get(Job, job_id).job_metadata or {}),
                source_file_name="doc.pdf",
            )
        calls: list[str] = []

        def package(**kwargs: object):
            calls.append("upload")
            if len(calls) == 1:
                raise RuntimeError("object storage interrupted")
            return StoredSnapshot(
                snapshot_id="final",
                stage="final",
                job_id=job_id,
                job_result_id=revision,
                document_id=doc_id,
                checksum="b" * 64,
                archive_key="immutable/final.zip",
            ), 10

        monkeypatch.setattr(
            scope_refinement, "regenerate_and_upload_full_package", package
        )
        scope_refinement.finalize_all_scopes_refined(
            job_result_id=revision, target=target, storage=storage, workspace_dir="/tmp",
            package_refs=service._page_package_refs(target),
        )
        with Session(engine) as db:
            state = read_progressive_state(
                db.get(JobResult, revision).document_metadata
            )
            assert state.stages["finalization"]["status"] == "failed"
            assert state.current_snapshot_id == "baseline"
        scope_refinement.finalize_all_scopes_refined(
            job_result_id=revision, target=target, storage=storage, workspace_dir="/tmp",
            package_refs=service._page_package_refs(target),
        )
        scope_refinement.finalize_all_scopes_refined(
            job_result_id=revision, target=target, storage=storage, workspace_dir="/tmp",
            package_refs=service._page_package_refs(target),
        )
        with Session(engine) as db:
            state = read_progressive_state(
                db.get(JobResult, revision).document_metadata
            )
            assert state.enhancement.status == "complete"
            assert state.current_snapshot_id == "final"
            assert [snapshot.archive_key for snapshot in state.snapshots] == [
                "immutable/baseline.zip",
                "immutable/final.zip",
            ]
            assert state.stages["finalization"]["attempts"] == 2
            assert len(calls) == 2
            assert (
                db.scalar(
                    select(DocumentScopeEnrichment.attempts).where(
                        DocumentScopeEnrichment.job_result_id == revision
                    )
                )
                == 0
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("has_initial_vectors", [True, False])
def test_vector_repair_retries_only_remaining_pages_and_keeps_successful_vectors(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    has_initial_vectors: bool,
) -> None:
    from types import SimpleNamespace
    from app.services.document_ingestion import scope_refinement
    from app.services.page_memory import (
        scope_enrichment_service as service,
        page_renderer,
    )
    from shared.services.ai import embedding
    from shared.models.schemas.progressive_ingestion import StoredSnapshot
    from shared.models.database.document import DocumentPageEmbedding
    from shared.services.jobs.progressive_ingestion import (
        initialize_baseline_state,
        write_progressive_state,
        read_progressive_state,
    )

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    storage = _InMemoryResultStorage(_build_storage_inputs())
    invalidations: list[str] = []
    from shared.services.retrieval import publication_scope_content

    monkeypatch.setattr(
        publication_scope_content,
        "bump_retrieval_namespace_cache_version_sync",
        lambda **kwargs: invalidations.append(kwargs["namespace"]),
    )
    rendered_pages: list[list[int]] = []

    def render(**kwargs: object):
        pages = list(kwargs["pages"])
        rendered_pages.append(pages)
        return [
            SimpleNamespace(page_index=page, image_path=f"page-{page}.jpg")
            for page in pages
        ]

    monkeypatch.setattr(page_renderer, "render_document_pages", render)
    vectors: list[list[list[float] | None]] = [
        ([[0.25] * 3072] if has_initial_vectors else [[0.25] * 3072, [0.25] * 3072])
        + [None],
        [[0.5] * 3072],
    ]
    monkeypatch.setattr(
        embedding, "embed_images", lambda *args, **kwargs: vectors.pop(0)
    )
    try:
        with Session(engine) as db:
            doc_id, job_id, revision = _seed_published_coarse_doc(
                db, suffix="repair-partial", scope_states=[("p1-3", 1, 3, "refined")]
            )
            result = db.get(JobResult, revision)
            state = initialize_baseline_state(
                snapshot=StoredSnapshot(
                    snapshot_id="baseline",
                    stage="baseline",
                    job_id=job_id,
                    job_result_id=revision,
                    document_id=doc_id,
                    checksum="a" * 64,
                    archive_key="baseline.zip",
                ),
                missing_pages=[2, 3] if has_initial_vectors else [1, 2, 3],
            )
            state.stages["structure"]["status"] = "complete"
            result.document_metadata = write_progressive_state(
                result.document_metadata, state
            )
            chunk = db.scalar(
                select(DocumentChunk).where(DocumentChunk.document_id == doc_id)
            )
            chunk.chunk_metadata = {**chunk.chunk_metadata, "page_nums": [1, 2, 3]}
            owner = chunk.chunk_id
            if has_initial_vectors:
                db.add(
                    DocumentPageEmbedding(
                        id="existing-page-one",
                        user_id="enrich-user-repair-partial",
                        namespace="ns-repair-partial",
                        document_id=doc_id,
                        job_result_id=revision,
                        chunk_id=owner,
                        page_num=1,
                        modality="visual",
                        model="test",
                        dims=3072,
                        embedding=[0.1] * 3072,
                    )
                )
            db.commit()
            target = service._build_claimed_target(
                document=db.get(Document, doc_id),
                job=db.get(Job, job_id),
                job_metadata=dict(db.get(Job, job_id).job_metadata or {}),
                source_file_name="doc.pdf",
            )
        for attempt in range(2):
            service._repair_missing_page_embeddings(
                job_result_id=revision,
                target=target,
                storage=storage,
                workspace_dir=str(tmp_path),
            )
            if attempt == 0:
                scope_refinement.finalize_all_scopes_refined(
                    job_result_id=revision,
                    target=target,
                    storage=storage,
                    workspace_dir=str(tmp_path),
                    package_refs=service._page_package_refs(target),
                )
                assert storage.uploaded_zips == [], (
                    "Missing required vectors must withhold final publication"
                )
        with Session(engine) as db:
            rows = db.scalars(
                select(DocumentPageEmbedding)
                .where(DocumentPageEmbedding.job_result_id == revision)
                .order_by(DocumentPageEmbedding.page_num)
            ).all()
            assert [row.page_num for row in rows] == [1, 2, 3]
            if has_initial_vectors:
                assert rows[0].id == "existing-page-one"
            assert (
                read_progressive_state(
                    db.get(JobResult, revision).document_metadata
                ).stages["vector_repair"]["status"]
                == "complete"
            )
        assert rendered_pages == [([2, 3] if has_initial_vectors else [1, 2, 3]), [3]]
        assert invalidations == [target.namespace, target.namespace]
    finally:
        engine.dispose()


def test_sweeper_stops_reclaiming_an_expired_third_scope_attempt(
    worker_contract_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from shared.core import celery_app as celery_app_module
    from shared.services.jobs.lifecycle.scope_enrichments import (
        sweep_progressive_enrichments_sync,
    )
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    sent: list[object] = []

    class Broker:
        def send_task(self, *args: object, **kwargs: object) -> None:
            sent.append(kwargs.get("args"))

    monkeypatch.setattr(celery_app_module, "get_celery_app", lambda: Broker())
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    try:
        with Session(engine) as db:
            _, _, revision = _seed_published_coarse_doc(
                db, suffix="bounded-scope", scope_states=[("p1-2", 1, 2, "running")]
            )
            db.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision)
                .values(attempts=3, updated_at=utc_now_naive() - timedelta(hours=2))
            )
            db.commit()
        sweep_progressive_enrichments_sync()
        with Session(engine) as db:
            row = db.scalars(
                select(DocumentScopeEnrichment).where(
                    DocumentScopeEnrichment.job_result_id == revision
                )
            ).one()
            assert row.state == "failed"
        assert [revision, "p1-2"] not in sent
    finally:
        engine.dispose()


def test_late_scope_publication_does_not_overwrite_a_recovered_claim(
    worker_contract_environment: None,
) -> None:
    from datetime import timedelta
    import pandas as pd
    from app.services.page_memory import scope_enrichment_service as service
    from shared.utils.utc_now import utc_now_naive

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    try:
        with Session(engine) as db:
            _, _, revision = _seed_published_coarse_doc(
                db, suffix="stale-publisher", scope_states=[("p1-2", 1, 2, "queued")]
            )
        _, first = service._claim_and_validate_scope(
            job_result_id=revision, scope_id="p1-2"
        )
        with Session(engine) as db:
            db.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision)
                .values(updated_at=utc_now_naive() - timedelta(hours=2))
            )
            db.commit()
        _, second = service._claim_and_validate_scope(
            job_result_id=revision, scope_id="p1-2"
        )
        called: list[bool] = []
        result = service.publish_and_mark_refined(
            job_result_id=revision,
            scope_id="p1-2",
            target=first,
            output=service.ScopeRefinementOutput(
                scope_id="p1-2",
                dataframe=pd.DataFrame(),
                chunks=[],
                section_summaries={},
                artifact_refs=set(),
            ),
            scope_publisher=lambda *args, **kwargs: called.append(True),
        )
        assert result is None
        assert called == []
        with Session(engine) as db:
            row = db.scalars(
                select(DocumentScopeEnrichment).where(
                    DocumentScopeEnrichment.job_result_id == revision
                )
            ).one()
            assert row.state == "running"
            assert row.claim_generation == second.claim_generation
    finally:
        engine.dispose()


def test_structure_publication_rejects_an_exhausted_stage_generation(
    worker_contract_environment: None,
) -> None:
    from app.services.page_memory import scope_enrichment_service as service
    from shared.models.schemas.progressive_ingestion import (
        StoredSnapshot,
        EnhancementProgress,
    )
    from shared.services.jobs.progressive_ingestion import (
        initialize_baseline_state,
        write_progressive_state,
    )

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    try:
        with Session(engine) as db:
            doc_id, job_id, revision = _seed_published_coarse_doc(
                db,
                suffix="exhausted-structure",
                scope_states=[("p1-2", 1, 2, "queued")],
            )
            state = initialize_baseline_state(
                snapshot=StoredSnapshot(
                    snapshot_id="baseline",
                    stage="baseline",
                    job_id=job_id,
                    job_result_id=revision,
                    document_id=doc_id,
                    checksum="a" * 64,
                    archive_key="baseline.zip",
                ),
                missing_pages=[],
            )
            state.stages["structure"] = {
                "status": "failed",
                "attempts": 3,
                "claim_generation": None,
            }
            state.enhancement = EnhancementProgress(status="failed", can_retry=True)
            result = db.get(JobResult, revision)
            result.document_metadata = write_progressive_state(
                {"structure_claim_generation": "old"}, state
            )
            db.commit()
            target = service._build_claimed_target(
                document=db.get(Document, doc_id),
                job=db.get(Job, job_id),
                job_metadata=dict(db.get(Job, job_id).job_metadata or {}),
                source_file_name="doc.pdf",
                claim_generation="old",
            )
        recorded = service._record_found_directory(
            job_result_id=revision,
            target=target,
            build=_chapter_build(located=True),
            phase_b_artifacts={},
        )
        assert recorded is False
        with Session(engine) as db:
            assert [(row.scope_id, row.state) for row in _scope_rows(db, revision)] == [
                ("p1-2", "queued")
            ]
            assert _directory_titles(db, revision) == {}
    finally:
        engine.dispose()


@pytest.mark.parametrize("failure", ["time_limit", "error"])
def test_failed_structure_build_is_queued_again_until_its_attempts_are_used(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    import gevent
    from celery.concurrency.gevent import apply_timeout

    from app.services.page_memory import scope_enrichment_service as service
    from shared.core import celery_app as celery_app_mod
    from shared.models.schemas.progressive_ingestion import StoredSnapshot
    from shared.services.jobs.lifecycle.scope_enrichments import (
        BUILD_STRUCTURE_TASK_NAME,
    )
    from shared.services.jobs.progressive_ingestion import (
        initialize_baseline_state,
        read_progressive_state,
        write_progressive_state,
    )

    del worker_contract_environment
    sent: list[tuple[str, list[object], object]] = []

    class _FakeCelery:
        def send_task(self, name: str, args: list[object], **options: object) -> None:
            sent.append((name, args, options.get("countdown")))

    class _TaskTimeLimit(gevent.Timeout):
        """Celery's timer for the running task, fired by the build below."""

        def __init__(self, seconds: float) -> None:
            super().__init__(seconds)
            time_limits.append(self)

    def fail_build(**_kwargs: object) -> None:
        if failure == "error":
            raise RuntimeError("model unavailable")
        raise time_limits[-1]

    monkeypatch.setattr(celery_app_mod, "get_celery_app", _FakeCelery)
    monkeypatch.setattr(service, "_download_phase_b_inputs", fail_build)
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    revision = ""
    time_limits: list[gevent.Timeout] = []
    timeouts: list[float] = []
    outcomes: list[object] = []

    def run_task() -> None:
        """Run the build the way Celery's gevent pool runs a task."""

        def execute(target: Any, args: Any, kwargs: Any, *_rest: Any, **_options: Any) -> None:
            try:
                outcomes.append(target(*args, **kwargs))
            except RuntimeError as error:
                outcomes.append(str(error))

        apply_timeout(
            service.execute_structure_enrichment,
            kwargs={
                "job_result_id": revision,
                "result_storage_factory": lambda: _InMemoryResultStorage({}),
            },
            getpid=os.getpid,
            timeout=3600.0,
            timeout_callback=lambda _soft, timeout: timeouts.append(timeout),
            Timeout=_TaskTimeLimit,
            apply_target=execute,
        )

    try:
        with Session(engine) as db:
            doc_id, job_id, revision = _seed_published_coarse_doc(
                db,
                suffix=f"structure-{failure}",
                scope_states=[("p1-2", 1, 2, "coarse")],
            )
            state = initialize_baseline_state(
                snapshot=StoredSnapshot(
                    snapshot_id="baseline",
                    stage="baseline",
                    job_id=job_id,
                    job_result_id=revision,
                    document_id=doc_id,
                    checksum="a" * 64,
                    archive_key="baseline.zip",
                ),
                missing_pages=[],
            )
            result = db.get(JobResult, revision)
            assert result is not None
            result.document_metadata = write_progressive_state(
                {"enrichment_status": "text"}, state
            )
            job = db.get(Job, job_id)
            assert job is not None
            job.job_metadata = {
                **(job.job_metadata or {}),
                "enrichment_status": "text",
            }
            db.commit()

        for attempt in (1, 2, 3):
            run_task()
            with Session(engine) as db:
                result = db.get(JobResult, revision)
                assert result is not None
                metadata = dict(result.document_metadata or {})
                state = read_progressive_state(metadata)
            assert state is not None
            assert "structure_claimed_at" not in metadata
            assert state.stages["structure"]["status"] == "failed"
            assert state.stages["structure"]["attempts"] == attempt
            assert state.enhancement.status == ("failed" if attempt == 3 else "running")
            assert state.enhancement.can_retry is (attempt == 3)
            assert sent == [(BUILD_STRUCTURE_TASK_NAME, [revision], 120)] * attempt

        if failure == "time_limit":
            assert timeouts == [3600.0] * 3
            assert outcomes == []
        else:
            assert timeouts == []
            assert outcomes == ["model unavailable"] * 3

        # The task queued by the last attempt finds nothing left to claim.
        run_task()
        assert outcomes[-1] == {"status": "skipped", "job_result_id": revision}
        assert len(sent) == 3
    finally:
        engine.dispose()


def test_recovery_cannot_overwrite_a_concurrent_manual_retry(
    worker_contract_environment: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event, current_thread
    from sqlalchemy import event
    from app.services.page_memory import scope_enrichment_service as service
    from shared.models.schemas.progressive_ingestion import StoredSnapshot
    from shared.services.jobs.progressive_ingestion import (
        initialize_baseline_state,
        read_progressive_state,
        write_progressive_state,
    )
    from shared.services.jobs.progressive_retry import renew_failed_enhancement

    del worker_contract_environment
    engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    has_scope_read: Event = Event()
    has_retry_started: Event = Event()
    has_retry_finished: Event = Event()
    try:
        with Session(engine) as db:
            document_id, job_id, revision_id = _seed_published_coarse_doc(
                db,
                suffix="recovery-retry-race",
                scope_states=[("p1-2", 1, 2, "failed")],
            )
            revision = db.get(JobResult, revision_id)
            assert revision is not None
            state = initialize_baseline_state(
                snapshot=StoredSnapshot(
                    snapshot_id="baseline",
                    stage="baseline",
                    job_id=job_id,
                    job_result_id=revision_id,
                    document_id=document_id,
                    checksum="a" * 64,
                    archive_key="baseline.zip",
                ),
                missing_pages=[],
            )
            state.enhancement.status = "running"
            revision.document_metadata = write_progressive_state({}, state)
            db.execute(
                update(DocumentScopeEnrichment)
                .where(DocumentScopeEnrichment.job_result_id == revision_id)
                .values(attempts=3)
            )
            db.commit()

        @contextmanager
        def database():
            with Session(engine) as db:
                yield db
                db.commit()

        def pause_scope_read(connection, cursor, statement, parameters, context, many):
            del connection, cursor, parameters, context, many
            if current_thread().name.startswith(
                "recovery-race"
            ) and statement.startswith("SELECT document_scope_enrichments.state"):
                has_scope_read.set()
                assert has_retry_started.wait(5)
                # A guarded recovery keeps the retry blocked until its commit.
                has_retry_finished.wait(0.5)

        event.listen(engine, "after_cursor_execute", pause_scope_read)
        monkeypatch.setattr(service, "get_sync_db_context", database)

        def retry() -> None:
            assert has_scope_read.wait(5)
            has_retry_started.set()
            with Session(engine) as db:
                db.execute(
                    select(Document)
                    .where(Document.document_id == document_id)
                    .with_for_update()
                ).scalar_one()
                revision = db.execute(
                    select(JobResult)
                    .where(JobResult.id == revision_id)
                    .with_for_update(of=JobResult)
                ).scalar_one()
                state = read_progressive_state(revision.document_metadata)
                assert state is not None
                state.enhancement.status = "failed"
                state.enhancement.can_retry = True
                renewed = renew_failed_enhancement(state, job_id=job_id)
                revision.document_metadata = write_progressive_state({}, renewed)
                db.execute(
                    update(DocumentScopeEnrichment)
                    .where(DocumentScopeEnrichment.job_result_id == revision_id)
                    .values(state="coarse", attempts=0, claim_generation=None)
                )
                db.commit()
            has_retry_finished.set()

        with ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="recovery-race"
        ) as executor:
            recovery = executor.submit(
                service.execute_progressive_recovery, job_result_id=revision_id
            )
            renewal = executor.submit(retry)
            assert recovery.result(timeout=10)["status"] == "failed"
            renewal.result(timeout=10)
        with Session(engine) as db:
            state = read_progressive_state(
                db.get(JobResult, revision_id).document_metadata
            )
            assert state is not None
            assert state.enhancement.attempt == 2
            assert state.enhancement.status == "pending"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("visual_retrieval", "key", "expected"),
    [
        (True, "test-key", ("pending", [2, 3])),
        (True, "", ("complete", [])),
        (False, "test-key", ("complete", [])),
    ],
)
def test_vector_repair_waits_only_when_page_vectors_can_be_made(
    monkeypatch: pytest.MonkeyPatch,
    visual_retrieval: bool,
    key: str,
    expected: tuple[str, list[int]],
) -> None:
    """Switch off or no embedding key: no repair could add a vector, so the stage is complete."""
    from app.services.page_memory.scope_enrichment_service import settle_vector_repair
    from shared.core.config import settings

    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", visual_retrieval)
    from shared.services.ai.embedding import multimodal_client

    # The client keeps the settings it was imported with.
    monkeypatch.setattr(multimodal_client.settings, "VERCEL_KEY", key)
    settled = settle_vector_repair(
        {"status": "pending", "attempts": 0, "pending_pages": [2, 3]},
        remaining_pages=[2, 3],
    )
    assert (settled["status"], settled["pending_pages"]) == expected
