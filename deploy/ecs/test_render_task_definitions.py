"""Contracts for ECS task-definition rendering."""

import json
from pathlib import Path

import pytest

from render_task_definitions import (
    render_template,
    validate_rendered_definition,
)


TEMPLATE_DIRECTORY: Path = Path(__file__).parent
RENDER_VARIABLES: dict[str, str] = {
    "API_IMAGE": "api-image",
    "WORKER_IMAGE": "worker-image",
    "EXECUTION_ROLE_ARN": "execution-role",
    "API_TASK_ROLE_ARN": "api-role",
    "WORKER_TASK_ROLE_ARN": "worker-role",
    "SECRETS_ARN": "secrets-arn",
    "DEPLOYMENT_ENVIRONMENT": "staging",
    "RUNTIME_ENVIRONMENT": "staging",
    "APP_ENV": "staging",
    "DB_SSL_MODE": "require",
    "API_DB_POOL_SIZE": "5",
    "API_DB_MAX_OVERFLOW": "5",
    "WORKER_DB_SYNC_POOL_SIZE": "2",
    "WORKER_DB_SYNC_MAX_OVERFLOW": "2",
    "S3_BUCKET_NAME": "knowhere-storage-staging",
    "INTERNAL_DASHBOARD_ENDPOINT": "https://staging.knowhereto.ai",
    "FRONTEND_URL": "https://staging.knowhereto.ai",
    "API_WEBHOOK_ENDPOINT": "https://api-staging.knowhereto.ai/v1/internal/s3-events",
    "SNS_TOPIC_ARN": "arn:aws:sns:us-east-1:107424103509:knowhere-staging-s3-events",
    "QSTASH_CALLBACK_BASE_URL": "https://api-staging.knowhereto.ai/api/v1",
    "API_CPU": "256",
    "API_MEMORY": "1024",
    "WORKER_CPU": "2048",
    "WORKER_MEMORY": "4096",
}

SHARED_STAGING_ENVIRONMENT: dict[str, str] = {
    "ALI_URL": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions",
    "ARK_URL": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
    "BROKER_POOL_LIMIT": "5",
    "DS_URL": "https://api.deepseek.com/v1/chat/completions",
    "EMBEDDING_MODEL": "google/gemini-embedding-2",
    "S3_TEMP_PATH": "/tmp",
    "SUPPORTED_EXTENSIONS": ".doc,.docx,.pdf,.txt,.xls,.xlsx,.csv,.tsv,.pptx,.jpg,.jpeg,.png,.gif,.webp,.bmp,.tif,.tiff,.heic,.heif,.md,.html,.htm,.mp3,.wav,.m4a,.aac,.flac,.ogg,.opus,.mp4,.mov,.webm,.mkv",
    "TMP_PATH": "/tmp/aismart_bid",
}

@pytest.mark.parametrize(
    "template_name",
    ("task-definition-api.staging.json", "task-definition-worker.staging.json"),
)
def test_production_storage_can_use_a_different_region(
    tmp_path: Path, template_name: str
) -> None:
    output_path = tmp_path / "production.json"
    bucket = "knowhere-test-singapore"
    topic = "arn:aws:sns:ap-southeast-1:107424103509:knowhere-test"
    render_template(
        TEMPLATE_DIRECTORY / template_name,
        output_path,
        {
            **RENDER_VARIABLES,
            "DEPLOYMENT_ENVIRONMENT": "prod",
            "RUNTIME_ENVIRONMENT": "production",
            "S3_BUCKET_NAME": bucket,
            "S3_REGION": "ap-southeast-1",
            "SNS_TOPIC_ARN": topic,
        },
    )
    definition = json.loads(output_path.read_text(encoding="utf-8"))
    environment = {
        entry["name"]: entry["value"]
        for entry in definition["containerDefinitions"][0]["environment"]
    }
    assert environment["S3_BUCKET_NAME"] == bucket
    assert environment["S3_RESULTS_BUCKET"] == bucket
    assert environment["S3_REGION"] == "ap-southeast-1"
    assert environment["SNS_TOPIC_ARN"] == topic
    assert environment["AWS_REGION"] == "us-east-1"


API_STAGING_ENVIRONMENT: dict[str, str] = {
    **SHARED_STAGING_ENVIRONMENT,
    "DB_MAX_OVERFLOW": "5",
    "DB_POOL_SIZE": "5",
    "DB_POOL_RECYCLE": "-1",
}

