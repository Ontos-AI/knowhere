"""Read container CPU counters without an agent or network call."""

from dataclasses import dataclass
from pathlib import Path
from time import monotonic

_CGROUP_ROOT = Path("/sys/fs/cgroup")


@dataclass(frozen=True)
class WorkerCpuSample:
    sampled_at: float
    used_seconds: float
    throttled_periods: int
    throttled_seconds: float
    capacity_cores: float | None

    @classmethod
    def read(cls, root: Path = _CGROUP_ROOT) -> "WorkerCpuSample | None":
        try:
            return cls._read_v2(root)
        except (OSError, ValueError, KeyError, ZeroDivisionError):
            pass
        for directory in ("cpu,cpuacct", "cpu"):
            try:
                return cls._read_v1(root, root / directory)
            except (OSError, ValueError, KeyError, ZeroDivisionError):
                continue
        return None

    @classmethod
    def _read_v2(cls, root: Path) -> "WorkerCpuSample":
        counters = _read_counters(root / "cpu.stat")
        quota, period = (root / "cpu.max").read_text().split()
        return cls(
            monotonic(),
            counters["usage_usec"] / 1_000_000,
            counters.get("nr_throttled", 0),
            counters.get("throttled_usec", 0) / 1_000_000,
            None if quota == "max" else int(quota) / int(period),
        )

    @classmethod
    def _read_v1(cls, root: Path, cpu: Path) -> "WorkerCpuSample":
        counters = _read_counters(cpu / "cpu.stat")
        usage = cpu / "cpuacct.usage"
        if not usage.exists():
            usage = root / "cpuacct" / "cpuacct.usage"
        quota = int((cpu / "cpu.cfs_quota_us").read_text())
        period = int((cpu / "cpu.cfs_period_us").read_text())
        return cls(
            monotonic(),
            int(usage.read_text()) / 1_000_000_000,
            counters["nr_throttled"],
            counters["throttled_time"] / 1_000_000_000,
            quota / period if quota > 0 else None,
        )

    def since(
        self, previous: "WorkerCpuSample", task_capacity: float | None
    ) -> dict[str, float | int]:
        elapsed = self.sampled_at - previous.sampled_at
        used = self.used_seconds - previous.used_seconds
        throttled = self.throttled_periods - previous.throttled_periods
        throttled_seconds = self.throttled_seconds - previous.throttled_seconds
        if elapsed <= 0 or min(used, throttled, throttled_seconds) < 0:
            return {}
        cores = used / elapsed
        observations: dict[str, float | int] = {
            "cpu_sample_seconds": round(elapsed, 3),
            "cpu_cores_used": round(cores, 3),
            "cpu_throttled_periods": throttled,
            "cpu_throttled_ms": round(throttled_seconds * 1_000),
        }
        capacity = self.capacity_cores or task_capacity
        if capacity:
            observations["cpu_capacity_cores"] = capacity
            observations["cpu_utilization_percent"] = round(cores / capacity * 100, 1)
        return observations


def _read_counters(path: Path) -> dict[str, int]:
    return {
        name: int(value)
        for name, value in (line.split() for line in path.read_text().splitlines())
    }
