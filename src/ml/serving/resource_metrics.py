from pathlib import Path

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily


class ContainerResources:
    def __init__(self, revision, root=Path("/sys/fs/cgroup"), membership=Path("/proc/self/cgroup")):
        self.revision = revision
        self.root = root
        self.membership = membership

    def usage(self):
        groups = {}
        for line in self.membership.read_text().splitlines():
            _, controllers, path = line.split(":", 2)
            relative = Path(path.lstrip("/"))
            if ".." in relative.parts:
                raise ValueError("Unexpected cgroup path")
            for controller in controllers.split(","):
                groups[controller] = relative

        if "" in groups:
            directory = self.root / groups[""]
            usage = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
            quota, period = map(int, (directory / "cpu.max").read_text().split())
            cpu_seconds = int(usage["usage_usec"]) / 1_000_000
            memory_bytes = int((directory / "memory.current").read_text())
            memory_limit = int((directory / "memory.max").read_text())
        else:
            cpu = next((self.root / mount / groups["cpu"]
                        for mount in ("cpu,cpuacct", "cpuacct,cpu", "cpu")
                        if (self.root / mount / groups["cpu"] / "cpu.cfs_quota_us").is_file()), None)
            if cpu is None:
                raise ValueError("CPU controller unavailable")
            accounting = cpu if (cpu / "cpuacct.usage").is_file() else self.root / "cpuacct" / groups["cpuacct"]
            memory = self.root / "memory" / groups["memory"]
            cpu_seconds = int((accounting / "cpuacct.usage").read_text()) / 1_000_000_000
            quota = int((cpu / "cpu.cfs_quota_us").read_text())
            period = int((cpu / "cpu.cfs_period_us").read_text())
            memory_bytes = int((memory / "memory.usage_in_bytes").read_text())
            memory_limit = int((memory / "memory.limit_in_bytes").read_text())
        if min(quota, period, memory_limit) <= 0 or memory_limit >= 2**60:
            raise ValueError("Container resource limits unavailable")
        return cpu_seconds, quota / period, memory_bytes / memory_limit

    def collect(self):
        try:
            cpu_seconds, cpu_limit, memory_ratio = self.usage()
        except (OSError, KeyError, ValueError):
            return
        labels = ["replica_set"]
        metrics = (
            (CounterMetricFamily("voc_model_container_cpu_seconds", "Container CPU time in seconds", labels=labels),
             cpu_seconds),
            (GaugeMetricFamily("voc_model_container_cpu_limit_cores", "Container CPU limit in cores", labels=labels),
             cpu_limit),
            (GaugeMetricFamily("voc_model_container_memory_ratio", "Container memory usage divided by its limit",
                               labels=labels), memory_ratio),
        )
        for metric, value in metrics:
            metric.add_metric([self.revision], value)
            yield metric
