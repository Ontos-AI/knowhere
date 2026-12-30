"""Build or verify private grep records against committed PostgreSQL and BM25 data.

Run prebuild while the previous release serves traffic, and repeat it to pick up
later changes. It records every document it has read back. After draining writers,
run handover under a write freeze. It repairs stale selections and verifies all
documents, including unchanged ones. Verify performs the same full read without
repairs. Use a direct PostgreSQL connection for the session lock. A completed
command never proves the external freeze, routing or rollback readiness.
"""

import argparse
import json
import sys
from time import monotonic


def run() -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-id", required=True, help="Durable checkpoint identifier (up to 36 characters)")
    parser.add_argument("--mode", required=True, choices=("prebuild", "reconcile", "verify", "handover"),
                        help="Build changed documents, reread and repair all, verify all, or finish under a freeze")
    parser.add_argument("--limit", type=int, help="Pause a prebuild or reconcile pass after this many documents")
    parser.add_argument("--interval-seconds", type=float, default=0.1,
                        help="Delay between documents to reduce load on the shared cluster")
    parser.add_argument("--handover-workers", type=int, default=1,
                        help="Check up to 8 unchanged documents concurrently in a zero-delay handover (default 1)")
    options: argparse.Namespace = parser.parse_args()
    started: float = monotonic()
    summary: dict[str, object] = {"release_id": options.release_id, "mode": options.mode}
    try:
        from shared.services.retrieval.lexical.grepbackfill import GrepBackfill
        from shared.models.database.grepcheckpoint import GrepReleaseCheckpoint

        checkpoint: GrepReleaseCheckpoint = GrepBackfill().run(
            releaseId=options.release_id, mode=options.mode, limit=options.limit,
            intervalSeconds=options.interval_seconds, handoverWorkers=options.handover_workers,
        )
        summary.update(state=checkpoint.state, cursor=checkpoint.cursor, checked=checkpoint.checkedCount,
                       changed=checkpoint.writtenCount, elapsed_seconds=round(monotonic() - started, 3))
        print(json.dumps(summary))
        return 0 if checkpoint.state.endswith("-complete") else 2
    except Exception as error:
        summary.update(state="blocked", error_type=type(error).__name__,
                       elapsed_seconds=round(monotonic() - started, 3))
        print(json.dumps(summary), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
