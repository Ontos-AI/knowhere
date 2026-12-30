# Private OpenSearch installation and operation

This directory contains runnable configuration generators and operator adapters.
No AWS resource, native service, alert notification, staging campaign, or release
has been executed by these development tests. Real recovery, timing, load, and
notification delivery remain target-environment acceptance work.

## Prepare the reviewed installation

Copy `manifest.example.json` to a private location and fill the actual existing
VPC/subnet/AZ, approved ARM64 AMI, API/worker/management security groups, S3 gateway
prefix list, buckets/prefixes, certificate DNs, archive/plugin paths and SHA-512
digests, and reviewed application commit. Empty example values intentionally fail
validation. No bucket, NAT gateway, KMS key, replica, or second always-on node is
created by the generated CloudFormation template. Existing private SSM endpoints,
their endpoint security group, the S3 gateway route/policy, DNS, and encryption
access must be verified independently.

```bash
uv run --offline --frozen python deploy/opensearch/manage.py render \
  --manifest /private/knowhere-native/installation.json \
  --directory /private/knowhere-native/reviewed-bundle

uv run --offline --frozen python deploy/opensearch/manage.py preflight \
  --manifest /private/knowhere-native/installation.json \
  --proofs /private/knowhere-native/actual-preflight-receipts.json \
  --output /private/knowhere-native/preflight.json

uv run --offline --frozen python deploy/opensearch/manage.py cost \
  --quote /private/knowhere-native/current-quote.json \
  --usage /private/knowhere-native/bounded-usage.json \
  --output /private/knowhere-native/cost-plan.json
```

`operations.py` defines the exact quote/usage schema. Include 730 compute hours,
120 GiB gp3, actual remote/snapshot storage and PUT/LIST/GET/network/existing-KMS
usage, and separately bounded temporary recovery compute, extra EBS, S3 and
requests. The generator supplies no invented prices or request-volume estimates.
Keep current quote sources/dates, actual account/network/bucket policies, resource
identifiers and the campaign's maximum approved spend with the private manifest.

The bundle renders one node of the manifest's `instance_type`: `r7g.large`
(16 GiB, 8-GiB heap) or `r7g.xlarge` (32 GiB, 16-GiB heap, the default when the
field is absent). The heap is always half of the node's memory. It also renders an
encrypted retained 100-GiB gp3
data volume (3,000 IOPS/125 MiB/s), and a 20-GiB encrypted system volume. It enables
remote segments/translogs/state, request-durable translogs, mandatory REST/transport
TLS and client certificate authentication. Repository S3 credentials come from
the node's scoped instance role. Application clients receive separate certificate
identities; they receive no snapshot/restore/node-administration role.

CloudFormation execution is an explicit approved operator action outside this
tool. Review a change set from `cloudformation.json` and preserve its resource
receipts. The template's retained volume continues to exist after stack removal.

### Change the node size

Changing `InstanceType` on an `AWS::EC2::Instance` is an update with "some
interruptions": CloudFormation stops and starts the instance, which keeps its
private IPv4 address and attached volumes. Changing `ImageId` replaces the
instance instead. A one-node cluster is unavailable to retrieval while the node
is stopped, so resize in a maintenance window:

1. Confirm a recent full snapshot completed, then `POST /_flush` and record the
   index catalog (open/closed counts, shard count, document counts).
2. Install a systemd drop-in that sets `OPENSEARCH_JAVA_OPTS` to half of the new
   node's memory, then `systemctl daemon-reload` without restarting the service.
3. Create a change set from the stack's **current** template with only
   `InstanceType` changed, check that the instance is modified and not replaced,
   and execute it. The shared production stack was not created from this
   generator (its logical IDs are `Host`/`DataVolume`), so do not replace its
   template with a rendered `cloudformation.json`.
4. After start, compare the catalog with step 1, check the heap maximum with
   `GET /_nodes/stats/jvm`, run one search and one small ingestion, and watch
   the next backup.

Roll back the same way with the previous `InstanceType` and the drop-in removed.

## Install and authenticate

Run `install` on the approved ARM64 host. Its default prints the plan without
root, artifact access, mounting, or service changes:

```bash
uv run --offline --frozen python deploy/opensearch/manage.py install \
  --bundle /private/knowhere-native/reviewed-bundle \
  --data-device /dev/disk/by-id/APPROVED_EBS_DEVICE \
  --data-volume-id vol-APPROVED \
  --tls-directory /run/secrets/knowhere-native-node
```

For approved execution add `--execute --approval /private/approval.json` and a new
`--output` receipt. The installer verifies artifact digests and device serial,
mounts an existing ext4/XFS filesystem, installs a persistent UUID mount unit,
installs the pinned repository plugin, and enables systemd supervision. It never
formats a device or starts the service. An existing binary with another digest
requires a separately reviewed upgrade. Copy the reviewed operational config and
preserve its receipt outside the data disk.

The approval JSON must bind `manifest_sha256`, `approved:true`, an actual
`user_approval_reference`, `bounded_cost_plan_sha256`, timezone-qualified
`expires_at`, and approved `purposes` (`install`, `bootstrap`, `backup`, `recovery`,
or `release`). This is a record of prior explicit user approval; generating a
template or editing an approval file does not itself grant approval.

Use the node/admin certificate material to start and initialize the Security
plugin through the printed `securityadmin.sh` command. Keep the admin key outside
application/node runtime config. Then review/run `manage.py bootstrap --manifest
...`, adding the approved receipt and `--execute` only for actual initialization.
It registers the independent full repository, verifies all live/state/full
repositories, and installs the request-durability index template.

For both worker and API clients, mount these exact environment/file bindings:

```text
KNOWHERE_OPENSEARCH_URL=https://APPROVED_PRIVATE_DNS:9200
KNOWHERE_OPENSEARCH_CA_FILE=/run/secrets/knowhere-native/ca.pem
KNOWHERE_OPENSEARCH_CLIENT_CERT_FILE=/run/secrets/knowhere-native/client.pem
KNOWHERE_OPENSEARCH_CLIENT_KEY_FILE=/run/secrets/knowhere-native/client-key.pem
```

Basic authentication is alternatively supported with
`KNOWHERE_OPENSEARCH_USERNAME` and `KNOWHERE_OPENSEARCH_PASSWORD_FILE` against a
separately reviewed node authentication configuration. The generated node bundle
uses mutual TLS. Private keys/password files must be bounded regular files with
no group/other permissions; preserve hostname verification and explicit CA trust.
Non-loopback HTTP and public/metadata IPs are rejected. The one exception,
`KNOWHERE_OPENSEARCH_ALLOW_INSECURE_HTTP=true`, allows a private `http://`
endpoint without TLS or authentication for a self-hosted Compose OpenSearch;
the staging and production entrypoint refuses to start when it is set. URL credentials are
rejected. The two client runtimes retain at most two credential generations per
endpoint/process or API event loop, avoid joining an active old pool, and require
a coordinated restart before a third generation. Rehearse rotation on actual
authenticated clients; the local SSL-context tests are development evidence.