WORKER_STAGING_ENVIRONMENT: dict[str, str] = {
    **SHARED_STAGING_ENVIRONMENT,
    "ALL_DF_COLS": "content,path,type,length,keywords,summary,know_id,tokens,connectto,addtime,page_nums",
    "DB_SYNC_MAX_OVERFLOW": "2",
    "DB_SYNC_POOL_SIZE": "2",
    "HIERARCHY_LLM_MODEL": "deepseek-flash",
    "IMAGE_MODEL": "deepseek-flash",
    "SPEECH_MODEL": "fun-asr",
    "MEDIA_MAX_DURATION_FREE_SECONDS": "3600",
    "MEDIA_MAX_DURATION_PAID_SECONDS": "7200",
    "NORMOL_MODEL": "deepseek-flash",
    "REDIS_SYNC_MAX_CONNECTIONS": "200",
    "SUMMARY_LLM_MAX_CONCURRENT": "8",
    "PAGE_MEMORY_EMBED_CONCURRENCY": "10",
    "WORKER_CONCURRENCY": "10",
}

STAGING_OPENSEARCH: dict[str, str] = {
    "STAGING_OPENSEARCH_URL": "https://opensearch.example.internal:9200",
    "STAGING_OPENSEARCH_INDEX_PREFIX": "knowhere-staging-lexical-v1",
    "STAGING_OPENSEARCH_API_TLS_PARAMETER": (
        "arn:aws:ssm:us-east-1:123456789012:parameter/knowhere/staging/opensearch/api"
    ),
    "STAGING_OPENSEARCH_WORKER_TLS_PARAMETER": (
        "arn:aws:ssm:us-east-1:123456789012:parameter/knowhere/staging/opensearch/worker"
    ),
}


@pytest.mark.parametrize("service", ["api", "worker"])
@pytest.mark.parametrize("backend", [None, "opensearch"])
def test_staging_opensearch_uses_role_specific_tls(
    tmp_path: Path, service: str, backend: str | None
) -> None:
    output_path = tmp_path / f"{service}.json"
    variables = {**RENDER_VARIABLES, **STAGING_OPENSEARCH}
    if backend is not None:
        variables["STAGING_LEXICAL_BACKEND"] = backend
    render_template(TEMPLATE_DIRECTORY / f"task-definition-{service}.staging.json", output_path, variables)
    container = json.loads(output_path.read_text())["containerDefinitions"][0]
    environment = {item["name"]: item["value"] for item in container["environment"]}
    secrets = {item["name"]: item["valueFrom"] for item in container["secrets"]}
    assert environment["KNOWHERE_LEXICAL_BACKEND"] == (backend or "postgresql")
    assert environment["KNOWHERE_INDEXING_TIMEOUT_SECONDS"] == "60"
    assert environment["KNOWHERE_OPENSEARCH_URL"] == STAGING_OPENSEARCH["STAGING_OPENSEARCH_URL"]
    assert environment["KNOWHERE_OPENSEARCH_INDEX_PREFIX"] == STAGING_OPENSEARCH["STAGING_OPENSEARCH_INDEX_PREFIX"]
    assert (environment["KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT"], environment["KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK"],
        environment["KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK"]) == ("100", "90", "80")
    assert secrets["KNOWHERE_STAGING_NATIVE_TLS"] == STAGING_OPENSEARCH[
        f"STAGING_OPENSEARCH_{service.upper()}_TLS_PARAMETER"
    ]
    assert "KNOWHERE_STAGING_NATIVE_TLS" not in environment
    assert container["entryPoint"] == [
        "/app/venv/bin/python", "-m", "shared.services.retrieval.lexical.staging_entrypoint", service
    ]


def test_staging_opensearch_rejects_reused_role_credentials(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="distinct staging TLS parameters"):
        render_template(
            TEMPLATE_DIRECTORY / "task-definition-api.staging.json",
            tmp_path / "api.json",
            {
                **RENDER_VARIABLES,
                **STAGING_OPENSEARCH,
                "STAGING_OPENSEARCH_WORKER_TLS_PARAMETER": STAGING_OPENSEARCH[
                    "STAGING_OPENSEARCH_API_TLS_PARAMETER"
                ],
            },
        )


