"""The live network: keeps running and follows slices/deployed.json.

deployed.json is the desired state. Every few seconds this process reconciles
the real network to it: OVS queues, controller rules (through the controller's
REST API) and traffic. So when the agent deploys a slice, it shows up here
within seconds, and removing it from the file removes it from the network.

Every deployed slice carries continuous traffic, and a best-effort UDP flood
runs the whole time, so the table shows each slice holding its target under load.

    make live          # Ctrl+C to stop
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import httpx
from rich.console import Group
from rich.live import Live
from rich.table import Table

from slicing.config import LINK_MBPS, WIRE_OVERHEAD, offered_load_mbps, traffic_command
from slicing.spec import SliceFile, SliceSpec
from slicing.verify import COMPETITOR, clean_network, qos_command, start_controller

ROOT = Path(__file__).resolve().parents[1]
DEPLOYED_FILE = ROOT / "slices" / "deployed.json"
STATUS_FILE = ROOT / "runs" / "live-status.json"  # current state, for tools and dashboards

LIVE_PREFIX = ""  # live nodes are s1, h1, ...; the test copy uses ts1, th1, ...
OF_PORT = 6653
WSAPI_PORT = 8080
API = f"http://127.0.0.1:{WSAPI_PORT}"
RYU_LOG = Path("/tmp/live-ryu.log")
TICK_S = 2
SMOOTHING = 3  # rate shown = average of the last N ticks
TRAFFIC_BASE_PORT = 5200  # + queue id
FLOOD_PORT = 5300
PACED_TOLERANCE = 0.95  # rates are estimated from wire bytes; allow a little error


# ------------------------------------------------------------------ pure parts


def parse_queue_stats(text: str) -> dict[int, int]:
    """Bytes sent per queue, from `ovs-ofctl -O OpenFlow13 queue-stats`."""
    return {int(q): int(b) for q, b in re.findall(r"queue (\d+): bytes=(\d+)", text)}


def plan(
    desired: dict[str, SliceSpec], applied: dict[str, SliceSpec]
) -> tuple[list[SliceSpec], list[str]]:
    """Slices to install and names to remove; a changed slice is removed and re-added."""
    to_remove = [name for name, s in applied.items() if desired.get(name) != s]
    to_add = [s for name, s in desired.items() if applied.get(name) != s]
    return to_add, to_remove


def bandwidth_ok(spec: SliceSpec, rate_mbps: float) -> bool:
    """A greedy slice must get its guarantee; a paced slice must get what it sends.

    A slice sending 8 Mbit/s with a 10 Mbit/s guarantee is fine at 8: the
    guarantee is capacity it can use, not traffic it must produce.
    """
    needed = spec.min_bandwidth_mbps
    if (offered := offered_load_mbps(spec)) is not None:
        needed = min(needed, offered * PACED_TOLERANCE)
    return rate_mbps >= needed


def parse_rtt(line: str) -> float | None:
    """RTT in ms from one `ping -O` line; a missed reply is infinite."""
    if m := re.search(r"time=([\d.]+) ms", line):
        return float(m.group(1))
    if "no answer yet" in line:
        return float("inf")
    return None


# ----------------------------------------------------------------- traffic


class SliceTraffic:
    """Continuous TCP traffic through one slice, plus pings if it has a latency target."""

    def __init__(self, hosts: dict, spec: SliceSpec):
        src, dst = hosts[str(spec.src_ip)], hosts[str(spec.dst_ip)]
        port = str(TRAFFIC_BASE_PORT + spec.queue_id)
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        self.procs = [dst.popen(["iperf3", "-s", "-p", port], **quiet)]
        time.sleep(0.3)
        cmd = traffic_command(spec, dst.IP(), int(port)) + ["-t", "0"]  # runs until stopped
        self.procs.append(src.popen(cmd, **quiet))
        self.rtts: deque[float] = deque(maxlen=20)
        if spec.max_latency_ms is not None:
            ping = src.popen(["ping", "-O", "-i", "0.5", dst.IP()], text=True)
            self.procs.append(ping)
            threading.Thread(target=self._read_pings, args=(ping,), daemon=True).start()

    def _read_pings(self, ping) -> None:
        for line in ping.stdout:
            if (rtt := parse_rtt(line)) is not None:
                self.rtts.append(rtt)

    def latency_p95(self) -> float | None:
        if not self.rtts:
            return None
        ordered = sorted(self.rtts)
        return ordered[max(0, round(0.95 * len(ordered)) - 1)]

    def stop(self) -> None:
        for p in self.procs:
            p.kill()


# ------------------------------------------------------------------ network


class LiveNetwork:
    def __init__(self):
        from mininet.log import setLogLevel
        from mininet.net import Mininet
        from mininet.node import RemoteController

        from network.topologies import Dumbbell, bottleneck_port

        setLogLevel("warning")
        clean_network(LIVE_PREFIX, OF_PORT)
        self.controller = start_controller(None, OF_PORT, WSAPI_PORT, RYU_LOG)
        self.net = Mininet(topo=Dumbbell(prefix=LIVE_PREFIX), controller=None)
        self.net.addController("c0", controller=RemoteController, ip="127.0.0.1", port=OF_PORT)
        self.net.start()
        self.net.waitConnected(timeout=10)
        self.net.pingAll(timeout=1)  # warm up L2 learning
        self.port = bottleneck_port(LIVE_PREFIX)
        self.hosts = {h.IP(): h for h in self.net.hosts}

        self.applied = SliceFile(slices=[])
        self.traffic: dict[str, SliceTraffic] = {}
        self.events: deque[str] = deque(maxlen=6)
        self.samples: dict[int, deque[float]] = {}
        self.last_bytes: dict[int, int] = {}
        self.last_time = time.time()

        self.apply_queues()
        self.flood = self._start_flood()
        self.event(f"live network up: link {LINK_MBPS:g} Mbit/s, best-effort flood running")

    def _start_flood(self) -> list:
        src, dst = (self.hosts[ip] for ip in COMPETITOR)
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        server = dst.popen(["iperf3", "-s", "-p", str(FLOOD_PORT)], **quiet)
        time.sleep(0.3)
        rate = f"{2 * LINK_MBPS:g}M"
        client = src.popen(
            ["iperf3", "-c", dst.IP(), "-p", str(FLOOD_PORT), "-u", "-b", rate, "-t", "0"],
            **quiet,
        )
        return [server, client]

    def event(self, text: str) -> None:
        self.events.append(f"{datetime.now():%H:%M:%S}  {text}")

    def apply_queues(self, desired: SliceFile | None = None) -> None:
        desired = desired or self.applied
        cmd = qos_command(self.port, desired.slices, desired.queues)
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)

    # ---------------------------------------------------------------- reconcile

    def reconcile(self) -> None:
        try:
            desired = (
                SliceFile.model_validate_json(DEPLOYED_FILE.read_text())
                if DEPLOYED_FILE.exists()
                else SliceFile(slices=[])
            )
        except ValueError as e:
            self.event(f"[red]ignoring invalid {DEPLOYED_FILE.name}: {e}[/]")
            return
        if desired == self.applied:
            return

        want = {s.name: s for s in desired.slices}
        have = {s.name: s for s in self.applied.slices}
        to_add, to_remove = plan(want, have)

        for name in to_remove:
            httpx.delete(f"{API}/slices/{name}", timeout=5)
            self.traffic.pop(name).stop()
            if name not in want:
                self.event(f"[yellow]removed[/] {name}")
        self.apply_queues(desired)  # queues first, so new rules point at existing queues
        for s in to_add:
            body = {"name": s.name, "src_ip": str(s.src_ip), "dst_ip": str(s.dst_ip)}
            httpx.post(f"{API}/slices", json={**body, "queue_id": s.queue_id}, timeout=5)
            self.traffic[s.name] = SliceTraffic(self.hosts, s)
            self.event(f"[green]applied[/] {s.name} (queue {s.queue_id})")
        if desired.queues != self.applied.queues and not to_add and not to_remove:
            self.event("queue rates updated")
        self.applied = desired

    # ------------------------------------------------------------------ measure

    def sample(self) -> None:
        out = subprocess.run(
            ["ovs-ofctl", "-O", "OpenFlow13", "queue-stats", self.port.split("-")[0], "3"],
            capture_output=True,
            text=True,
        ).stdout
        now = time.time()
        elapsed = now - self.last_time
        for queue, total in parse_queue_stats(out).items():
            delta = total - self.last_bytes.get(queue, total)
            self.last_bytes[queue] = total
            if delta < 0:  # queue was rebuilt, counters restarted
                continue
            wire_mbps = delta * 8 / elapsed / 1e6
            self.samples.setdefault(queue, deque(maxlen=SMOOTHING)).append(wire_mbps)
        self.last_time = now

    def data_mbps(self, queue: int) -> float | None:
        """Smoothed data rate of a queue (wire rate minus header overhead)."""
        if not self.samples.get(queue):
            return None
        return sum(self.samples[queue]) / len(self.samples[queue]) / WIRE_OVERHEAD

    # ------------------------------------------------------------------ display

    def status(self) -> list[dict]:
        """Current state of every slice; shown in the table and written to STATUS_FILE."""
        rows = []
        for s in self.applied.slices:
            rate = self.data_mbps(s.queue_id)
            p95 = None
            ok = rate is not None and bandwidth_ok(s, rate)
            if s.max_latency_ms is not None:
                p95 = self.traffic[s.name].latency_p95()
                ok = ok and p95 is not None and p95 <= s.max_latency_ms
            rows.append({"spec": s, "rate_mbps": rate, "latency_p95_ms": p95, "ok": ok})
        return rows

    def write_status(self) -> None:
        rows = [
            {
                "name": r["spec"].name,
                "min_bandwidth_mbps": r["spec"].min_bandwidth_mbps,
                "max_latency_ms": r["spec"].max_latency_ms,
                "offered_mbps": offered_load_mbps(r["spec"]),
                "rate_mbps": r["rate_mbps"],
                "latency_p95_ms": r["latency_p95_ms"],
                "ok": r["ok"],
            }
            for r in self.status()
        ]
        STATUS_FILE.parent.mkdir(exist_ok=True)
        body = {"time": time.time(), "best_effort_mbps": self.data_mbps(0), "slices": rows}
        STATUS_FILE.write_text(json.dumps(body, indent=2) + "\n")

    def render(self) -> Group:
        table = Table(title=f"Live network · link {LINK_MBPS:g} Mbit/s · {DEPLOYED_FILE.name}")
        for col in ("slice", "path", "guaranteed", "now", "latency p95", "status"):
            table.add_column(col)
        for row in self.status():
            s, rate, p95 = row["spec"], row["rate_mbps"], row["latency_p95_ms"]
            target = f">= {s.min_bandwidth_mbps:g}"
            if s.max_bandwidth_mbps:
                target += f", <= {s.max_bandwidth_mbps:g}"
            now = "…" if rate is None else f"{rate:.1f} Mbit/s"
            if rate is not None and (offered := offered_load_mbps(s)) is not None:
                now = f"{rate:.1f} of {offered:g} sent"  # paced: delivers what it sends
            latency = "-"
            if s.max_latency_ms is not None:
                latency = "…" if p95 is None else f"{p95:.1f} ms (<= {s.max_latency_ms:g})"
            table.add_row(
                s.name,
                f"{s.src_ip} -> {s.dst_ip}",
                f"{target} Mbit/s",
                now,
                latency,
                "[green]OK[/]" if row["ok"] else "[red]BELOW TARGET[/]",
            )
        best_effort = self.data_mbps(0)
        table.add_row(
            "[dim]best effort[/]",
            f"[dim]{COMPETITOR[0]} -> {COMPETITOR[1]}[/]",
            "[dim]none[/]",
            "…" if best_effort is None else f"[dim]{best_effort:.1f} Mbit/s[/]",
            "-",
            "[dim]leftover[/]",
        )
        return Group(table, *self.events)

    def stop(self) -> None:
        for t in self.traffic.values():
            t.stop()
        for p in self.flood:
            p.kill()
        self.net.stop()
        self.controller.terminate()


def main() -> int:
    if os.geteuid() != 0:
        sys.exit("needs root (Mininet): use `make live`")
    live = LiveNetwork()
    try:
        with Live(live.render(), refresh_per_second=1) as screen:
            while True:
                live.reconcile()
                time.sleep(TICK_S)
                live.sample()
                live.write_status()
                screen.update(live.render())
    except KeyboardInterrupt:
        pass
    finally:
        live.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