## Host monitoring

`host-monitoring-stack.yaml` is deployed as its own stack,
`knowhere-opensearch-monitoring`, so monitoring changes never update the host
stack. It grants the host role permission to publish only to the `CWAgent`
namespace and stores the CloudWatch agent configuration in SSM Parameter Store.
The agent reports the data-volume usage, available host memory and the OpenSearch
process count every minute. The heap pressure publisher (below) adds heap and
old-generation use. Seven alarms feed one composite alarm,
`knowhere-opensearch-action-required`, which notifies the existing alert topic on
both alarm and recovery:

| Alarm | Condition |
| --- | --- |
| `knowhere-opensearch-status-check-failed` | EC2 status check fails for 3 consecutive minutes. |
| `knowhere-opensearch-process-down` | No OpenSearch process for 3 consecutive minutes. Missing data counts as down. |
| `knowhere-opensearch-data-disk-high` | Data volume at or above 75% for 15 minutes. |
| `knowhere-opensearch-cpu-high` | Host CPU averages 85% or more for 15 minutes. |
| `knowhere-opensearch-heap-pressure` | Heap use at or above 95% for 3 consecutive minutes. |
| `knowhere-opensearch-old-gen-pressure` | Old-generation use at or above 80% of the heap for 3 consecutive minutes. |
| `knowhere-opensearch-memory-low` | Available host memory at or below 10% for 5 consecutive minutes. |

The two heap thresholds are the managed service's recommended
[`JVMMemoryPressure` and `OldGenJVMMemoryPressure` alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html).
The 10% memory threshold is a Knowhere choice. The heap is locked and
pre-touched, so available memory is what is left for the page cache and direct
buffers. Missing heap data is not an alarm; the process alarm covers a dead node.

Deploy changes through a reviewed change set:

```bash
aws cloudformation create-change-set --stack-name knowhere-opensearch-monitoring \
  --change-set-name <name> --capabilities CAPABILITY_IAM \
  --template-body file://deploy/opensearch/host-monitoring-stack.yaml \
  --parameters ParameterKey=HostRoleName,ParameterValue=<host role> \
               ParameterKey=HostInstanceId,ParameterValue=<instance id> \
               ParameterKey=MetricsBucketName,ParameterValue=<shared bucket>
```

Install the agent once with the `AWS-ConfigureAWSPackage` SSM document
(`AmazonCloudWatchAgent`), then load the configuration with
`AmazonCloudWatch-ManageAgent` using `optionalConfigurationSource=ssm` and the
parameter name from the stack. A replacement host needs both steps again and a
stack update with its instance ID. These alarms watch the host and process,
not search correctness.

### Daily backup check

The worker checks once a day, at 20:07 UTC, that OpenSearch took a
good scheduled snapshot. The snapshots come from a Snapshot Management policy on
the node that starts at 19:00 UTC. The check lists the snapshots in
`KNOWHERE_OPENSEARCH_BACKUP_REPOSITORY` and ignores those no policy created. It
writes one log record, which reaches the existing Logfire project:

| Event | Level | Meaning |
| --- | --- | --- |
| `lexical.backup.verified` | info | A scheduled snapshot ended in `SUCCESS` within 24 hours. It lists every physical index in registered pairs whose own creation time was at or before the snapshot start. The live UUIDs match the registry. |
| `lexical.backup.overdue` | error | No recent scheduled snapshot passed the status and index coverage checks. |
| `lexical.backup.unverified` | error | The worker could not read the snapshot list or the publication registry. |

The setting is empty by default, which turns the check off. Each deploy job in
`.github/workflows/build-images.yml` passes its own value under that one name:
empty for staging, which has no scheduled snapshots, and `knowhere-prod-full`
for production. To turn the check on for a deployment:

1. Grant `cluster:admin/snapshot/get` to its live worker role
   (`knowhere_prod_worker` in production) before the release.
   Extend that role; `ecs_entrypoint.py` refuses a worker mapped to a second one.
2. Include both `<prefix>-*` and `<prefix>_grep-*` in the snapshot policy and
   grant the backup and monitor roles access to both patterns. Check the actual
   snapshot inventory after changing a policy.
3. Set the value in its deploy job to the repository name and release.

Empty the value and release again to turn it off. The check cannot report
while the worker or its scheduler is down, and it does not show that a snapshot
can be restored.

### Node metrics records

`metrics_recorder.py` records the node every 30 minutes for later analysis. It
raises no alarm and changes nothing on the node. Each run:

- makes three filtered GET requests: node stats, cluster health and the index
  listing;
- reads only the JSON server log lines written since the previous run, and
  counts completed opens and closes per namespace prefix plus the most opens in
  any 10 seconds. Concurrent opens queue on the cluster manager, so that burst
  is what makes cold opens slow;
- writes one gzip JSON record of about 1 KB to `/var/lib/knowhere-metrics/outbox`
  on the root volume and uploads it to
  `s3://<shared bucket>/opensearch/shared/metrics/YYYY/MM/DD/`. A failed upload
  stays in the outbox for the next run. Local copies are kept for 30 days and
  200 MB at most.

`counters` are cumulative: subtract consecutive records, and treat a smaller
`node.jvmUptimeMillis` as a node restart. `activeNamespaces` counts open
namespace indexes whose search count changed since the previous record. It
includes non-user searches such as backfill verification, and a namespace opened
and closed within one window appears only in `opens` and `closes`.
`lifecycle.isComplete` is false on the first run and whenever a rotated log could
not be read.

The service runs at the lowest CPU and I/O priority with a 10% CPU and 128 MB
memory cap. It reads OpenSearch with a client certificate already on the host
and only sends GET requests. `MetricsArchivePolicy` lets the host role put
objects under the metrics prefix and nothing else.

Install or reinstall it on the host through SSM `AWS-RunShellScript` with the
three files from this directory, then run it once and read its summary line. The
environment file names the bucket, the region and the certificate files:

