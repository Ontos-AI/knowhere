"""Render ECS task-definition templates without storing secrets."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Final


PLACEHOLDER_PATTERN: Final[re.Pattern[str]] = re.compile(r"\$\{([A-Z0-9_]+)\}")
REQUIRED_VARIABLES: Final[tuple[str, ...]] = (
    "API_IMAGE",
    "WORKER_IMAGE",
    "EXECUTION_ROLE_ARN",
    "API_TASK_ROLE_ARN",
    "WORKER_TASK_ROLE_ARN",
    "SECRETS_ARN",
    "DEPLOYMENT_ENVIRONMENT",
    "RUNTIME_ENVIRONMENT",
    "APP_ENV",
    "DB_SSL_MODE",
    "API_DB_POOL_SIZE",
    "API_DB_MAX_OVERFLOW",
    "WORKER_DB_SYNC_POOL_SIZE",
    "WORKER_DB_SYNC_MAX_OVERFLOW",
    "S3_BUCKET_NAME",
    "INTERNAL_DASHBOARD_ENDPOINT",
    "FRONTEND_URL",
    "API_WEBHOOK_ENDPOINT",
    "SNS_TOPIC_ARN",
    "QSTASH_CALLBACK_BASE_URL",
    "API_CPU",
    "API_MEMORY",
    "WORKER_CPU",
    "WORKER_MEMORY",
    "KNOWHERE_LEXICAL_BACKEND",
)
FORBIDDEN_ENVIRONMENT_NAMES: Final[frozenset[str]] = frozenset(
    {"S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"}
)
# Every deployment passes the same names; only the values differ.
OPENSEARCH_SETTINGS: Final[tuple[str, ...]] = (
    "KNOWHERE_OPENSEARCH_URL",
    "KNOWHERE_OPENSEARCH_INDEX_PREFIX",
    "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT",
    "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK",
    "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK",
)
OPENSEARCH_VARIABLES: Final[tuple[str, ...]] = (
    *OPENSEARCH_SETTINGS,
    "OPENSEARCH_API_TLS_PARAMETER",
    "OPENSEARCH_WORKER_TLS_PARAMETER",
)
# Settings a container receives only when the deployment gives them a value.
OPTIONAL_SETTINGS: Final[dict[str, tuple[str, ...]]] = {
    "QSTASH_BASE_URL": ("api", "worker"),
    "KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS": ("api", "worker"),
    "DB_POOL_RECYCLE": ("api",),
    "RESULT_UPLOAD_CONCURRENCY": ("worker",),
    "KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY": ("worker",),
    "KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT": ("api", "worker"),
    "KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE": ("api", "worker"),
    "KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS": ("api", "worker"),
}
LEXICAL_BACKENDS: Final[frozenset[str]] = frozenset({"postgresql", "opensearch"})


def replace_placeholders(value: object, variables: dict[str, str]) -> object:
    """Recursively replace required placeholders in a JSON-compatible value."""
    if isinstance(value, str):
        return PLACEHOLDER_PATTERN.sub(
            lambda match: variables.get(match.group(1), match.group(0)), value
        )
    if isinstance(value, list):
        return [replace_placeholders(item, variables) for item in value]
    if isinstance(value, dict):
        return {
            str(key): replace_placeholders(item, variables)
            for key, item in value.items()
        }
    return value


def collect_strings(value: object) -> list[str]:
    """Collect all string values for unresolved-placeholder validation."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for child in value for item in collect_strings(child)]
    if isinstance(value, dict):
        return [item for child in value.values() for item in collect_strings(child)]
    return []


def validate_rendered_definition(definition: object) -> None:
    """Reject unresolved placeholders and long-lived S3 credential variables."""
    strings = collect_strings(definition)
    unresolved = [value for value in strings if PLACEHOLDER_PATTERN.search(value)]
    if unresolved:
        raise ValueError(f"Unresolved task-definition placeholders: {unresolved}")

    containers = definition.get("containerDefinitions") if isinstance(definition, dict) else None
    if not isinstance(containers, list):
        raise ValueError("Task definition must contain containerDefinitions")
    environment_names = {
        str(item.get("name"))
        for container in containers
        if isinstance(container, dict)
        for item in [*(container.get("environment") or []), *(container.get("secrets") or [])]
        if isinstance(item, dict)
    }
    forbidden = environment_names & FORBIDDEN_ENVIRONMENT_NAMES
    if forbidden:
        raise ValueError(f"Task definition contains forbidden S3 credentials: {sorted(forbidden)}")


def read_containers(definition: object) -> list[dict[str, object]]:
    """Return the task definition's containers."""
    containers: object = definition.get("containerDefinitions") if isinstance(definition, dict) else None
    if not isinstance(containers, list) or not all(isinstance(item, dict) for item in containers):
        raise ValueError("Task definition must contain containerDefinitions")
    return containers