@pytest.mark.parametrize("service", ["api", "worker"])
def test_staging_opensearch_inputs_cannot_change_production_rendering(
    tmp_path: Path, service: str
) -> None:
    variables = {**RENDER_VARIABLES, "DEPLOYMENT_ENVIRONMENT": "prod",
                 "RUNTIME_ENVIRONMENT": "production", "APP_ENV": "production"}
    template = TEMPLATE_DIRECTORY / f"task-definition-{service}.staging.json"
    output_path = tmp_path / f"{service}.json"
    render_template(template, output_path, variables)
    before = output_path.read_bytes()
    render_template(template, output_path, {**variables, **STAGING_OPENSEARCH})
    assert output_path.read_bytes() == before
    environment = json.loads(before)["containerDefinitions"][0]["environment"]
    assert all(item["name"] != "DB_POOL_RECYCLE" for item in environment)


@pytest.mark.parametrize(
    "template_name",
    ["task-definition-api.staging.json", "task-definition-worker.staging.json"],
)
def test_staging_templates_render_without_long_lived_s3_keys(
    tmp_path: Path,
    template_name: str,
) -> None:
    """Both templates render and exclude explicit S3 credential variables."""
    output_path: Path = tmp_path / template_name
    render_template(
        TEMPLATE_DIRECTORY / template_name,
        output_path,
        RENDER_VARIABLES,
    )

    rendered: dict[str, object] = json.loads(output_path.read_text(encoding="utf-8"))
    validate_rendered_definition(rendered)
    assert rendered["requiresCompatibilities"] == ["FARGATE"]
    assert "${" not in output_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "template_name",
    ["task-definition-api.staging.json", "task-definition-worker.staging.json"],
)
def test_production_templates_publish_webhooks_in_the_token_region(
    tmp_path: Path,
    template_name: str,
) -> None:
    """Both production containers keep the approved QStash region on release."""
    output_path: Path = tmp_path / template_name
    render_template(
        TEMPLATE_DIRECTORY / template_name,
        output_path,
        {
            **RENDER_VARIABLES,
            "DEPLOYMENT_ENVIRONMENT": "prod",
            "RUNTIME_ENVIRONMENT": "production",
            "APP_ENV": "production",
            "QSTASH_BASE_URL": "https://qstash-us-east-1.upstash.io",
        },
    )
    rendered: dict[str, object] = json.loads(output_path.read_text(encoding="utf-8"))
    containers: list[dict[str, object]] = rendered["containerDefinitions"]
    for container in containers:
        environment: list[dict[str, str]] = container["environment"]
        region_entries: list[dict[str, str]] = [
            entry for entry in environment if entry["name"] == "QSTASH_BASE_URL"
        ]
        assert region_entries == [
            {"name": "QSTASH_BASE_URL", "value": "https://qstash-us-east-1.upstash.io"}
        ]


@pytest.mark.parametrize(
    ("deployment_environment", "origin"),
    [("staging", "https://hipo-staging.vercel.app"), ("prod", "https://hipohipo.ai")],
)
@pytest.mark.parametrize(
    "template_name",
    ["task-definition-api.staging.json", "task-definition-worker.staging.json"],
)
def test_task_definitions_ignore_the_obsolete_hipo_callback_origin(
    tmp_path: Path,
    deployment_environment: str,
    origin: str,
    template_name: str,
) -> None:
    output_path: Path = tmp_path / template_name
    render_template(
        TEMPLATE_DIRECTORY / template_name,
        output_path,
        {
            **RENDER_VARIABLES,
            "DEPLOYMENT_ENVIRONMENT": deployment_environment,
            "KNOWHERE_HIPO_CALLBACK_ORIGIN": origin,
        },
    )

    rendered = json.loads(output_path.read_text(encoding="utf-8"))
    for container in rendered["containerDefinitions"]:
        environment = {entry["name"]: entry["value"] for entry in container["environment"]}
        assert "KNOWHERE_HIPO_CALLBACK_ORIGIN" not in environment


@pytest.mark.parametrize(
    ("template_name", "container_name", "expected_environment"),
    [
        (
            "task-definition-api.staging.json",
            "api",
            API_STAGING_ENVIRONMENT,
        ),
        (
            "task-definition-worker.staging.json",
            "worker",
            WORKER_STAGING_ENVIRONMENT,
        ),
    ],
)
def test_staging_templates_preserve_expected_staging_configuration(
    tmp_path: Path,
    template_name: str,
    container_name: str,
    expected_environment: dict[str, str],
) -> None:
    """Fargate preserves the verified staging settings captured on 2026-08-13."""
    output_path: Path = tmp_path / template_name
    render_template(
        TEMPLATE_DIRECTORY / template_name,
        output_path,
        RENDER_VARIABLES,
    )
    definition: dict[str, object] = json.loads(output_path.read_text(encoding="utf-8"))
    container_definitions: list[dict[str, object]] = definition[
        "containerDefinitions"
    ]
    container: dict[str, object] = next(
        item for item in container_definitions if item.get("name") == container_name
    )
    environment: list[dict[str, str]] = container["environment"]
    environment_values: dict[str, str] = {
        item["name"]: item["value"] for item in environment
    }

    for name, value in expected_environment.items():
        assert environment_values[name] == value
    assert "KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS" not in environment_values
    assert "RESULT_UPLOAD_CONCURRENCY" not in environment_values


