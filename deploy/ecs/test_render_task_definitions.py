"""Contracts for ECS task-definition rendering."""

import json
from pathlib import Path
import re
import sys
from typing import TypedDict

import pytest
import yaml

from render_task_definitions import (
    OPENSEARCH_SETTINGS,
    OPENSEARCH_VARIABLES,
    OPTIONAL_SETTINGS,
    main,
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
    "KNOWHERE_LEXICAL_BACKEND": "opensearch",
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
}

WORKER_STAGING_ENVIRONMENT: dict[str, str] = {
    **SHARED_STAGING_ENVIRONMENT,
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
    "WORKER_TASK_CPU_UNITS": "2048",
}

def build_opensearch(environment: str) -> dict[str, str]:
    """Return the OpenSearch inputs one deployment passes to the renderer."""
    parameter: str = f"arn:aws:ssm:us-east-1:123456789012:parameter/knowhere/{environment}/opensearch/runtime"
    return {
        "KNOWHERE_OPENSEARCH_URL": "https://opensearch.example.internal:9200",
        "KNOWHERE_OPENSEARCH_INDEX_PREFIX": f"knowhere-{environment}-lexical-v1",
        "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT": "100",
        "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK": "90",
        "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK": "80",
        "OPENSEARCH_API_TLS_PARAMETER": f"{parameter}-api",
        "OPENSEARCH_WORKER_TLS_PARAMETER": f"{parameter}-worker-01a1ac05",
    }


DEPLOYMENTS: dict[str, dict[str, str]] = {
    "staging": RENDER_VARIABLES,
    "prod": {**RENDER_VARIABLES, "DEPLOYMENT_ENVIRONMENT": "prod",
             "RUNTIME_ENVIRONMENT": "production", "APP_ENV": "production"},
}


class _Container(TypedDict):
    name: str
    environment: list[dict[str, str]]
    secrets: list[dict[str, str]]
    entryPoint: list[str]


def read_containers(path: Path) -> list[_Container]:
    return json.loads(path.read_text(encoding="utf-8"))["containerDefinitions"]