def attach_opensearch(definition: object, variables: dict[str, str]) -> None:
    """Add the native endpoint and its TLS bundle."""
    if not any(name in variables for name in OPENSEARCH_VARIABLES):
        return
    missing: list[str] = [name for name in OPENSEARCH_VARIABLES if not variables.get(name)]
    if missing:
        raise ValueError(f"Missing OpenSearch variables: {', '.join(missing)}")
    if not variables["KNOWHERE_OPENSEARCH_URL"].startswith("https://"):
        raise ValueError("OpenSearch requires an HTTPS endpoint")
    scope: str = re.escape(variables["DEPLOYMENT_ENVIRONMENT"])
    for container in read_containers(definition):
        service: str = str(container["name"])
        parameter: str = variables[f"OPENSEARCH_{service.upper()}_TLS_PARAMETER"]
        # Deployments share one node, so a certificate belongs to one of them and one role.
        if not re.fullmatch(
            rf"arn:aws:ssm:[a-z0-9-]+:[0-9]{{12}}:parameter/knowhere/{scope}/opensearch/runtime-{service}(?:-[\w.-]+)?",
            parameter,
            flags=re.ASCII,
        ):
            raise ValueError(f"Invalid OpenSearch TLS parameter for {service}")
        container["environment"].extend(
            {"name": name, "value": variables[name]} for name in OPENSEARCH_SETTINGS
        )
        container["secrets"].append({"name": "KNOWHERE_OPENSEARCH_TLS_BUNDLE", "valueFrom": parameter})
        container["entryPoint"] = [
            "/app/venv/bin/python", "-m",
            "shared.services.retrieval.lexical.ecs_entrypoint", service,
        ]


def add_lexical_backend(definition: object, variables: dict[str, str]) -> None:
    """Name the backend the release read, so no container relies on the code default."""
    backend: str = variables["KNOWHERE_LEXICAL_BACKEND"]
    if backend not in LEXICAL_BACKENDS:
        raise ValueError("Unsupported lexical backend")
    for container in read_containers(definition):
        container["environment"].append({"name": "KNOWHERE_LEXICAL_BACKEND", "value": backend})


def add_optional_settings(definition: object, variables: dict[str, str]) -> None:
    """Add each optional setting that has a value to the containers that read it."""
    for container in read_containers(definition):
        container["environment"].extend(
            {"name": name, "value": variables[name]}
            for name, services in OPTIONAL_SETTINGS.items()
            if container["name"] in services and variables.get(name)
        )


def render_template(template_path: Path, output_path: Path, variables: dict[str, str]) -> None:
    """Render one JSON template to a deployment-only output path."""
    definition = json.loads(template_path.read_text(encoding="utf-8"))
    rendered = replace_placeholders(definition, {"S3_REGION": "us-east-1", **variables})
    add_lexical_backend(rendered, variables)
    attach_opensearch(rendered, variables)
    add_optional_settings(rendered, variables)
    validate_rendered_definition(rendered)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(rendered, indent=2) + "\n", encoding="utf-8")


def parse_arguments() -> argparse.Namespace:
    """Parse renderer CLI arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--opensearch", action="store_true", help="Attach the OpenSearch endpoint and TLS bundle.")
    parser.add_argument(
        "--environment",
        choices=("staging", "production"),
        required=True,
        help="Deployment environment represented by the rendered definitions.",
    )
    return parser.parse_args()


def load_variables() -> dict[str, str]:
    """Load and validate deployment inputs from the environment."""
    variables = {name: os.environ.get(name, "") for name in REQUIRED_VARIABLES}
    missing = [name for name, value in variables.items() if not value]
    if missing:
        raise ValueError(f"Missing required renderer variables: {', '.join(missing)}")
    variables.update({name: os.environ.get(name, "") for name in OPTIONAL_SETTINGS})
    variables["S3_REGION"] = os.environ.get("S3_REGION", "us-east-1")
    return variables


def main() -> None:
    """Render both API and worker task definitions."""
    arguments = parse_arguments()
    variables = load_variables()
    expected_environment = "staging" if arguments.environment == "staging" else "prod"
    if variables["DEPLOYMENT_ENVIRONMENT"] != expected_environment:
        raise ValueError(
            "DEPLOYMENT_ENVIRONMENT must match the selected environment: "
            f"expected {expected_environment}, got {variables['DEPLOYMENT_ENVIRONMENT']}"
        )
    if variables["RUNTIME_ENVIRONMENT"] != arguments.environment:
        raise ValueError("RUNTIME_ENVIRONMENT must match the selected environment")
    if arguments.opensearch:
        variables.update({name: os.environ.get(name, "") for name in OPENSEARCH_VARIABLES})
    elif variables["KNOWHERE_LEXICAL_BACKEND"] == "opensearch":
        # Without the TLS attachment the containers could not reach the node.
        raise ValueError("An OpenSearch backend requires --opensearch")
    template_directory = Path(__file__).parent
    output_suffix = variables["DEPLOYMENT_ENVIRONMENT"]
    render_template(
        template_directory / "task-definition-api.staging.json",
        arguments.output_dir / f"knowhere-api-{output_suffix}.json",
        variables,
    )
    render_template(
        template_directory / "task-definition-worker.staging.json",
        arguments.output_dir / f"knowhere-worker-{output_suffix}.json",
        variables,
    )


if __name__ == "__main__":
    main()
