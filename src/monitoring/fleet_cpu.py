"""Linux-only extension embedded in the fleet sampler's existing SSH stream."""

from pathlib import Path


FIELDS = (
    "cpu_pressure_available",
    "cpu_pressure_some_avg10_percent",
    "cpu_pressure_some_seconds_total",
    "schedstat_available",
    "schedstat_wait_seconds_total",
    "schedstat_timeslices_total",
    "schedstat_wait_seconds_per_second",
    "schedstat_wait_per_slice_milliseconds",
)


def pressure(text):
    fields = next(line for line in text.splitlines() if line.startswith("some "))
    values = dict(field.split("=", 1) for field in fields.split()[1:])
    avg = float(values["avg10"])
    total = int(values["total"])
    if not 0 <= avg <= 100 or total < 0:
        raise ValueError("Invalid CPU pressure")
    return avg, total / 1_000_000


def scheduler(text):
    lines = text.splitlines()
    if not lines or lines[0].split() not in (["version", "15"], ["version", "16"], ["version", "17"]):
        raise ValueError("Unsupported schedstat")
    counters = {}
    for line in lines[1:]:
        fields = line.split()
        if not fields or not fields[0].startswith("cpu"):
            continue
        cpu = int(fields[0][3:])
        # The final two CPU fields are total runnable wait (ns) and timeslices.
        if cpu in counters or len(fields) != 10:
            raise ValueError("Unexpected CPU row")
        wait, slices = map(int, fields[8:10])
        if min(cpu, wait, slices) < 0:
            raise ValueError("Negative counter")
        counters[cpu] = wait, slices
    if not counters:
        raise ValueError("Missing CPU rows")
    return counters


class CpuWait:
    def __init__(self):
        self.previous = None

    def sample(self, now, root=Path("/proc")):
        out = {"cpu_pressure_available": 0, "schedstat_available": 0}
        try:
            avg, total = pressure((root / "pressure/cpu").read_text())
            out.update(cpu_pressure_available=1, cpu_pressure_some_avg10_percent=avg,
                       cpu_pressure_some_seconds_total=total)
        except (OSError, ValueError, KeyError, StopIteration, OverflowError):
            pass

        previous, self.previous = self.previous, None
        try:
            cpus = scheduler((root / "schedstat").read_text())
            out.update(schedstat_wait_seconds_total=sum(w for w, _ in cpus.values()) / 1e9,
                       schedstat_timeslices_total=sum(n for _, n in cpus.values()),
                       schedstat_available=1)
            self.previous = now, cpus
            if not previous:
                return out
            stamp, old = previous
            interval = now - stamp
            if not 0 < interval < 45 or old.keys() != cpus.keys():
                return out
            waits = slices = 0
            for cpu, (w, n) in cpus.items():
                if w < old[cpu][0] or n < old[cpu][1]:
                    return out
                waits += w - old[cpu][0]
                slices += n - old[cpu][1]
            out["schedstat_wait_seconds_per_second"] = waits / 1e9 / interval
            if slices:
                out["schedstat_wait_per_slice_milliseconds"] = waits / 1e6 / slices
        except (OSError, ValueError, OverflowError):
            self.previous = None
        return out