```bash
install -d -m 0700 /opt/knowhere-opensearch-metrics /etc/knowhere-opensearch-metrics
install -m 0600 metrics_recorder.py /opt/knowhere-opensearch-metrics/
install -m 0644 knowhere-opensearch-metrics.service knowhere-opensearch-metrics.timer /etc/systemd/system/
cat > /etc/knowhere-opensearch-metrics/environment <<'EOF'
KNOWHERE_METRICS_BUCKET=<shared bucket>
KNOWHERE_METRICS_REGION=<region>
KNOWHERE_OPENSEARCH_CA_FILE=<CA certificate>
KNOWHERE_OPENSEARCH_CLIENT_CERT_FILE=<client certificate>
KNOWHERE_OPENSEARCH_CLIENT_KEY_FILE=<client key>
EOF
systemctl daemon-reload
systemctl start knowhere-opensearch-metrics.service
journalctl -u knowhere-opensearch-metrics.service -n 1 --no-pager
systemctl enable --now knowhere-opensearch-metrics.timer
```

### Heap pressure gauges

`metrics_recorder.py --publish-pressure` makes one filtered `_nodes/_local/stats/jvm`
GET and publishes `opensearch_heap_used_percent` and
`opensearch_old_gen_used_percent` to the `CWAgent` namespace with an `InstanceId`
dimension, through `aws cloudwatch put-metric-data`. Both are percentages of the
maximum heap; G1 has no fixed old-generation size. It writes no record and keeps
no state. `knowhere-opensearch-pressure.timer` runs it every minute under the
same caps as the recorder. Each gauge is one custom metric ($0.30 a month each in
us-east-1).

Install it next to the recorder, after adding the host's instance ID to the
recorder's environment file:

```bash
echo 'KNOWHERE_METRICS_INSTANCE_ID=<instance id>' >> /etc/knowhere-opensearch-metrics/environment
install -m 0600 metrics_recorder.py /opt/knowhere-opensearch-metrics/
install -m 0644 knowhere-opensearch-pressure.service knowhere-opensearch-pressure.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start knowhere-opensearch-pressure.service
journalctl -u knowhere-opensearch-pressure.service -n 1 --no-pager
systemctl enable --now knowhere-opensearch-pressure.timer
```

Deploy the monitoring stack update first, then reload the agent configuration,
and install the publisher. Confirm with `aws cloudwatch list-metrics --namespace
CWAgent` that `mem_available_percent` and both gauges carry only the
`InstanceId` dimension the alarms expect.

## Hourly independent full backups

Install the generated backup and monitor services and timers on the existing
operational host, separate from the native node and parsing workers. Use an
immutable reviewed checkout, private `knowhere-ops` user/state directories,
and a root-owned mode-0600 `/etc/knowhere-native-ops/environment`. Install
`backup-cycle.sh` and `monitor-check.sh` under that directory and the systemd units
under `/etc/systemd/system`. The timer starts a bounded transient system service
with a fresh physical token on each due check. Its control group is fenceable by
the existing SSM operator. It polls every minute and attempts the next snapshot
after an hour from the previous submission, subject to prior operation completion
and reviewed target availability. A long-running or incomplete backup can delay
the next submission; the monitor runs independently.

The generated scripts list the exact `KNOWHERE_OPS_*` paths, Python interpreter,
frozen epoch/source, stable backup workflow UUID, and monitor freshness and repeat
intervals. Mount source `KNOWHERE_OPENSEARCH_*` and separate offline
`KNOWHERE_OFFLINE_OPENSEARCH_*` CA and client credential files. Use the existing
approved Logfire token. The monitor reads authoritative publication/PG-copy ages
and the backup journal, and checks native health separately. The resource pressure
file supplies separately reviewed thresholds/measurements. Logging is not proof
that a notification was delivered.

The backup driver exports the complete OPEN/CLOSED catalog and current published
document, revision, build, update and delete boundary from PostgreSQL under the
maintenance role. Its receipt binds compact per-build unit/term fingerprints,
the grep catalog, and each committed grep build's source digest and count,
without exporting tokens. The independent verifier checks grep row identities,
publication bindings, version metadata and ordered digests across every page.
The source native identity and catalog are read from
the approved endpoint and compared before submission. CLOSED shard counts come
from index metadata, so missing CAT health cannot silently drop a closed index.
The full snapshot explicitly includes managed names with `expand_wildcards:"all"`
and excludes global/security state. It does not open the source catalog or hold
an exclusive catalog lock across the native request.

A closed index can retain the verified restore operation ID for a repeated
release request. Independent backup includes it before its first reopen.
An opening, closing or uncertain index still blocks export. Snapshot admission
requires evidence of one primary per index in the snapshot. The restore
request sets replicas to zero and disables automatic replica expansion.
Live remote recovery charges the observed shard counts.

Use the independent restore bundle on the separately approved offline target.
Its template permits management ingress only, disables live remote state, and
uses read-only full-repository access with a deny policy on the live prefixes.
It is a temporary target within the approved cost window, with no second
always-on serving node. Install and bootstrap with `--full-restore`. The target
must have its own TLS service identity. Its reviewed target plan identifies the
actual existing role session, cluster/incarnation, old source UUID, three live
prefixes and one known existing sentinel key per prefix. To check actual denial
on that offline node before using it:

```bash
uv run --offline --frozen python deploy/opensearch/prove-offline-denial.py \
  --manifest /private/knowhere-native/installation.json \
  --plan /private/knowhere-native/offline-denial-plan.json \
  --approval /private/knowhere-native/offline-denial-approval.json \
  --output /private/knowhere-native/actual-offline-denial.json
```

Dry-run performs no network I/O. Approved `--execute` makes six bounded S3 read
checks using the offline EC2 instance profile. It records actual denied access
and the target identity without recording object keys. The backup plan binds
this exact private file by path and SHA, then independently checks the full
snapshot and actual restored payloads.

