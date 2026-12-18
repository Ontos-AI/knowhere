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
)
FORBIDDEN_ENVIRONMENT_NAMES: Final[frozenset[str]] = frozenset(
    {"S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"}
)
STAGING_OPENSEARCH_VARIABLES: Final[tuple[str, ...]] = (
    "STAGING_OPENSEARCH_URL",
    "STAGING_OPENSEARCH_INDEX_PREFIX",
    "STAGING_OPENSEARCH_API_TLS_PARAMETER",
    "STAGING_OPENSEARCH_WORKER_TLS_PARAMETER",
)
PROD_OPENSEARCH_VARIABLES: Final[tuple[str, ...]] = (
    "PROD_OPENSEARCH_URL",
    "PROD_OPENSEARCH_API_TLS_PARAMETER",
    "PROD_OPENSEARCH_WORKER_TLS_PARAMETER",
)
PROD_OPENSEARCH_INDEX_PREFIX: Final[str] = "knowhere-prod-lexical-v1"
# Staging shares the production OpenSearch node, so it keeps a smaller open-index
# budget. Both limits plus system indexes stay below the 786 open shards the node
# was measured at (see deploy/opensearch/README.md); more open indexes mean fewer
# cold opens, which queue one at a time on the node.
STAGING_OPENSEARCH_CAPACITY: Final[tuple[tuple[str, str], ...]] = (
    ("KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", "100"),
    ("KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", "90"),
    ("KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", "80"),
)
PROD_OPENSEARCH_CAPACITY: Final[tuple[tuple[str, str], ...]] = (
    ("KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", "600"),
    ("KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", "540"),
    ("KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", "480"),
)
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


def configure_staging_opensearch(definition: object, variables: dict[str, str]) -> None:
    """Attach TLS only to staging containers with a complete set of inputs."""
    if variables.get("DEPLOYMENT_ENVIRONMENT") != "staging" or not any(
        name in variables for name in STAGING_OPENSEARCH_VARIABLES
    ):
        return
    missing = [name for name in STAGING_OPENSEARCH_VARIABLES if not variables.get(name)]
    if missing:
        raise ValueError(f"Missing staging OpenSearch variables: {', '.join(missing)}")
    api_parameter = variables["STAGING_OPENSEARCH_API_TLS_PARAMETER"]
    worker_parameter = variables["STAGING_OPENSEARCH_WORKER_TLS_PARAMETER"]
    if api_parameter == worker_parameter or not all(
        re.fullmatch(r"arn:aws:ssm:[a-z0-9-]+:[0-9]{12}:parameter/knowhere/staging/opensearch/[^/]+", parameter)
        for parameter in (api_parameter, worker_parameter)
    ):
        raise ValueError("API and worker require distinct staging TLS parameters")
    if variables["RUNTIME_ENVIRONMENT"] != "staging" or not isinstance(definition, dict):
        raise ValueError("OpenSearch TLS bootstrap requires a staging task definition")
    backend: str = variables.get("STAGING_LEXICAL_BACKEND") or "postgresql"
    if backend not in LEXICAL_BACKENDS:
        raise ValueError("Unsupported staging lexical backend")
    attach_opensearch(
        definition,
        backend=backend,
        url=variables["STAGING_OPENSEARCH_URL"],
        prefix=variables["STAGING_OPENSEARCH_INDEX_PREFIX"],
        capacity=STAGING_OPENSEARCH_CAPACITY,
        parameters={"api": api_parameter, "worker": worker_parameter},
        secret_name="KNOWHERE_STAGING_NATIVE_TLS",
        module="staging_entrypoint",
    )


def configure_production_opensearch(definition: object, variables: dict[str, str]) -> None:
    """Attach production credentials and the backend the release read from the control row."""
    if variables.get("DEPLOYMENT_ENVIRONMENT") != "prod" or not any(
        name in variables for name in PROD_OPENSEARCH_VARIABLES
    ):
        return
    missing = [name for name in PROD_OPENSEARCH_VARIABLES if not variables.get(name)]
    if missing:
        raise ValueError(f"Missing production OpenSearch variables: {', '.join(missing)}")
    if variables.get("RUNTIME_ENVIRONMENT") != "production" or not isinstance(definition, dict):
        raise ValueError("OpenSearch TLS bootstrap requires a production task definition")
    url: str = variables["PROD_OPENSEARCH_URL"]
    if not url.startswith("https://"):
        raise ValueError("Production OpenSearch requires an HTTPS endpoint")
    parameters: dict[str, str] = {}
    for service in ("api", "worker"):
        parameter: str = variables[f"PROD_OPENSEARCH_{service.upper()}_TLS_PARAMETER"]
        if not re.fullmatch(
            rf"arn:aws:ssm:[a-z0-9-]+:[0-9]{{12}}:parameter/knowhere/prod/opensearch/runtime-{service}(?:-[\w.-]+)?",
            parameter,
            flags=re.ASCII,
        ):
            raise ValueError(f"Invalid production TLS parameter for {service}")
        parameters[service] = parameter
    backend: str = variables.get("PROD_LEXICAL_BACKEND") or "postgresql"
    if backend not in LEXICAL_BACKENDS:
        raise ValueError("Unsupported production lexical backend")
    attach_opensearch(
        definition,
        backend=backend,
        url=url,
        prefix=PROD_OPENSEARCH_INDEX_PREFIX,
        capacity=PROD_OPENSEARCH_CAPACITY,
        parameters=parameters,
        secret_name="KNOWHERE_PROD_NATIVE_TLS",
        module="ecs_entrypoint",
    )