def render_containers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deployment: str, inputs: dict[str, str], *, has_opensearch: bool = True,
) -> dict[str, _Container]:
    """Run the renderer as a release does and return both containers."""
    variables: dict[str, str] = {**DEPLOYMENTS[deployment], **inputs}
    for name in (*OPENSEARCH_VARIABLES, *OPTIONAL_SETTINGS):
        monkeypatch.delenv(name, raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    arguments: list[str] = ["render", "--environment", variables["RUNTIME_ENVIRONMENT"], "--output-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*arguments, "--opensearch"] if has_opensearch else arguments)
    main()
    return {
        service: read_containers(tmp_path / f"knowhere-{service}-{deployment}.json")[0]
        for service in ("api", "worker")
    }


def read_environment(container: _Container) -> dict[str, str]:
    return {item["name"]: item["value"] for item in container["environment"]}


@pytest.mark.parametrize(("configured", "node", "production"), [
    ("", 1000, 600), ("2000", 2000, 1000),
])
def test_shared_node_capacity_reaches_both_services(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, configured: str, node: int, production: int,
) -> None:
    # Resolve only the capacity expressions the release workflow uses. A different
    # expression must fail the test instead of silently selecting a fixture.
    workflow = yaml.safe_load((TEMPLATE_DIRECTORY.parents[1] / ".github/workflows/build-images.yml").read_text())
    expression: re.Pattern[str] = re.compile(
        r"\$\{\{ vars\.KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT == '2000' && '(\d+)' \|\| '(\d+)' \}\}"
    )

    def resolve(value: str) -> str:
        expanded: str = expression.sub(lambda match: match[1 if configured == "2000" else 2], value)
        return expanded.replace("${{ secrets.STAGING_OPENSEARCH_INDEX_PREFIX }}", "knowhere-staging-lexical-v1")

    for deployment, job, slots, peer, reserve in (
        ("prod", "production", production, "staging", 100),
        ("staging", "staging", 100, "prod", production),
    ):
        variables: dict[str, str] = {**workflow["env"], **workflow["jobs"][f"deploy-ecs-{job}"]["env"]}
        expected: dict[str, str] = {
            "KNOWHERE_OPENSEARCH_INDEX_PREFIX": f"knowhere-{deployment}-lexical-v1",
            "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT": str(node),
            "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT": str(slots),
            "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK": str(slots * 9 // 10),
            "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK": str(slots * 8 // 10),
            "KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS": json.dumps({f"knowhere-{peer}-lexical-v1": reserve}, separators=(",", ":")),
        }
        inputs: dict[str, str] = {**build_opensearch(deployment), **{name: resolve(variables[name]) for name in expected}}
        containers = render_containers(monkeypatch, tmp_path, deployment, inputs)
        for service in ("api", "worker"):
            environment: dict[str, str] = read_environment(containers[service])
            assert {name: environment[name] for name in expected} == expected


@pytest.mark.parametrize("deployment", ["staging", "prod"])
@pytest.mark.parametrize("backend", ["postgresql", "opensearch"])
def test_every_deployment_attaches_opensearch_under_the_same_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deployment: str, backend: str
) -> None:
    inputs = build_opensearch(deployment)
    containers = render_containers(monkeypatch, tmp_path, deployment, {**inputs, "KNOWHERE_LEXICAL_BACKEND": backend})
    for service, container in containers.items():
        environment = read_environment(container)
        secrets = {item["name"]: item["valueFrom"] for item in container["secrets"]}
        assert environment["KNOWHERE_LEXICAL_BACKEND"] == backend
        assert environment["KNOWHERE_INDEXING_TIMEOUT_SECONDS"] == "60"
        for name in OPENSEARCH_SETTINGS:
            assert environment[name] == inputs[name]
        assert secrets["KNOWHERE_OPENSEARCH_TLS_BUNDLE"] == inputs[f"OPENSEARCH_{service.upper()}_TLS_PARAMETER"]
        assert "KNOWHERE_OPENSEARCH_TLS_BUNDLE" not in environment
        assert container["entryPoint"] == [
            "/app/venv/bin/python", "-m", "shared.services.retrieval.lexical.ecs_entrypoint", service
        ]


@pytest.mark.parametrize("deployment", ["staging", "prod"])
@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("OPENSEARCH_WORKER_TLS_PARAMETER", "", "Missing OpenSearch variables"),
        ("OPENSEARCH_WORKER_TLS_PARAMETER", "api parameter", "Invalid OpenSearch TLS parameter"),
        ("OPENSEARCH_WORKER_TLS_PARAMETER", "other deployment", "Invalid OpenSearch TLS parameter"),
        ("KNOWHERE_OPENSEARCH_URL", "http://opensearch.example.internal:9200", "HTTPS"),
        ("KNOWHERE_LEXICAL_BACKEND", "elastic", "Unsupported lexical backend"),
        ("KNOWHERE_LEXICAL_BACKEND", "", "Missing required renderer variables: KNOWHERE_LEXICAL_BACKEND"),
    ],
)
def test_every_deployment_rejects_unsafe_opensearch_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deployment: str, name: str, value: str, message: str
) -> None:
    inputs = build_opensearch(deployment)
    other: str = "prod" if deployment == "staging" else "staging"
    value = {
        "api parameter": inputs["OPENSEARCH_API_TLS_PARAMETER"],
        "other deployment": build_opensearch(other)["OPENSEARCH_WORKER_TLS_PARAMETER"],
    }.get(value, value)
    with pytest.raises(ValueError, match=message):
        render_containers(monkeypatch, tmp_path, deployment, {**inputs, name: value})


@pytest.mark.parametrize("deployment", ["staging", "prod"])
def test_opensearch_backend_requires_its_tls_attachment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deployment: str
) -> None:
    containers = render_containers(
        monkeypatch, tmp_path, deployment, {"KNOWHERE_LEXICAL_BACKEND": "postgresql"}, has_opensearch=False
    )
    assert all(read_environment(item)["KNOWHERE_LEXICAL_BACKEND"] == "postgresql" for item in containers.values())
    with pytest.raises(ValueError, match="requires --opensearch"):
        render_containers(
            monkeypatch, tmp_path, deployment, {"KNOWHERE_LEXICAL_BACKEND": "opensearch"}, has_opensearch=False
        )


@pytest.mark.parametrize("deployment", ["staging", "prod"])
def test_optional_settings_reach_only_the_services_that_read_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deployment: str
) -> None:
    values: dict[str, str] = {name: f"value-{index}" for index, name in enumerate(OPTIONAL_SETTINGS)}
    backend: dict[str, str] = {"KNOWHERE_LEXICAL_BACKEND": "postgresql"}
    configured = render_containers(monkeypatch, tmp_path, deployment, {**values, **backend}, has_opensearch=False)
    for service, container in configured.items():
        environment = read_environment(container)
        for name, services in OPTIONAL_SETTINGS.items():
            assert environment.get(name) == (values[name] if service in services else None)
    unset: dict[str, str] = {**dict.fromkeys(values, ""), **backend}
    empty = render_containers(monkeypatch, tmp_path, deployment, unset, has_opensearch=False)
    assert all(OPTIONAL_SETTINGS.keys().isdisjoint(read_environment(item)) for item in empty.values())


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
    for container in read_containers(output_path):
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
    container: _Container = next(item for item in read_containers(output_path) if item["name"] == container_name)
    environment_values: dict[str, str] = read_environment(container)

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