The pinned 3.9.0 upstream
[CLOSED full FS snapshot integration test](https://github.com/opensearch-project/OpenSearch/blob/4ee42a94e87f66fbf1e62a9871b1b87f91e02472/server/src/internalClusterTest/java/org/opensearch/snapshots/SharedClusterSnapshotRestoreIT.java#L894-L923)
closes one index, snapshots both names with closed expansion, and asserts complete
coverage without shard failures. To collect local component evidence, an operator
can run the two-index probe against the serially owned loopback node after its
existing `path.repo` is configured:

```bash
uv run --offline --frozen python scripts/probes/verify-opensearch-closed-snapshot.py \
  --endpoint http://127.0.0.1:OWNED_PORT \
  --repository-root /tmp/knowhere-kw01-backups \
  --receipt /private/knowhere-native/closed-full-copy.json
```

Add `--execute` only for that owned component probe. It retains two unique restored
synthetic indices and one FS snapshot, checks the source stayed CLOSED during full
capture, deletes only its two source indices, and verifies restored document
content. It performs no AWS operation and does not qualify independent S3 recovery.

```bash
uv run --offline --frozen python deploy/opensearch/launch-issuer.py \
  --kind operator --environment-file /etc/knowhere-native-ops/environment \
  --maximum-seconds 3600 -- backup \
  --manifest /private/knowhere-native/installation.json \
  --plan /private/knowhere-native/backup-plan.json \
  --journal /private/knowhere-native/backup-journal.json \
  --output /private/knowhere-native/new-backup-receipt.json \
  --operation-id APPROVED_BACKUP_WORKFLOW_UUID --epoch 42 \
  --source-hash REVIEWED_AGGREGATE_SOURCE_HASH \
  --operation-state-directory /var/lib/knowhere-native-ops \
  --approval /private/knowhere-native/backup-approval.json
```

Add `--execute` before `-- backup` only after approval. The backup plan binds
`source_incarnation`, `target_endpoint`, `target_cluster_uuid`,
`target_incarnation`, `offline_target_nonserving:true`,
`live_repository_denial_receipt_path` and `live_repository_denial_receipt_sha256`,
`batch_limit`, `snapshot_poll_seconds`, `restore_timeout_seconds` and
`cleanup_verified_clones:true`. Review the operator's own dry-run for its
canonical plan SHA; the approval additionally binds that SHA, aggregate source,
actual host fingerprint and canonical operation-state directory. Keep the same
workflow UUID and journal for recurring submissions; physical issuer UUIDs are
always one-use. Use a new output receipt on each run.

Before each restore batch, PostgreSQL admits at most
`KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT` (400 by default) combined open,
reserved and uncertain target indices. The verifier reads actual restored units
and checks their frozen fingerprints. Close must acknowledge the exact verified
clone, then source admission observes CLOSED before releasing its slot. Cleanup
deletes only exact owned, verified CLOSED clones after sealing their proof.
An unknown restore/close/delete is retained in the private journal; do not
replay it or reuse that target identity until reconciliation. Historical proof
and any new current-build coverage gap are separate.

The source journal records exact catalog/UUID and per-primary DONE evidence,
snapshot start/end/duration, data boundary and independent verification.
Retention protects the newest three verified points even beyond seven days,
rechecks their actual UUIDs before each native snapshot delete, and uses no
object TTL. File-only `manage.py snapshot-verify` is catalog review; a
caller-provided digest cannot satisfy the restored payload proof or retention floor.

## On-demand S3 indexing input cleanup

Run the operator script from the repository root on a DevOps host or one-off job
with access to the target environment's PostgreSQL database. Use the target
environment's database and object storage settings. Discovery and apply also
need access to the results bucket configured for indexing inputs.

```bash
uv run --package knowhere-shared python scripts/collect-indexing-inputs.py --dry-run
uv run --package knowhere-shared python scripts/collect-indexing-inputs.py --apply
```

Dry-run is the default. It counts eligible assigned inputs and inventoried
orphans in a read-only database transaction. Apply inspects fresh candidates
and rechecks references and active consumers under locks before deleting each
object. The JSON report includes the number collected and the number left
untouched. Apply exits with status 1 when any candidate was left untouched,
including when a new reference or consumer appeared after inspection.

To inventory objects that have yet to be registered, run the discovery mode.
It lists the indexing input prefix in S3 and updates the database inventory.
Newly observed orphans become eligible after the existing two-hour grace period.

```bash
uv run --package knowhere-shared python scripts/collect-indexing-inputs.py --discover
```

## Manual native recovery

An `uncertain` registry row on its own does not need this section. Resolution
closes it automatically (see `shared/services/retrieval/lexical/resolution.py`).
Start here only after the `lexical.index_lifecycle.unresolved` alert, which
means resolution kept failing: usually an index UUID or name mismatch, or a
node that is down.

Use the source-owned transition CLI with an explicitly authorized maintenance DB
role and exact epoch to gate/settle application publication. Fence the old native
issuer and preserve unresolved operations. Check actual AWS/process state before
attaching a volume or starting a replacement; marking an application job failed
does not prove that a native issuer stopped.

- Process or healthy volume: use the existing-host driver with the approved AWS
  account, original operator/native and replacement instance IDs, same AZ,
  EBS volume and filesystem UUID, and pinned installed-receipt SHA. Process
  recovery uses the same instance and never moves the volume. Healthy-volume
  recovery observes the old instance stopped before non-forced detach, waits
  for attach on the approved target, verifies filesystem and mount identity,
  and starts the pinned service. It never formats or provisions.
- Unresolved prior physical issuer: execute `native_operator.py fence-host` in its own
  physical unit. The plan binds the exact actual `old_issuer_receipt_path` and
  raw `old_issuer_receipt_sha256`, plus the old issuer identity fields. The
  source gate reserves one durable fencing intent before the SSM sends. It
  retains the actual command IDs and confirms the exact operator control group
  and native unit are stopped. If an acknowledgment is lost,
  `native_operator.py reconcile-fence --fence-token ORIGINAL_UUID` observes existing
  tagged commands only; it never reissues them. Takeover requires the proven
  receipt and exact old-token CAS. No TTL frees unknown authority.
- An interrupted first shadow pilot while PostgreSQL is serving can use
  `native_operator.py release-empty-shadow` with the same old-issuer plan. The command
  observes the collected transient unit through SSM and checks the exact native
  identity, namespace inventory, and primary shard history. It records the
  release only before any migration attempt or native write. The shared native
  service stays online. Run the selected inputs through the read-only
  preflight under the pilot's temporary database role before retrying.
- A shadow backfill that stopped after native writes while PostgreSQL is
  serving can use `native_operator.py release-stopped-shadow` with the same
  old-issuer plan. It observes the collected transient unit through SSM like
  `release-empty-shadow`, then releases only when no migration attempt is
  pending or running, no migration build is writing, no lease is unreleased,
  no offline reservation is open, and no namespace index is mid-lifecycle.
  Published shadow builds stay; they serve nothing until a cutover verifies
  coverage. Use it instead of `fence-host` on a node that other environments
  share, because `fence-host` stops `knowhere-opensearch.service`. It observes
  only the issuer's own unit, so use it only for a shadow backfill issuer,
  never for a backup issuer. An issuer killed mid-build leaves a running
  attempt, writing build or uncertain lease, and the command refuses; use
  `fence-host` then. Check each condition with read-only SQL before running it.
- After a successful host restart, execute the source-owned
  `native_operator.py reconcile-restart` against the same recovery operation UUID in
  a new physical invocation. The plan binds `inventory_path`, `inventory_sha256`,
  `host_recovery_receipt_path`, `transition_script_sha256`, `target_backend`
  and `maximum_step_seconds`. The restart inventory v1 contains
  `cluster_uuid`, `old_incarnation`, `new_incarnation` and
  `host_recovery_receipt_sha256`. It confirms same native UUID/new incarnation
  against actual metadata at the already advanced gated epoch, keeps uncertain
  slots and exact operation IDs, and performs no native mutation. Coverage
  verification and private/public API smoke still determine service restoration.
- Lost local data: bootstrap the approved live remote-state configuration on
  approved replacement infrastructure. Confirm the restored existing metadata,
  then use `live_remote` admission below for unassigned primaries or closed
  indexes. An empty running cluster is not recovered service.
- Independent full snapshot: use the separately approved readonly repository
  and verified data boundary, then the snapshot route below. The independent
  nonremote verifier establishes historical data recovery, not serving readiness
  or restored durability. Newer published data can remain unavailable.

Use the `launch-issuer.py --kind operator` form above with `fence-host`,
`reconcile-fence`, `release-empty-shadow`, `release-stopped-shadow`, `recover-process`,
`recover-volume`, or `reconcile-restart`.
For a takeover supply `--expected-issuer-token OLD_UUID --fence-receipt
/private/actual-fence.json` to the child command. Never start both old and new
native hosts against the retained data.

The source-owned restore inventory v1 is defined by
`shared/services/retrieval/lexical/restore_admission.py`. Snapshot plans bind the
approved snapshot UUID/manifest and exact old-to-new index UUID mapping. Fresh
snapshot restoration creates new physical index UUIDs; capture-time UUID stability
does not mean a restored index keeps its old UUID. `live_remote` plans instead bind
the reviewed remote-state evidence and existing target metadata, including
namespaces created after the last snapshot. No snapshot catalog is required there.

Reserve a registered private BM25 and grep pair in the same batch. The BM25
`builds` array still lists one baseline per current document. Verification also
reads the current published enrichments from PostgreSQL and checks each
attempt's exact BM25 units against its retained body, including empty builds.
The grep index entry lists every committed physical grep build with its
`document_id`, `revision_id`, `build_id` and expected row count as `unit_count`.
Give each index its own UUID mapping and close acknowledgment. Verification
adopts both UUIDs, the current enrichment UUIDs and the published grep receipts
in one transaction. Missing records, incompatible mappings or uncertain
ownership block release. Keep the gate closed until coverage is complete.

```bash
uv run --offline --frozen python deploy/opensearch/recovery.py submit \
  --manifest /private/knowhere-native/installation.json \
  --inventory /private/knowhere-native/restore-batch.json \
  --epoch 42 --open-index-limit 600 --operation-id APPROVED_OPERATION_UUID \
  --journal /private/knowhere-native/recovery/batch-journal.json \
  --receipt-directory /private/knowhere-native/recovery/receipts \
  --transition-source-hash APPROVED_SOURCE_HASH \
  --transition-script-sha256 APPROVED_COMMAND_HASH
```

The default prints a plan. Approved execution uses `launch-issuer.py --kind recovery`
with the same child arguments and an approval
whose `restore_inventory_sha256` binds the exact reviewed plan. Admission happens
before native restore and checks the authoritative charged union against
`KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT`. Pass the target environment's value as
`--open-index-limit`; the plan records it and every admission receipt must match it.
Already occupied native/registry slots are counted once. For live remote recovery,
the adapter uses each reserve-phase ID as `X-Opaque-Id`, selecting all-shard restore
for a closed index and unassigned-shard restore for an open index. Async acceptance
is recorded; it cannot replace READY/unit coverage verification.

Run `recovery.py finish` with the same operation/epoch/journal, the actual UUID/
remote-operation attestation inventory, and `--reservation` pointing to the original
reserve receipt. Source-owned verification checks actual per-build coverage and
adopts only the reviewed identities. It installs a new charged close fence. The
adapter closes under that verified reservation ID, records only acknowledged exact
closure, and releases after source-owned live CLOSED/identity reconciliation.
Unknown restore/close outcomes retain charges; do not repeat native operations or
restore the next batch until issuer/lifecycle uncertainty is reconciled.
The adapter verifies its own HTTP target cluster UUID and single-node incarnation
before each native mutation. Recovery and release also pass the reviewed aggregate
`--expected-source-hash` into the transition process, which checks it before any
session/admission mutation. A matching script checksum alone is insufficient.

Reserve each bounded batch before restore, count current open/reserved/uncertain
state, and verify/close/reconcile it before the next batch. Do not mass-restore a
catalog and enforce capacity afterward. Required current published builds and API
hydration must pass before a separately controlled traffic reopen. Missing newer
builds remain unavailable/escalated; no PG regeneration or pointer rewind exists.
Measure original-disruption-to-serving time, including detection, human response
and failed earlier attempts, against the 15-minute healthy-volume and one-hour
lost-volume goals. Historical snapshot restoration is a separate result.

## Private grep cutover and direct rollback

The private grep mapping `grep-v4` uses Unicode default case folding
(`unicode-default-casefold-v1`) for literal queries, indexed positions and
snippet offsets. For example, `STRASSE` finds `Straße`. Combining marks,
accents, punctuation, whitespace and width remain significant. A plain
`istanbul` does not match `İstanbul` and `file` does not match `fıle`.
Whole-word search tokenizes the original spelling with the shared word rule.
For each folded literal of at least three code points, OpenSearch matches an
ordered phrase of overlapping trigrams with zero slop. Shorter literals use
single-character positions in the same request. Both fields use the same
folded input, including spaces and punctuation, and stay out of stored `_source`.
Document lists and misses fetch no chunk bodies. The reader fetches original
text only for the selected snippet IDs. Timeouts and incomplete responses fail
the request without retrying through SQL.

A request searches the whole namespace index without a lease or a transaction.
One read-only PostgreSQL transaction then checks the builds that matched and
loads the visible text. A `scope` argument adds one transaction before the search,
and every further 1,000 matching chunks add one more. Rows of unpublished,
replaced or archived documents are ignored. If a matched document was published
during the search, the request searches once more. Replaced rows stay in the index
for at least 60 seconds, twice the read deadline. Later sweeps remove them. The
idle sweep can close an index during a read, and the read then opens it again.

A request cannot notice that rows are gone. The hourly `maintainLexical` sweep
checks live analyzers and published row counts. When any selected row has
nonempty text, the sweep also searches for one known prefix on its source row.
A miss fails that attempt even if the sampled row was just retired. Two failed
attempts log `lexical.grep.incomplete` and set
`grep_namespace_indexes.incomplete_since`. Grep in that namespace then fails
with an explicit error. Check the live analyzer configuration even if counts
match. Correct analyzer drift before rebuilding affected documents with
`scripts/backfill-grep.py --mode reconcile`. The next passing check clears the mark and logs
`lexical.grep.restored`. A completed `--mode verify` or `--mode handover` under a
freeze also clears it. `checked_at` records the last check. Each sweep reserves
its first minute for coverage, starting with the oldest unchecked indexes.
Closed indexes remain closed except those marked incomplete. Alert on repeated
`Grep coverage deferred` warnings. Track `skipped`, `never_checked` and
`oldest_age_seconds` to detect a growing backlog or a failing index.

A grep index created in a namespace that already has published documents starts
with `incomplete_since` set. Grep there fails with the same explicit error, so a
new upload cannot hide older documents before the build below has covered them.
A namespace whose first document is published by this release is not affected.

Use a fresh verified grep index when changing the mapping or Unicode rules.
Do not relabel an older index. Verify word, character and trigram counts and field
presence against the frozen input, including empty streams, in addition to
IDs, row digests, filter and order fields. A folded string of length `n` has
`max(0, n - 2)` trigram positions. Activation and restore also read the stored
word and character inputs and compare them against the frozen projection,
including equal-length substitutions. Neither field is in `_source`.
Budget disk space for these stored fields and rebuild pre-release `grep-v3`
indexes before switching. Keep independent known-answer queries in the smoke test.

Use one scheduled maintenance window for [#682](https://github.com/Ontos-AI/knowhere/issues/682).
The PostgreSQL backend and shared Demo Catalog keep their existing paths.
Keep PostgreSQL `term_search_text`, its indexes, BM25 writes, retained inputs
and the previous deployment artifacts current throughout this release.

### Check access and capacity

Every private OpenSearch namespace has two physical indexes. The existing
`<prefix>-<fingerprint>` holds BM25 and `<prefix>_grep-<fingerprint>` holds grep.
Both use the first 48 hexadecimal characters of the namespace fingerprint.
The underscore separates grep from the previous release's managed names.
The shared Demo Catalog continues to use its existing BM25 index.

Apply the rendered roles and index template before prebuild. Run the
`application-roles` check below for both API and worker. Both roles need
publication, search, `indices:admin/refresh*` and the two grep index actions
`indices:data/read/point_in_time/create` and
`indices:data/read/point_in_time/delete`. Worker cleanup also needs scroll,
bulk delete, delete-by-query and refresh permissions. Scope these grants to
the rendered index patterns. Include both patterns on the recovery target.

The application counts opening, open, closing, uncertain and unregistered
open indexes under both managed prefixes against one
`KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT`. Turnover starts at
`KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK` and aims for
`KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK`. A live lease protects the pair.
The application defaults are 400/360/320. The shared deployment workflow
selects one profile for both services from the repository variable
`KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT`. Only the exact value `2000` selects
the larger profile. This variable controls admission, and changing it does
not resize the cluster or update already running tasks.

| Node limit | Production open / high / low | Staging open / high / low | Production reserve in staging | Staging reserve in production |
|---:|---:|---:|---:|---:|
| 1,000 (default) | 600 / 540 / 480 | 100 / 90 / 80 | 600 | 100 |
| 2,000 | 1,000 / 900 / 800 | 100 / 90 / 80 | 1,000 | 100 |

Set `KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT` to the actual single-node
`cluster.max_shards_per_node` value (default 1,000). The default
`KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE` is 40. Before opening grep,
admission charges all observed open primaries and replicas across the node,
including system indexes and other consumers, plus pending reservations,
the requested shards and the recovery reserve. It also leaves space for the
previous release to open BM25 indexes up to its full application limit.
Set `KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS` to a JSON object mapping each
other deployment's BM25 prefix to its rollback limit, for example
`{"peer-lexical-v1":100}`. On a dedicated node the default is `{}`.
Admission reserves each peer's unused slots as well as the local ones.
An observed BM25 namespace offsets one reserved primary for its own prefix.
Replicas and temporary indexes continue to count separately. A cold BM25
reopen uses one reserved primary. Its additional shards must fit alongside
all remaining local and peer rollback slots and the recovery reserve.
With the default deployment limits, 700 single-shard BM25 slots and a
40-shard recovery reserve leave at most 260 shards for grep, system indexes,
replicas, temporary builds and any other consumers combined.

Every deployment must use the same node limit, recovery reserve and set of
prefix limits (including its own). Pause new admissions while profiles differ.
The remaining grep budget is split in proportion to open limits, rounding
cumulative shares down in ascending order of limit and then prefix. For
example, 16 other shards leave 244 grep shards in the default profile. Staging
gets 34 and production gets 210. Both count existing grep shards and local
reservations against their share. Unused shares cannot be borrowed. Check the
local open limit too. Restart and restore must fit both budgets before proceeding.

At 2,000, 500 production pairs and 50 staging pairs with one primary and
zero replicas consume 1,100 shards. Allow another 550 for BM25 rollback,
40 for recovery and, for example, 16 other shards. That leaves 294. Measure
real occupancy again before rollout, including plugin and temporary shards.

1. Rehearse mixed reads, paired writes and restart on comparable Linux
   storage. Check acknowledgement timeouts, latency, rejects and breaker
   trips, then verify both indexes and document counts after restart.
2. Once the rehearsal passes, change the persistent
   `cluster.max_shards_per_node` on the shared node to `2000`. Read back
   `GET /_cluster/settings?flat_settings=true&include_defaults=true` and
   check for a transient override before setting the repository variable.
3. Deploy staging first so it reserves the larger production allowance.
   Verify the API and worker settings and health before rolling production.
4. To return to the default profile, stop new provisioning, let idle pairs
   close and confirm the smaller budget covers actual shards, both rollback
   reserves and recovery. Restore the default variable, deploy production
   first and then staging. Reduce the node limit last.

Record actual open and reserved shards by role and owner, disk and merge
peaks, heap, cold-open latency, ingestion throughput and concurrent BM25 and
grep tail latencies. Rehearse with the intended operating size and recovery
margin. Obtain the reviewed budget before the full historical build. Defer
provisioning when capacity is exhausted.

### Build and hand over

1. Record the release owner, exact source revision, previous and target ECS
   task-definition ARNs and image digests, routing, step deadlines and rollback
   reserve. Exclude concurrent deployments, restores, moves and cleanup.
   Install the additive schema while the previous application serves traffic.
   Confirm its API and workers can still publish and reopen BM25.
2. Run a single low-priority operator process from the new checkout with the
   target database, retained-input and OpenSearch configuration. Set its
   `DATABASE_URL` to a direct PostgreSQL endpoint. Transaction pooling cannot
   preserve the session advisory lock across commits. The command rejects Neon
   pooler hostnames. Check proxies and aliases independently. Treat a lost
   operator lock as a failed run even if a checkpoint was recorded.
   Use a unique release ID of at most 36 characters. Start with a bounded pass.

   ```bash
   uv run --offline --frozen python scripts/backfill-grep.py \
     --release-id "$RELEASE_ID" --mode prebuild --limit 100 --interval-seconds 0.1
   ```

   Exit 2 means a bounded pass paused. Resume with the same release ID and
   mode. Omit `--limit` to finish. Exit 1 blocks progress. Inspect
   `grep_release_checkpoints` and reconcile the failed document before
   resuming. Exit 0 means the pass completed. Record checked and changed
   counts, elapsed time and remaining capacity.

   Each build is read back from OpenSearch after it is written. The command then
   records digests of the document's committed rows and grep receipts in
   `grep_document_checks`. A repeated prebuild processes only documents whose
   digests changed. It works through one namespace at a time. Between namespaces it
   settles unresolved indexes and closes idle ones, because the workers that
   normally do this may be stopped.

   During document processing the command retries an index admission timeout,
   an unanswered request or an unresolved index. All three share a limit of
   five attempts per document. Before each retry it waits 5, 10, 15 or 20 seconds
   and runs index maintenance. A changed document, a content difference or an
   unrelated timeout stops the pass immediately. An exhausted retry leaves the
   checkpoint at the last successful document. Resume `prebuild` or `reconcile`
   after correcting the cause. Each `handover` and `verify` attempt captures a
   new snapshot and starts at the first document. Each document attempt
   checks its starting state against that snapshot before preparing a write.
   The final inventory comparison also covers changes behind the cursor.

   First creation retries use the same ownership token until a UUID is bound.
   An absent index can still appear after a lost response. A different or
   missing token on an unbound index requires operator verification.

   Watch `lexical.index.admission` during the pass. The synchronous admission
   path logs the role, elapsed time and budget for timeouts and for successful
   admissions taking at least 4.5 of the available 5 seconds. This includes
   eviction and the next capacity check. Opening or creating the admitted
   index has its own deadline. Track slow successes and timeouts separately
   from document retries. If they recur, check open slots, rollback and recovery
   reserves, close latency and database lock waits before increasing load.

   While the previous release still serves, run `--mode reconcile` once to read
   every document again independently of the build. Then repeat prebuild until a
   pass processes only recent changes. Budget a full read of all documents
   for the frozen pass. Rehearse that pass with the intended hardware and
   data distribution before scheduling downtime.
3. Start the disruption clock at first impact. Return HTTP 503 at every public
   ingress while keeping health checks and restricted probes available. Stop
   mutations, claims, consumers, schedulers, retries, callbacks and read-triggered
   enrichment. Drain in-flight requests and writes, fence late writers and
   settle uncertain ownership. Preserve accepted jobs and durable queues.
   Prove the source is frozen independently of the HTTP gate. The command
   requires `lexical_backend_control` to remain on serving OpenSearch. Keep
   the backend transition and its job settlement out of this procedure.
4. Under the same freeze, finish the inventory and retain the result.

   ```bash
   uv run --offline --frozen python scripts/backfill-grep.py \
     --release-id "$RELEASE_ID" --mode handover --interval-seconds 0
   ```

   The command defaults to one worker. For a rehearsed zero-delay handover,
   add `--handover-workers N` (2 through 8). Budget one direct database
   connection per worker plus two for the operator lock and journal. Only
   consecutive documents in one namespace with current checks run together.
   When every document has a current check, handover visits open index
   pairs first to avoid evicting them before verification. For a pair
   recorded as closed, the first document runs alone to reopen the indexes.
   Every document still goes through admission and full readback. Repairs
   remain serial. The cursor advances in pass order up to the first
   failure. The command waits for outstanding checks before releasing its
   lock. Each handover starts at the first document. Use a separate release
   ID to preserve an online reconciliation checkpoint.

   Handover captures the source inventory at the start and reads back BM25 and
   grep for every active private document. It can repair stale selections and
   retire archived publications. Missing rows behind a current check stop the
   pass even when the index UUID still matches. Run `reconcile` to repair them,
   then repeat the full frozen check. Both frozen modes check physical index
   identities and reject source or backend changes and outstanding writers.
   Handover also requires a current check for every document. Use `--mode verify`
   to require unchanged receipts throughout and to disallow repairs.

   After rollback, reconciliation retires abandoned grep writes only once
   their settlement deadlines pass and the namespace has no live writer.
   If the command still reports pending work, check ownership and deadlines
   under the freeze before repeating it.
   Require exit 0, `handover-complete` or `verify-complete`, full frozen coverage and
   zero unresolved writers or stale bindings. A late write invalidates the result.
   Repeat the command under a proven freeze or abort while the rollback reserve
   remains.
5. Stop the operator command. Deploy the new API and workers together behind
   the gate with consumers paused. Confirm every old instance has stopped.
   Check cluster and index UUIDs, shards and mapping versions. Probe BM25,
   grep document counts, folded snippets, subtrees, type filters, zero hits,
   replaced text, archives, access control and citations using known answers
   without enrichment. Keep traffic gated on any gap.
6. Restore the recorded routing. Verify external responses and resume only
   new-version consumers, retries and schedulers. Track the queue to recovery,
   confirm one fresh paired publication and enrichment, and check alerts,
   billing and completion notices. Resume normal superseded-build cleanup.

### Roll back on the latest committed data

1. Return 503, stop and drain both versions, pause every writer and cleanup
   process including grep maintenance, and fence late work. Preserve the
   queue. Resolve publication outcomes from committed PostgreSQL and BM25
   evidence. Isolate incomplete candidates and retain retryable accepted work.
   Verify old recovery tasks cannot reactivate superseded attempts.
2. Redeploy the recorded previous API and worker task definitions directly
   through the reviewed ECS deployment path with migrations skipped. Keep
   the expanded schema, latest PostgreSQL data, BM25 indexes and grep indexes
   in place. The ordinary `.github/workflows/build-images.yml` release runs
   migrations. Avoid that workflow, schema downgrade, pointer rewind,
   snapshot restore and grep rebuild for application rollback.
3. While gated, probe previous-version BM25 and SQL grep on the latest
   uploads, replacements and enrichments. Verify archives, permissions,
   citations, job state and queue compatibility. A grep outage alone can
   coexist with a healthy previous release. Hold traffic and deletion if
   PostgreSQL or BM25 integrity is uncertain.
4. Restore routing and previous-version consumers. Verify a fresh publication,
   retries, charges and one completion notice. Record elapsed times and
   evidence. Before upgrading again, treat grep as stale and repeat the prebuild
   and the frozen handover with a new release ID.

## Two-release backend transition rehearsal and cutover

Release 1 keeps PostgreSQL primary, deploys compatible API and worker artifacts,
drains old ECS tasks, and performs bounded native shadow backfill and verification.
Release 2 executes the source-owned gate/settle/backfill/verify/resume sequence
under the original traffic disruption clock. After a resume that selects
OpenSearch, the bridge runs `seed-manifests` in batches until no namespace is
left, before smoke tests and reopening. Resume retires every manifest; seeding
writes only each namespace's current build list, so eligible reads use
manifests from the first request instead of after each namespace's next
publication. The existing compatible PostgreSQL
rollback uses its own reviewed task definitions and source coverage verification.
It preserves additive schema, parsed results, charges and logical events.

Application roles on the shared node are maintained by hand, so check them
against the rendered roles before Release 2 and after any role change. Save the
security API's `GET /_plugins/_security/api/roles` response with the admin
certificate, then run
`manage.py application-roles --roles <saved-response> --index-prefix <prefix> --role-prefix <knowhere_prod_|knowhere_>`.
It lists every rendered action that a live API or worker role does not grant
and exits 1 until none are missing. Both roles write: the API publishes builds
when it retries indexing and writes a manifest when it archives a document, and
the worker's build cleanup scrolls, bulk-deletes, refreshes and clears its
scroll. A missing action shows up only as HTTP 403 on that path, for example
retrieval returning 503 or retired builds that are never collected. A missing
`indices:data/read/scroll/clear` is quieter: OpenSearch logs the denial and
keeps each cleanup's scroll open for its 5-minute keep-alive. Once 500 scrolls
are open on the node (`search.max_open_scroll_context`), every later delete is
rejected and the worker request times out.

A missing shard-level refresh is quiet too. `indices:admin/refresh` alone lets
the delete succeed, but OpenSearch denies `indices:admin/refresh[s]` and logs it
on the node. The deleted records then stay countable for about a second, so the
worker logs "Native rewrite after retirement deferred" and retries about two
minutes later. Grant `indices:admin/refresh*`.

Use the shared capacity checks in [Check access and capacity](#check-access-and-capacity)
before raising any open index limit.

The shared node (16 GiB heap, remote store) was measured with synthetic indexes
of about 100 units each:

- Old generation stayed at 0.27 GiB from 186 to 786 open shards, and searches on
  open indexes stayed near 12 ms at p95. Heap is not the limit at these counts.
- One cold open takes 0.9–1.1 s until the index is searchable. Concurrent opens
  queue on the cluster manager at about 0.4 s each while CPU stays below 25%:
  10 at once took up to 4 s, 20 up to 8 s and 50 up to 20 s. Searches on
  already open indexes were unaffected.
- Each lifecycle operation waits at most 5 s (`_WAIT_SECONDS` in
  `coordination.py`), so a burst of more than about 12 cold opens fails the
  later ones as retryable and journals those rows as uncertain. A higher open
  limit keeps more namespaces warm and makes such bursts rarer. Closing an
  emptied namespace runs in the background and waits up to 10 s
  (`_EMPTY_CLOSE_SECONDS`).

Use `launch-issuer.py --kind operator` with the `release` child command shown
by `native_operator.py --help`. Review separate plans for `phase:"prepare"`,
`"forward"` and `"rollback"`. Each plan binds `account_id`, exact source hash,
transition script SHA, existing gate rule ARN, conditions SHA, original forward
actions and a known fixed 503 response. The tool checks the actual route
closure using the reviewed public probe path before any source transition. Each
deployment record binds an existing ECS cluster/service, role (`api` or
`worker`), container, expected prior and target task-definition ARNs, immutable
image digest and reviewed task environment. Register and review the existing
task definitions via the repository's approved ECS release process first.
Ordinary releases render the backend recorded in `lexical_backend_control` and
stop while it is gated, so render the forward target with
`KNOWHERE_LEXICAL_BACKEND=opensearch` and `--opensearch` explicitly.
After the switch, ordinary releases render OpenSearch on their own.

Bind private/public HTTPS origins and smoke lists. Each list needs actual phase
and retrieval/citation evidence cases. Read-only smoke runs behind the closed
gate after matching runtime and SQL selection, then again through the customer
route after reopening. The tool verifies the gate's current ownership before
restoring its original action. An unknown cloud/native action preserves the
journal and prevents an opposite action. A known failure allows an explicit
compatible rollback with the original operation, gate, first impact and exact
`forward_plan_sha256`. Use the reviewed `maximum_workflow_seconds`,
`maximum_step_seconds`, batch bounds and positive margins.

The release qualification plan references each actual private receipt by
`path` and raw `sha256`. The restoration receipt binds actual first customer
impact, full current-published coverage and canonical API smoke; include
detection, manual response and failed preceding attempts. The production
abort point is `T0 + 2 hours - measured restoration - explicit margin`.
A first isolated staging rehearsal can use `rehearsal:true` and a provisional
budget with an actual reviewed `staging-rehearsal-isolation` receipt. The forward
stage deliberately retains the closed gate for explicit compatible rollback,
preserving T0. Its measured outcome still needs review before becoming a
production restoration receipt.

`release.py` remains available for individual reviewed steps under
`launch-issuer.py --kind release-step`. It never manages customer traffic. The
actual rule, task definitions, credentials, security scopes and approval must
be supplied for the target environment; no development test changes them.

## Development validation

```bash
uv run --offline --frozen python -m pytest -q deploy/opensearch/tests \
  scripts/probes/tests/test_opensearch_client_security.py
uv run --offline --frozen ruff check deploy/opensearch/*.py \
  packages/shared-python/shared/services/retrieval/lexical/clientconfig.py
uv run --offline --frozen pyright deploy/opensearch/*.py \
  packages/shared-python/shared/services/retrieval/lexical/clientconfig.py
```

Official source pointers and the verified 3.9.0 source commit are recorded in
`official-sources.json`. The tests use pure decisions or injected HTTP transports;
they do not prove AWS permissions/encryption recovery, live TLS authorization,
snapshot independence at production size, alert delivery, RTO or a release window.