def attach_opensearch(
    definition: dict[str, object],
    *,
    backend: str,
    url: str,
    prefix: str,
    capacity: tuple[tuple[str, str], ...],
    parameters: dict[str, str],
    secret_name: str,
    module: str,
) -> None:
    """Add native endpoint settings and an ECS-injected TLS bundle."""
    containers = definition["containerDefinitions"]
    if not isinstance(containers, list):
        raise ValueError("Task definition must contain containerDefinitions")
    for container in containers:
        service = container["name"]
        if service not in parameters:
            continue
        container["environment"].extend(
            {"name": name, "value": value}
            for name, value in (
                ("KNOWHERE_LEXICAL_BACKEND", backend),
                ("KNOWHERE_OPENSEARCH_URL", url),
                ("KNOWHERE_OPENSEARCH_INDEX_PREFIX", prefix),
                *capacity,
            )
        )
        container["secrets"].append({"name": secret_name, "valueFrom": parameters[service]})
        container["entryPoint"] = [
            "/app/venv/bin/python", "-m",
            f"shared.services.retrieval.lexical.{module}", service,
        ]

def render_template(template_path: Path, output_path: Path, variables: dict[str, str]) -> None:
    """Render one JSON template to a deployment-only output path."""
    definition = json.loads(template_path.read_text(encoding="utf-8"))
    rendered = replace_placeholders(definition, {"S3_REGION": "us-east-1", **variables})
    configure_staging_opensearch(rendered, variables)
    configure_production_opensearch(rendered, variables)
    qstash_base_url: str = variables.get("QSTASH_BASE_URL", "")
    deployment_environment: str = variables.get("DEPLOYMENT_ENVIRONMENT", "")
    if qstash_base_url or deployment_environment in ("staging", "prod"):
        if not isinstance(rendered, dict):
            raise ValueError("Task definition must be an object")
        containers: object = rendered.get("containerDefinitions")
        if not isinstance(containers, list):
            raise ValueError("Task definition must contain containerDefinitions")
        for container in containers:
            if not isinstance(container, dict):
                raise ValueError("Task container must be an object")
            environment: object = container.get("environment")
            if not isinstance(environment, list):
                raise ValueError("Task container must contain environment entries")
            if qstash_base_url:
                environment.append({"name": "QSTASH_BASE_URL", "value": qstash_base_url})
            if container.get("name") == "worker" and variables.get("WORKER_CPU"):
                environment.append({"name": "WORKER_TASK_CPU_UNITS", "value": variables["WORKER_CPU"]})
            if deployment_environment == "staging" and container.get("name") == "api":
                environment.append({"name": "DB_POOL_RECYCLE", "value": "-1"})
            if deployment_environment == "prod":
                environment.append({"name": "KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS", "value": "2097152"})
                if container.get("name") == "worker":
                    environment.append({"name": "RESULT_UPLOAD_CONCURRENCY", "value": "4"})
                    if variables.get("PROD_OPENSEARCH_BACKUP_REPOSITORY"):
                        environment.append({"name": "KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY",
                            "value": variables["PROD_OPENSEARCH_BACKUP_REPOSITORY"]})
    validate_rendered_definition(rendered)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(rendered, indent=2) + "\n", encoding="utf-8")


def parse_arguments() -> argparse.Namespace:
    """Parse renderer CLI arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    opensearch = parser.add_mutually_exclusive_group()
    opensearch.add_argument("--staging-opensearch", action="store_true")
    opensearch.add_argument("--production-opensearch", action="store_true")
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
    # Preserve the SDK default when no override is supplied, while production
    # explicitly selects the region that owns its existing QStash token.
    variables["QSTASH_BASE_URL"] = os.environ.get("QSTASH_BASE_URL", "")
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
    if arguments.staging_opensearch:
        if arguments.environment != "staging":
            raise ValueError("--staging-opensearch requires --environment staging")
        variables.update({name: os.environ.get(name, "") for name in STAGING_OPENSEARCH_VARIABLES})
        variables["STAGING_LEXICAL_BACKEND"] = os.environ.get("STAGING_LEXICAL_BACKEND", "")
    if arguments.production_opensearch:
        if arguments.environment != "production":
            raise ValueError("--production-opensearch requires --environment production")
        variables.update({name: os.environ.get(name, "") for name in PROD_OPENSEARCH_VARIABLES})
        variables["PROD_LEXICAL_BACKEND"] = os.environ.get("PROD_LEXICAL_BACKEND", "")
        variables["PROD_OPENSEARCH_BACKUP_REPOSITORY"] = os.environ.get("PROD_OPENSEARCH_BACKUP_REPOSITORY", "")
    elif arguments.environment == "production" and os.environ.get("PROD_LEXICAL_BACKEND") == "opensearch":
        # Without the TLS attachment the containers would silently default to PostgreSQL.
        raise ValueError("A production OpenSearch backend requires --production-opensearch")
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
