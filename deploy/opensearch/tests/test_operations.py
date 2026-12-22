"""Reviewable deployment/recovery decisions without any cloud or native calls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
import importlib.util
from pathlib import Path
import re
import sys
from types import ModuleType
from typing import TypedDict, cast

import pytest


class _IndexPermission(TypedDict):
    index_patterns: list[str]
    allowed_actions: list[str]


class _Role(TypedDict):
    cluster_permissions: list[str]
    index_permissions: list[_IndexPermission]


def loadOperations() -> type:
    path: Path = Path(__file__).parents[1] / "operations.py"
    assert path.is_file(), "OpenSearch operational tooling is not implemented"
    specification = importlib.util.spec_from_file_location("native_operations", path)
    assert specification is not None and specification.loader is not None
    module: ModuleType = importlib.util.module_from_spec(specification)
    sys.modules[specification.name] = module
    specification.loader.exec_module(module)
    return cast(type, module.OpenSearchOperations)


def createManifest() -> dict[str, object]:
    return {
        "schema_version": "opensearch-installation-v1", "environment": "staging", "region": "us-east-1",
        "vpc_id": "vpc-0123456789abcdef0", "subnet_id": "subnet-0123456789abcdef0",
        "availability_zone": "us-east-1a", "ami_id": "ami-0123456789abcdef0",
        "api_security_group": "sg-00000000000000001",
        "worker_security_group": "sg-00000000000000002",
        "management_security_group": "sg-00000000000000003",
        "s3_prefix_list": "pl-0123456789abcdef0",
        "cluster_name": "knowhere-staging", "endpoint_host": "native.staging.internal",
        "index_prefix": "knowhere-lexical-v1", "node_dn": "CN=native.staging.internal",
        "admin_dn": "CN=knowhere-recovery-admin", "api_dn": "CN=knowhere-api", "worker_dn": "CN=knowhere-worker",
        "backup_dn": "CN=knowhere-backup", "monitor_dn": "CN=knowhere-monitor",
        "live_bucket": "approved-live-bucket", "backup_bucket": "approved-backup-bucket",
        "segment_prefix": "knowhere/live/segments", "translog_prefix": "knowhere/live/translogs",
        "state_prefix": "knowhere/live/state", "snapshot_prefix": "knowhere/full-snapshots",
        "archive_path": "/approved-cache/opensearch-3.9.0-linux-arm64.tar.gz", "archive_sha512": "a" * 128,
        "plugin_path": "/approved-cache/repository-s3-3.9.0.zip", "plugin_sha512": "b" * 128,
        "source_revision": "c" * 40,
    }


def test_renders_selected_private_single_node_and_retained_encrypted_data_volume() -> None:
    operations: type = loadOperations()
    bundle: dict[str, object] = operations.renderBundle(createManifest())
    template: dict[str, object] = cast(dict[str, object], bundle["cloudformation.json"])
    resources = template["Resources"]
    node = resources["NativeNode"]["Properties"]
    assert node["InstanceType"] == "r7g.xlarge"
    assert node["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is False
    assert node["BlockDeviceMappings"][0]["Ebs"]["VolumeSize"] == 20
    volume = resources["NativeDataVolume"]
    assert volume["DeletionPolicy"] == volume["UpdateReplacePolicy"] == "Retain"
    assert volume["Properties"]["Size"] == 100
    assert volume["Properties"]["Encrypted"] is True
    assert volume["Properties"]["Iops"] == 3000
    assert volume["Properties"]["Throughput"] == 125
    assert not any(resource["Type"] in ("AWS::EC2::NatGateway", "AWS::S3::Bucket", "AWS::KMS::Key") for resource in resources.values())


def test_renders_request_durability_remote_state_security_and_independent_full_backup() -> None:
    operations: type = loadOperations()
    bundle = operations.renderBundle(createManifest())
    configuration = bundle["opensearch.yml"]
    assert configuration["cluster.remote_store.state.enabled"] is True
    assert configuration["node.attr.remote_store.segment.repository"] == "knowhere-segments"
    assert configuration["node.attr.remote_store.translog.repository"] == "knowhere-translogs"
    assert configuration["plugins.security.ssl.http.enabled"] is True
    assert configuration["plugins.security.ssl.http.clientauth_mode"] == "REQUIRE"
    assert bundle["index-template.json"]["template"]["settings"]["index.translog.durability"] == "request"
    assert "-Xms16g -Xmx16g" in bundle["knowhere-opensearch.service"]
    repository = bundle["snapshot-repository.json"]["settings"]
    assert repository["remote_store_index_shallow_copy"] is False
    assert repository["shallow_snapshot_v2"] is False
    assert "cluster:admin/snapshot/restore" not in str(bundle["roles.yml"]["knowhere_api"])


@pytest.mark.parametrize(("instanceType", "heapGib"), [("r7g.large", 8), ("r7g.xlarge", 16)])
def test_sizes_node_and_heap_from_manifest_instance_type(instanceType: str, heapGib: int) -> None:
    operations: type = loadOperations()
    bundle: dict[str, object] = operations.renderBundle({**createManifest(), "instance_type": instanceType})
    for templateName in ("cloudformation.json", "full-restore-cloudformation.json"):
        template = cast(dict[str, object], bundle[templateName])
        assert template["Resources"]["NativeNode"]["Properties"]["InstanceType"] == instanceType
    assert f'"OPENSEARCH_JAVA_OPTS=-Xms{heapGib}g -Xmx{heapGib}g"' in bundle["knowhere-opensearch.service"]
    receipt = bundle["installation-receipt.json"]
    assert (receipt["instance_type"], receipt["heap_gib"]) == (instanceType, heapGib)


def test_rejects_node_size_without_a_reviewed_heap() -> None:
    operations: type = loadOperations()
    with pytest.raises(ValueError, match="instance_type"):
        operations.renderBundle({**createManifest(), "instance_type": "t4g.large"})


@pytest.mark.parametrize(
    ("environment", "prefix", "otherPrefix"),
    [
        ("staging", "knowhere-staging-lexical-v1", "knowhere-prod-lexical-v1"),
        ("production", "knowhere-prod-lexical-v1", "knowhere-staging-lexical-v1"),
    ],
)
@pytest.mark.parametrize("roleName", ["knowhere_api", "knowhere_worker"])
def test_scopes_manifest_document_permissions_to_the_environment_index(
    environment: str, prefix: str, otherPrefix: str, roleName: str
) -> None:
    operations: type = loadOperations()
    bundle: dict[str, object] = operations.renderBundle({
        **createManifest(), "environment": environment, "index_prefix": prefix,
    })
    role: _Role = cast(dict[str, _Role], bundle["roles.yml"])[roleName]
    manifestIndex: str = f"{prefix}-published-manifests"
    expectedManifestActions: set[str] = {
        "indices:admin/create", "indices:data/read/get", "indices:data/write/index",
    }
    if roleName == "knowhere_worker":
        expectedManifestActions.add("indices:data/write/delete")

    exactActions: list[set[str]] = [
        set(permission["allowed_actions"])
        for permission in role["index_permissions"]
        if permission["index_patterns"] == [manifestIndex]
    ]
    assert exactActions == [expectedManifestActions]
    assert getIndexActions(role, manifestIndex) == expectedManifestActions
    assert getIndexActions(role, f"{otherPrefix}-published-manifests") == set()
    assert getIndexActions(role, f"{manifestIndex}-other") == set()


@pytest.mark.parametrize("roleName", ["knowhere_api", "knowhere_worker"])
def test_preserves_namespace_publication_and_deployment_probe_search(roleName: str) -> None:
    operations: type = loadOperations()
    prefix: str = "knowhere-staging-lexical-v1"
    bundle: dict[str, object] = operations.renderBundle({**createManifest(), "index_prefix": prefix})
    role: _Role = cast(dict[str, _Role], bundle["roles.yml"])[roleName]
    namespaceSuffix: str = "0123456789abcdef" * 3
    expectedNamespaceActions: set[str] = {
        "indices:data/read/search*", "indices:admin/get", "indices:monitor/settings/get",
        "indices:monitor/stats", "indices:admin/create", "indices:admin/open", "indices:admin/close*",
        "indices:data/write/bulk*", "indices:data/write/index", "indices:data/read/count",
    }
    expectedClusterActions: set[str] = {
        "cluster:monitor/main", "cluster:monitor/state", "cluster:monitor/health", "indices:data/write/bulk",
    }
    if roleName == "knowhere_worker":
        # Build cleanup is _delete_by_query?refresh=true: scroll, bulk delete, refresh, then clear the scroll.
        expectedNamespaceActions |= {
            "indices:data/write/delete/byquery", "indices:data/write/delete", "indices:admin/refresh*",
            "indices:data/read/scroll", "indices:data/read/scroll/clear",
        }
        expectedClusterActions |= {
            "indices:data/read/scroll", "indices:data/read/scroll/clear", "cluster:admin/snapshot/get"}

    assert getIndexActions(role, f"{prefix}-{namespaceSuffix}") == expectedNamespaceActions
    assert getIndexActions(role, f"{prefix}_grep-{namespaceSuffix}") == expectedNamespaceActions | {
        "indices:data/read/point_in_time/create", "indices:data/read/point_in_time/delete", "indices:admin/refresh*",
    }
    assert getIndexActions(role, f"knowhere-prod-lexical-v1_grep-{namespaceSuffix}") == set()
    assert getIndexActions(role, f"{prefix}-deployment-probe") == {"indices:data/read/search*"}
    assert getIndexActions(role, f"knowhere-prod-lexical-v1-{namespaceSuffix}") == set()
    assert set(role["cluster_permissions"]) == expectedClusterActions


def createSharedNodeRole(prefix: str, cluster: list[str], actions: list[str]) -> dict[str, object]:
    """A hand-maintained role on the shared node: one wildcard over the environment prefix."""
    return {"reserved": False, "cluster_permissions": cluster, "tenant_permissions": [], "index_permissions": [
        {"index_patterns": [f"{prefix}-*"], "allowed_actions": actions, "dls": "", "fls": [], "masked_fields": []},
    ]}


def test_application_role_check_passes_the_rendered_roles() -> None:
    operations: type = loadOperations()
    prefix: str = "knowhere-staging-lexical-v1"
    roles: dict[str, object] = cast(dict[str, object], operations.renderBundle({**createManifest(), "index_prefix": prefix})["roles.yml"])

    result: dict[str, object] = operations.checkApplicationRoles(roles, indexPrefix=prefix, rolePrefix="knowhere_")

    assert result["passed"] is True
    assert result["missing"] == {"knowhere_api": [], "knowhere_worker": []}


@pytest.mark.parametrize("roleName", ["knowhere_api", "knowhere_worker"])
def test_application_role_check_detects_missing_close_shard_action(roleName: str) -> None:
    operations: type = loadOperations()
    prefix: str = "knowhere-staging-lexical-v1"
    bundle: dict[str, object] = operations.renderBundle({**createManifest(), "index_prefix": prefix})
    roles: dict[str, _Role] = cast(dict[str, _Role], bundle["roles.yml"])
    namespaceActions: list[str] = roles[roleName]["index_permissions"][0]["allowed_actions"]
    roles[roleName]["index_permissions"][0]["allowed_actions"] = [
        "indices:admin/close" if action == "indices:admin/close*" else action
        for action in namespaceActions
    ]

    result: dict[str, object] = operations.checkApplicationRoles(roles, indexPrefix=prefix, rolePrefix="knowhere_")

    assert result["passed"] is False
    assert cast(dict[str, list[str]], result["missing"])[roleName] == [
        f"{prefix}-{'0' * 48} indices:admin/close*",
    ]


def test_application_role_check_detects_missing_refresh_shard_action() -> None:
    # Without the shard action a cleanup's deletes stay invisible to the count that confirms them.
    operations: type = loadOperations()
    prefix: str = "knowhere-staging-lexical-v1"
    bundle: dict[str, object] = operations.renderBundle({**createManifest(), "index_prefix": prefix})
    roles: dict[str, _Role] = cast(dict[str, _Role], bundle["roles.yml"])
    permission = roles["knowhere_worker"]["index_permissions"][0]
    permission["allowed_actions"] = [
        "indices:admin/refresh" if action == "indices:admin/refresh*" else action
        for action in permission["allowed_actions"]
    ]

    result: dict[str, object] = operations.checkApplicationRoles(roles, indexPrefix=prefix, rolePrefix="knowhere_")

    assert result["passed"] is False
    assert cast(dict[str, list[str]], result["missing"])["knowhere_worker"] == [
        f"{prefix}-{'0' * 48} indices:admin/refresh*",
    ]


def test_application_role_check_detects_worker_unable_to_clear_scrolls() -> None:
    # Without this action every build cleanup leaks its scroll until the node's open scroll limit rejects deletes.
    operations: type = loadOperations()
    prefix: str = "knowhere-staging-lexical-v1"
    bundle: dict[str, object] = operations.renderBundle({**createManifest(), "index_prefix": prefix})
    roles: dict[str, _Role] = cast(dict[str, _Role], bundle["roles.yml"])
    worker: _Role = roles["knowhere_worker"]
    worker["cluster_permissions"] = [
        action for action in worker["cluster_permissions"] if action != "indices:data/read/scroll/clear"
    ]

    result: dict[str, object] = operations.checkApplicationRoles(roles, indexPrefix=prefix, rolePrefix="knowhere_")

    assert result["passed"] is False
    assert cast(dict[str, list[str]], result["missing"])["knowhere_worker"] == [
        "cluster indices:data/read/scroll/clear",
    ]


def test_application_role_check_reports_the_read_only_production_api_role() -> None:
    operations: type = loadOperations()
    prefix: str = "knowhere-prod-lexical-v1"
    namespace: str = f"{prefix}-{'0' * 48}"
    manifest: str = f"{prefix}-published-manifests"
    roles: dict[str, object] = {
        "knowhere_prod_api": createSharedNodeRole(prefix,
            ["cluster:monitor/main", "cluster:monitor/state", "cluster:monitor/health"],
            ["indices:data/read/search*", "indices:admin/get", "indices:monitor/settings/get",
                "indices:monitor/stats", "indices:data/read/count"]),
        "knowhere_prod_worker": createSharedNodeRole(prefix,
            ["cluster:monitor/main", "cluster:monitor/state", "cluster:monitor/health",
                "indices:data/write/bulk", "indices:data/read/scroll"],
            ["indices:data/read/search*", "indices:admin/get", "indices:monitor/settings/get",
                "indices:monitor/stats", "indices:admin/create", "indices:admin/open", "indices:admin/close",
                "indices:data/write/bulk*", "indices:data/write/index", "indices:data/read/count",
                "indices:data/write/delete/byquery", "indices:data/write/delete", "indices:admin/refresh"]),
    }

    result: dict[str, object] = operations.checkApplicationRoles(roles, indexPrefix=prefix, rolePrefix="knowhere_prod_")

    assert result["passed"] is False
    missing: dict[str, list[str]] = cast(dict[str, list[str]], result["missing"])
    for actions in missing.values():
        assert f"{prefix}_grep-{'0' * 48} indices:data/read/point_in_time/create" in actions
    assert {name: [action for action in actions if "_grep-" not in action] for name, actions in missing.items()} == {
        "knowhere_prod_api": [
            "cluster indices:data/write/bulk",
            f"{namespace} indices:admin/create", f"{namespace} indices:admin/open",
            f"{namespace} indices:admin/close*", f"{namespace} indices:data/write/bulk*",
            f"{namespace} indices:data/write/index",
            f"{manifest} indices:admin/create", f"{manifest} indices:data/read/get",
            f"{manifest} indices:data/write/index",
        ],
        "knowhere_prod_worker": [
            "cluster indices:data/read/scroll/clear", "cluster cluster:admin/snapshot/get",
            f"{namespace} indices:admin/close*", f"{namespace} indices:admin/refresh*",
            f"{namespace} indices:data/read/scroll",
            f"{namespace} indices:data/read/scroll/clear", f"{manifest} indices:data/read/get",
        ],
    }


def test_application_role_check_reports_a_missing_role_and_a_non_matching_regex() -> None:
    operations: type = loadOperations()
    prefix: str = "knowhere-staging-lexical-v1"
    roles: dict[str, object] = cast(dict[str, object], operations.renderBundle({**createManifest(), "index_prefix": prefix})["roles.yml"])
    worker: dict[str, object] = cast(dict[str, object], roles["knowhere_worker"])
    # A pattern for 47-character fingerprints never matches a namespace index.
    narrowed: list[dict[str, object]] = [
        {**permission, "index_patterns": [f"/{prefix}-[a-f0-9]{{47}}/"]}
        if str(permission["index_patterns"][0]).startswith("/") else permission
        for permission in cast(list[dict[str, list[str]]], worker["index_permissions"])
    ]

    result: dict[str, object] = operations.checkApplicationRoles(
        {"knowhere_worker": {**worker, "index_permissions": narrowed}}, indexPrefix=prefix, rolePrefix="knowhere_")

    missing: dict[str, list[str]] = cast(dict[str, list[str]], result["missing"])
    assert result["passed"] is False
    assert "cluster cluster:monitor/main" in missing["knowhere_api"]
    assert f"{prefix}-{'0' * 48} indices:admin/refresh*" in missing["knowhere_worker"]
    assert not any("published-manifests" in gap for gap in missing["knowhere_worker"])


def getIndexActions(role: _Role, index: str) -> set[str]:
    return {
        action
        for permission in role["index_permissions"]
        if any(
            re.fullmatch(pattern[1:-1], index) is not None
            if pattern.startswith("/") and pattern.endswith("/")
            else fnmatchcase(index, pattern)
            for pattern in permission["index_patterns"]
        )
        for action in permission["allowed_actions"]
    }


def test_refuses_overlapping_repository_prefixes_and_unpinned_artifacts() -> None:
    operations: type = loadOperations()
    with pytest.raises(ValueError):
        operations.renderBundle({**createManifest(), "archive_sha512": "latest"})
    with pytest.raises(ValueError, match="overlap"):
        operations.renderBundle({**createManifest(), "translog_prefix": "knowhere/live"})


def createInventory() -> list[dict[str, object]]:
    return [
        {"name": "knowhere-lexical-v1-hot", "uuid": "uuid-hot", "state": "open", "primary_shards": 1},
        {"name": "knowhere-lexical-v1-cold", "uuid": "uuid-cold", "state": "closed", "primary_shards": 1},
    ]


def test_snapshot_explicitly_includes_closed_indexes_and_never_opens_them() -> None:
    operations: type = loadOperations()
    plan = operations.planSnapshot(createInventory(), boundarySha256="d" * 64, snapshotName="hourly-20261105-1200")
    assert plan["request"]["body"]["indices"] == [item["name"] for item in createInventory()]
    assert plan["request"]["body"]["ignore_unavailable"] is False
    assert plan["request"]["body"]["partial"] is False
    assert plan["request"]["body"]["expand_wildcards"] == "all"
    assert "_open" not in str(plan)
    assert plan["coverage_verified"] is False


def createSnapshot() -> dict[str, object]:
    return {
        "snapshot": "hourly-test", "uuid": "snapshot-uuid", "state": "SUCCESS", "indices": [item["name"] for item in createInventory()],
        "remote_store_index_shallow_copy": False, "failures": [],
        "start_time_in_millis": 1_000, "end_time_in_millis": 2_000,
        "shards": {"total": 2, "successful": 2, "failed": 0},
        "metadata": loadOperations().planSnapshot(createInventory(), boundarySha256="d" * 64, snapshotName="hourly-test")["request"]["body"]["metadata"],
    }


def createShardStatus() -> dict[str, object]:
    return {"snapshots": [{"snapshot": "hourly-test", "uuid": "snapshot-uuid", "state": "SUCCESS", "indices": {
        item["name"]: {"shards": {"0": {"stage": "DONE"}}} for item in createInventory()
    }}]}


@pytest.mark.parametrize("change", [
    {"state": "PARTIAL"}, {"indices": ["knowhere-lexical-v1-hot"]},
    {"shards": {"total": 1, "successful": 1, "failed": 0}},
    {"remote_store_index_shallow_copy": True},
])
def test_snapshot_success_without_complete_catalog_shard_and_full_copy_coverage_is_rejected(change: dict[str, object]) -> None:
    operations: type = loadOperations()
    outcome = operations.verifySnapshot(createInventory(), {**createSnapshot(), **change}, observedInventory=createInventory(), boundarySha256="d" * 64, verifiedBoundarySha256="d" * 64, shardStatus=createShardStatus(), verifiedAt=3_000)
    assert outcome["coverage_verified"] is False


def test_snapshot_boundary_identity_and_catalog_change_independently_fail_verification() -> None:
    operations: type = loadOperations()
    changed: list[dict[str, object]] = [{**createInventory()[0], "uuid": "new-uuid"}, createInventory()[1]]
    outcome = operations.verifySnapshot(createInventory(), createSnapshot(), observedInventory=changed, boundarySha256="d" * 64, verifiedBoundarySha256="e" * 64, shardStatus=createShardStatus(), verifiedAt=3_000)
    assert outcome["coverage_verified"] is False
    assert len(outcome["errors"]) >= 2
    success = operations.verifySnapshot(createInventory(), createSnapshot(), observedInventory=createInventory(), boundarySha256="d" * 64, verifiedBoundarySha256="d" * 64, shardStatus=createShardStatus(), verifiedAt=3_000, boundaryCapturedAtMillis=500)
    assert success["coverage_verified"] is True
    assert success["completed_at_millis"] == 2_000
    assert success["verified_at_millis"] == 3_000
    assert success["data_boundary_age_millis"] == 2_500


@pytest.mark.parametrize("metadata", [None, {}, {"inventory_sha256": "x" * 64, "boundary_sha256": "d" * 64}, {"inventory_sha256": "a" * 64, "boundary_sha256": "x" * 64}])
def test_snapshot_metadata_must_bind_the_actual_catalog_and_boundary(metadata: object) -> None:
    operations: type = loadOperations()
    outcome = operations.verifySnapshot(createInventory(), {**createSnapshot(), "metadata": metadata},
        observedInventory=createInventory(), boundarySha256="d" * 64, verifiedBoundarySha256="d" * 64,
        shardStatus=createShardStatus(), verifiedAt=3_000, boundaryCapturedAtMillis=500)
    assert outcome["coverage_verified"] is False
    assert any("metadata" in error for error in outcome["errors"])


def test_backup_requires_per_index_done_shards_not_only_aggregate_success() -> None:
    operations: type = loadOperations()
    status: dict[str, object] = createShardStatus()
    status["snapshots"][0]["indices"]["knowhere-lexical-v1-cold"]["shards"]["0"]["stage"] = "FAILURE"
    result = operations.verifySnapshot(createInventory(), createSnapshot(), observedInventory=createInventory(), boundarySha256="d" * 64, verifiedBoundarySha256="d" * 64, shardStatus=status, verifiedAt=3_000)
    assert result["coverage_verified"] is False


def test_retention_keeps_three_verified_points_even_when_older_than_seven_days() -> None:
    operations: type = loadOperations()
    now: int = 30 * 86_400_000
    points: list[dict[str, object]] = [
        {"snapshot": f"verified-{index}", "state": "SUCCESS", "coverage_verified": True, "completed_at_millis": index * 86_400_000}
        for index in range(1, 5)
    ]
    points.append({"snapshot": "recent-partial", "state": "PARTIAL", "coverage_verified": False, "completed_at_millis": now - 1_000})
    outcome = operations.planRetention(points, nowMillis=now)
    assert outcome["protected"] == ["verified-4", "verified-3", "verified-2"]
    assert outcome["delete"] == ["verified-1"]
    assert outcome["deletion_api"] == "DELETE /_snapshot/knowhere-full/{snapshot}"


def test_restore_reserves_before_each_batch_and_counts_open_reserved_uncertain() -> None:
    operations: type = loadOperations()
    plan = operations.planRestore([f"index-{index}" for index in range(45)], openCount=350, reservedCount=20, uncertainCount=10, batchLimit=32,
        openIndexLimit=400)
    assert [len(batch["indices"]) for batch in plan["batches"]] == [20, 20, 5]
    assert plan["batches"][0]["actions"] == ["reserve", "restore", "verify-identities-and-boundary", "close-idle", "reconcile-and-release"]
    assert plan["recheck_capacity_before_each_batch"] is True
    with pytest.raises(ValueError, match="capacity"):
        operations.planRestore(["index-one"], openCount=400, reservedCount=0, uncertainCount=0, batchLimit=32, openIndexLimit=400)


def test_restore_plans_batches_within_the_environment_open_index_limit() -> None:
    operations: type = loadOperations()
    plan = operations.planRestore([f"index-{index}" for index in range(25)], openCount=85, reservedCount=0, uncertainCount=0, batchLimit=32,
        openIndexLimit=100)
    assert [len(batch["indices"]) for batch in plan["batches"]] == [15, 10]
    with pytest.raises(ValueError, match="capacity"):
        operations.planRestore(["index-one"], openCount=100, reservedCount=0, uncertainCount=0, batchLimit=32, openIndexLimit=100)


def test_recovery_refuses_unfenced_issuer_or_missing_current_published_boundary() -> None:
    operations: type = loadOperations()
    receipt: dict[str, object] = {"old_issuer_stopped": False, "application_gated": True, "native_writers_settled": True, "old_epoch": 3, "new_epoch": 4, "proof_sha256": "a" * 64}
    with pytest.raises(ValueError, match="fenced"):
        operations.planRecovery("full-snapshot", receipt, requiredBoundary="b" * 64, restoredBoundary="c" * 64)
    receipt["old_issuer_stopped"] = True
    plan = operations.planRecovery("full-snapshot", receipt, requiredBoundary="b" * 64, restoredBoundary="c" * 64)
    assert plan["historical_snapshot_restored"] is False
    assert plan["historical_boundary_supplied"] is True
    assert plan["full_service_restored"] is False
    assert plan["reopen_traffic"] is False
    assert plan["rebuild_from_postgresql"] is False


def test_offnode_alerts_throttle_resolve_and_rearm_without_state_mutation() -> None:
    operations: type = loadOperations()
    metrics: dict[str, object] = {"native_available": False, "indexing_oldest_seconds": 301, "pg_copy_oldest_seconds": 1801, "latest_complete_snapshot_age_seconds": 7201, "backup_incomplete": True}
    first = operations.evaluateAlerts(metrics, {}, nowSeconds=1_000, repeatSeconds=900)
    assert {event["condition"] for event in first["events"]} == {"native-unavailable", "indexing-age", "pg-copy-age", "backup-age", "backup-incomplete"}
    second = operations.evaluateAlerts(metrics, first["state"], nowSeconds=1_001, repeatSeconds=900)
    assert second["events"] == []
    healthy: dict[str, object] = {"native_available": True, "indexing_oldest_seconds": 0, "pg_copy_oldest_seconds": 0, "latest_complete_snapshot_age_seconds": 0, "backup_incomplete": False}
    resolved = operations.evaluateAlerts(healthy, second["state"], nowSeconds=1_002, repeatSeconds=900)
    assert all(event["transition"] == "resolved" for event in resolved["events"])
    rearmed = operations.evaluateAlerts(metrics, resolved["state"], nowSeconds=1_003, repeatSeconds=900)
    assert all(event["transition"] == "firing" for event in rearmed["events"])
    assert rearmed["mutates_job_or_backend"] is False


def test_release_abort_budget_uses_measured_restoration_and_explicit_margin() -> None:
    operations: type = loadOperations()
    impact: datetime = datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
    outcome = operations.planRelease(impact, restorationSeconds=1_800, marginSeconds=600)
    assert outcome["latest_abort_at"] == (impact + timedelta(seconds=4_800)).isoformat()
    assert "settle" in outcome["forward_verbs"]
    assert outcome["automatic_retry_after_resume"] is False
    assert outcome["schema_downgrade"] is False
    with pytest.raises(ValueError):
        operations.planRelease(impact, restorationSeconds=7_000, marginSeconds=600)


def test_matching_boundary_alone_cannot_claim_completed_recovery_or_reopen_traffic() -> None:
    operations: type = loadOperations()
    proof: dict[str, object] = {"old_issuer_stopped": True, "application_gated": True, "native_writers_settled": True, "old_epoch": 3, "new_epoch": 4, "proof_sha256": "a" * 64}
    plan = operations.planRecovery("healthy-volume", proof, requiredBoundary="b" * 64, restoredBoundary="b" * 64)
    assert plan["full_service_restored"] is False
    assert plan["reopen_traffic"] is False
    assert plan["published_boundary_matches"] is True


def test_cost_plan_requires_complete_current_quote_and_bounds_recovery_capacity() -> None:
    operations: type = loadOperations()
    quote: dict[str, object] = {
        "as_of": "2026-11-05", "source": "https://aws.amazon.com/ec2/pricing/on-demand/",
        "compute_hour": 0.1, "gp3_gib_month": 0.1, "s3_gib_month": 0.1,
        "put_per_thousand": 0.1, "get_per_thousand": 0.1, "network_gib": 0.1,
        "kms_per_ten_thousand": 0.1,
    }
    usage: dict[str, object] = {"remote_gib": 10, "snapshot_gib": 20, "put_requests": 2_000, "get_requests": 3_000, "network_gib": 0, "kms_requests": 0, "temporary_recovery_hours": 2,
        "temporary_recovery_extra_gib": 120, "temporary_recovery_s3_gib_month_equivalent": 0,
        "temporary_recovery_put_requests": 0, "temporary_recovery_get_requests": 0,
        "temporary_recovery_network_gib": 0, "temporary_recovery_kms_requests": 0}
    result = operations.planCost(quote, usage)
    assert result["monthly_estimated_usd"] == pytest.approx(88.5)
    assert result["temporary_recovery_estimated_usd"] == pytest.approx(0.232877)
    assert result["quote_is_actual_bill"] is False
    assert result["approved_to_provision"] is False
    with pytest.raises(ValueError):
        operations.planCost({}, usage)


def test_preflight_binds_exact_manifest_and_cost_and_never_infers_approval() -> None:
    operations: type = loadOperations()
    result = operations.preflight(createManifest(), proofs={})
    assert result["ready_to_provision"] is False
    assert "explicit-cost-approval" in result["missing"]
    assert "private-S3-gateway-route-and-policies" in result["missing"]
    assert "ARM64-AMI-and-pinned-plugin-artifacts" in result["missing"]
    assert result["manifest_sha256"]


def test_scheduler_templates_keep_monitor_outside_the_hourly_backup_and_worker_queue() -> None:
    operations: type = loadOperations()
    bundle = operations.renderBundle(createManifest())
    assert "OnCalendar=*-*-* *:*:00" in bundle["knowhere-native-backup.timer"]
    assert "Persistent=true" in bundle["knowhere-native-backup.timer"]
    assert "monitor-check.sh" in bundle["knowhere-native-monitor.service"]
    assert "monitor.py" in bundle["monitor-check.sh"]
    assert "celery" not in bundle["knowhere-native-monitor.service"].lower()
    assert "OnUnitActiveSec=60s" in bundle["knowhere-native-monitor.timer"]


def test_independent_full_restore_configuration_cannot_bootstrap_from_live_repositories() -> None:
    operations: type = loadOperations()
    bundle = operations.renderBundle(createManifest())
    independent = bundle["full-restore-opensearch.yml"]
    assert independent["cluster.remote_store.state.enabled"] is False
    assert not any(key.startswith("node.attr.remote_store.") for key in independent)
    assert bundle["full-restore-repository.json"]["settings"]["readonly"] is True
    assert bundle["deny-live-repositories-for-independent-restore.json"]["Statement"]