def test_staging_worker_preserves_evidence_selected_capacity(tmp_path: Path) -> None:
    """Worker capacity matches the staging load evidence recorded in issue 22."""
    output_path: Path = tmp_path / "task-definition-worker.staging.json"
    render_template(
        TEMPLATE_DIRECTORY / "task-definition-worker.staging.json",
        output_path,
        RENDER_VARIABLES,
    )
    definition: dict[str, object] = json.loads(output_path.read_text(encoding="utf-8"))

    # The measured production-envelope replay rejected 1-vCPU tasks and passed
    # on two fixed 2-vCPU tasks, so CD must not restore the rejected task size.
    assert definition["cpu"] == "2048"
    assert definition["memory"] == "4096"


def test_staging_api_preserves_selected_capacity(tmp_path: Path) -> None:
    """API capacity remains at the verified staging size."""
    output_path: Path = tmp_path / "task-definition-api.staging.json"
    render_template(
        TEMPLATE_DIRECTORY / "task-definition-api.staging.json",
        output_path,
        RENDER_VARIABLES,
    )
    definition: dict[str, object] = json.loads(output_path.read_text(encoding="utf-8"))

    assert definition["cpu"] == "256"
    assert definition["memory"] == "1024"


def test_renderer_rejects_forbidden_s3_credential_variable() -> None:
    """Task definitions must never inject long-lived S3 credentials."""
    definition: dict[str, object] = {
        "containerDefinitions": [
            {"environment": [{"name": "S3_ACCESS_KEY_ID", "value": "bad"}]}
        ]
    }

    with pytest.raises(ValueError, match="forbidden S3 credentials"):
        validate_rendered_definition(definition)


def test_renderer_rejects_unresolved_placeholders() -> None:
    """Deployment cannot proceed with missing substitution values."""
    definition: dict[str, object] = {
        "containerDefinitions": [{"environment": []}],
        "image": "${API_IMAGE}",
    }

    with pytest.raises(ValueError, match="Unresolved task-definition placeholders"):
        validate_rendered_definition(definition)


PRODUCTION_VARIABLES: dict[str, str] = {
    **RENDER_VARIABLES,
    "DEPLOYMENT_ENVIRONMENT": "prod",
    "RUNTIME_ENVIRONMENT": "production",
    "APP_ENV": "production",
}
PRODUCTION_OPENSEARCH: dict[str, str] = {
    "PROD_OPENSEARCH_URL": "https://opensearch.example.internal:9200",
    "PROD_OPENSEARCH_API_TLS_PARAMETER": (
        "arn:aws:ssm:us-east-1:123456789012:parameter/knowhere/prod/opensearch/runtime-api"
    ),
    "PROD_OPENSEARCH_WORKER_TLS_PARAMETER": (
        "arn:aws:ssm:us-east-1:123456789012:parameter/knowhere/prod/opensearch/runtime-worker"
    ),
}


def _renderProduction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, isEnabled: bool, backend: str | None,
) -> dict[str, dict[str, object]]:
    import sys

    from render_task_definitions import main

    for name, value in {**PRODUCTION_VARIABLES, **PRODUCTION_OPENSEARCH}.items():
        monkeypatch.setenv(name, value)
    if backend is None:
        monkeypatch.delenv("PROD_LEXICAL_BACKEND", raising=False)
    else:
        monkeypatch.setenv("PROD_LEXICAL_BACKEND", backend)
    arguments = ["render", "--environment", "production", "--output-dir", str(tmp_path)]
    if isEnabled:
        arguments.append("--production-opensearch")
    monkeypatch.setattr(sys, "argv", arguments)
    main()
    return {
        service: json.loads((tmp_path / f"knowhere-{service}-prod.json").read_text())["containerDefinitions"][0]
        for service in ("api", "worker")
    }


def test_production_limits_attachment_uploads_only_on_workers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    containers = _renderProduction(monkeypatch, tmp_path, isEnabled=True, backend="opensearch")
    for service, container in containers.items():
        limits: list[str] = [
            item["value"] for item in container["environment"] if item["name"] == "RESULT_UPLOAD_CONCURRENCY"
        ]
        assert limits == (["4"] if service == "worker" else [])


@pytest.mark.parametrize("backend", ["postgresql", "opensearch"])
def test_production_cli_renders_the_backend_read_by_the_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    containers = _renderProduction(monkeypatch, tmp_path, isEnabled=True, backend=backend)
    for service, container in containers.items():
        environment = {item["name"]: item["value"] for item in container["environment"]}
        secrets = {item["name"]: item["valueFrom"] for item in container["secrets"]}
        assert environment["KNOWHERE_LEXICAL_BACKEND"] == backend
        assert environment["KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS"] == "2097152"
        assert environment["KNOWHERE_INDEXING_TIMEOUT_SECONDS"] == "60"
        assert environment["KNOWHERE_OPENSEARCH_URL"] == PRODUCTION_OPENSEARCH["PROD_OPENSEARCH_URL"]
        assert environment["KNOWHERE_OPENSEARCH_INDEX_PREFIX"] == "knowhere-prod-lexical-v1"
        assert (environment["KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT"], environment["KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK"],
            environment["KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK"]) == ("600", "540", "480")
        assert secrets["KNOWHERE_PROD_NATIVE_TLS"] == PRODUCTION_OPENSEARCH[
            f"PROD_OPENSEARCH_{service.upper()}_TLS_PARAMETER"
        ]
        assert "KNOWHERE_STAGING_NATIVE_TLS" not in secrets
        assert container["entryPoint"] == [
            "/app/venv/bin/python", "-m", "shared.services.retrieval.lexical.ecs_entrypoint", service
        ]


@pytest.mark.parametrize("backend", [None, "postgresql"])
def test_production_cli_without_opensearch_keeps_the_postgresql_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str | None
) -> None:
    containers = _renderProduction(monkeypatch, tmp_path, isEnabled=False, backend=backend)
    for container in containers.values():
        environment = {item["name"]: item["value"] for item in container["environment"]}
        secrets = {item["name"]: item["valueFrom"] for item in container["secrets"]}
        assert "KNOWHERE_LEXICAL_BACKEND" not in environment
        assert environment["KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS"] == "2097152"
        assert "KNOWHERE_PROD_NATIVE_TLS" not in secrets


def test_production_cli_refuses_opensearch_without_its_tls_attachment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="requires --production-opensearch"):
        _renderProduction(monkeypatch, tmp_path, isEnabled=False, backend="opensearch")


def test_production_render_rejects_an_unknown_backend(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported production lexical backend"):
        render_template(
            TEMPLATE_DIRECTORY / "task-definition-api.staging.json",
            tmp_path / "api.json",
            {**PRODUCTION_VARIABLES, **PRODUCTION_OPENSEARCH, "PROD_LEXICAL_BACKEND": "elastic"},
        )


@pytest.mark.parametrize(
    "worker_parameter",
    ["", STAGING_OPENSEARCH["STAGING_OPENSEARCH_WORKER_TLS_PARAMETER"],
     PRODUCTION_OPENSEARCH["PROD_OPENSEARCH_API_TLS_PARAMETER"]],
)
def test_production_render_rejects_missing_or_wrong_role_tls(
    tmp_path: Path, worker_parameter: str
) -> None:
    with pytest.raises(ValueError, match="production OpenSearch|production TLS"):
        render_template(
            TEMPLATE_DIRECTORY / "task-definition-worker.staging.json",
            tmp_path / "worker.json",
            {
                **PRODUCTION_VARIABLES,
                **PRODUCTION_OPENSEARCH,
                "PROD_OPENSEARCH_WORKER_TLS_PARAMETER": worker_parameter,
            },
        )


@pytest.mark.parametrize("repository", [None, "knowhere-prod-full"])
def test_production_backup_check_is_opt_in_and_only_on_workers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repository: str | None
) -> None:
    if repository is None:
        monkeypatch.delenv("PROD_OPENSEARCH_BACKUP_REPOSITORY", raising=False)
    else:
        monkeypatch.setenv("PROD_OPENSEARCH_BACKUP_REPOSITORY", repository)
    containers = _renderProduction(monkeypatch, tmp_path, isEnabled=True, backend="opensearch")
    for service, container in containers.items():
        values = [item["value"] for item in container["environment"]
            if item["name"] == "KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY"]
        assert values == ([repository] if repository and service == "worker" else [])
