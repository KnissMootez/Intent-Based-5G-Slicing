"""The live network: keeps running and follows slices/deployed.json.

deployed.json is the desired state. Every few seconds this process reconciles
the real network to it: OVS queues, controller rules (through the controller's
REST API) and traffic. So when the agent deploys a slice, it shows up here
within seconds, and removing it from the file removes it from the network.

Every deployed slice carries continuous traffic, and a best-effort UDP flood
runs the whole time, so the table shows each slice holding its target under load.

    make live          # Ctrl+C to stop
    make monitoring    # Grafana on http://localhost:3000 (metrics: :8000/metrics)
"""

import json
import os
import re
import socket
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

from slicing import metrics
from slicing import topology as topo
from slicing.config import (
    FLOOD_FACTOR,
    LINK_MBPS,
    WIRE_OVERHEAD,
    offered_load_mbps,
    traffic_command,
)
from slicing.spec import SliceFile, SliceSpec
from slicing.verify import (
    FLOOD_BASE_PORT,
    clean_network,
    qos_commands,
    slice_path,
    start_controller,
    wait_for_port,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOYED_FILE = ROOT / "slices" / "deployed.json"
STATUS_FILE = ROOT / "runs" / "live-status.json"  # current state, for tools and dashboards

LIVE_PREFIX = ""  # live nodes are s1, h1, ...; the test copy uses ts1, th1, ...
OF_PORT = 6653
WSAPI_PORT = 8080
# Set in Docker Compose, where the controller is its own container; otherwise
# the live network starts its own controller on this machine
CONTROLLER_HOST = os.environ.get("CONTROLLER_HOST")
API = f"http://{CONTROLLER_HOST or '127.0.0.1'}:{WSAPI_PORT}"
RYU_LOG = Path("/tmp/live-ryu.log")
TICK_S = 2
SMOOTHING = 3  # rate shown = average of the last N ticks
WARMUP_S = 20  # a new slice is "starting" until its traffic and ping window have settled
TRAFFIC_BASE_PORT = 5200  # + queue id
LATENCY_WINDOW = 60  # pings in the live p95 (30 s at 2 per second)
PACED_TOLERANCE = 0.95  # rates are estimated from wire bytes; allow a little error


# ------------------------------------------------------------------ pure parts


def parse_queue_stats(text: str) -> dict[tuple[int, int], int]:
    """Bytes sent per (port, queue), from `ovs-ofctl -O OpenFlow13 queue-stats`."""
    pattern = r"port (\d+) queue (\d+): bytes=(\d+)"
    return {(int(p), int(q)): int(b) for p, q, b in re.findall(pattern, text)}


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
    """Continuous traffic through one slice (slicing.config traffic model), plus
    pings if it has a latency target. Restarts any part that stops."""

    QUIET = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}

    def __init__(self, hosts: dict, spec: SliceSpec):
        self.src, self.dst = hosts[str(spec.src_ip)], hosts[str(spec.dst_ip)]
        self.port = TRAFFIC_BASE_PORT + spec.queue_id
        self.client_cmd = traffic_command(spec, self.dst.IP(), self.port) + ["-t", "0"]
        self.server = self._start_server()
        time.sleep(0.3)
        self.client = self.src.popen(self.client_cmd, **self.QUIET)
        self.ping = None
        self.rtts: deque[float] = deque(maxlen=LATENCY_WINDOW)
        if spec.max_latency_ms is not None:
            self.ping = self.src.popen(["ping", "-O", "-i", "0.5", self.dst.IP()], text=True)
            threading.Thread(target=self._read_pings, args=(self.ping,), daemon=True).start()

    def _start_server(self):
        return self.dst.popen(["iperf3", "-s", "-p", str(self.port)], **self.QUIET)

    def ensure_running(self) -> bool:
        """Restart the sender (and receiver) if they stopped, e.g. when the sender
        started before the receiver was listening on a busy CPU. True if restarted."""
        if self.client.poll() is None:
            return False
        if self.server.poll() is not None:
            self.server = self._start_server()
            time.sleep(0.3)
        self.client = self.src.popen(self.client_cmd, **self.QUIET)
        return True

    @property
    def procs(self) -> list:
        return [p for p in (self.server, self.client, self.ping) if p is not None]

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

        from network.topologies import FileTopo

        setLogLevel("warning")
        clean_network(LIVE_PREFIX, OF_PORT)
        self.topology = topo.load()
        self.controller = None
        if CONTROLLER_HOST:
            wait_for_port(OF_PORT, RYU_LOG, host=CONTROLLER_HOST, timeout=60)
            controller_ip = socket.gethostbyname(CONTROLLER_HOST)
        else:
            self.controller = start_controller(None, OF_PORT, WSAPI_PORT, RYU_LOG)
            controller_ip = "127.0.0.1"
        self.net = Mininet(
            topo=FileTopo(topology=self.topology, prefix=LIVE_PREFIX), controller=None
        )
        self.net.addController("c0", controller=RemoteController, ip=controller_ip, port=OF_PORT)
        self.net.start()
        self.net.waitConnected(timeout=10)
        for cmd in self.topology.delay_commands(LIVE_PREFIX):
            subprocess.run(cmd, check=True)
        self.hosts = {h.IP(): h for h in self.net.hosts}

        self.applied = SliceFile(slices=[])
        self.traffic: dict[str, SliceTraffic] = {}
        self.events: deque[str] = deque(maxlen=6)
        self.samples: dict[tuple[int, int], deque[float]] = {}  # (port, queue) -> rates
        self.last_bytes: dict[tuple[int, int], int] = {}
        self.last_time = time.time()
        self.gone: list[str] = []  # removed since the last metrics update
        self.applied_at: dict[str, float] = {}

        metrics.serve(LINK_MBPS)
        self.apply_queues()
        self.flood = self._start_floods()
        paths = ", ".join(f"{p} {self.topology.rtt_ms(p):g} ms" for p in self.topology.paths)
        self.event(f"live network up: {LINK_MBPS:g} Mbit/s per path ({paths}), floods running")

    def _start_floods(self) -> list:
        """A best-effort UDP flood on every path, running until stopped."""
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        procs = []
        for i, flow in enumerate(self.topology.background):
            src = self.hosts[self.topology.ip(flow.src)]
            dst = self.hosts[self.topology.ip(flow.dst)]
            port = str(FLOOD_BASE_PORT + i)
            procs.append(dst.popen(["iperf3", "-s", "-p", port], **quiet))
            time.sleep(0.3)
            rate = f"{FLOOD_FACTOR * LINK_MBPS:g}M"
            cmd = ["iperf3", "-c", dst.IP(), "-p", port, "-u", "-b", rate, "-t", "0"]
            procs.append(src.popen(cmd, **quiet))
        return procs

    def uplink(self, path: str) -> int:
        return self.topology.uplink(path)

    def event(self, text: str) -> None:
        self.events.append(f"{datetime.now():%H:%M:%S}  {text}")

    def apply_queues(self, desired: SliceFile | None = None) -> None:
        desired = desired or self.applied
        for cmd in qos_commands(self.topology, desired.slices, desired.queues, LIVE_PREFIX):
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
                metrics.record_change(name, "removed")
                self.gone.append(name)
        self.apply_queues(desired)  # queues first, so new rules point at existing queues
        for s in to_add:
            body = {"name": s.name, "src_ip": str(s.src_ip), "dst_ip": str(s.dst_ip)}
            body |= {"queue_id": s.queue_id, "path": slice_path(s, self.topology)}
            body |= {"isolated": s.isolated}
            httpx.post(f"{API}/slices", json=body, timeout=5)
            self.traffic[s.name] = SliceTraffic(self.hosts, s)
            path = slice_path(s, self.topology)
            self.event(f"[green]applied[/] {s.name} (queue {s.queue_id}, {path} path)")
            metrics.record_change(s.name, "applied")
            self.applied_at[s.name] = time.time()
        if desired.queues != self.applied.queues and not to_add and not to_remove:
            self.event("queue rates updated")
        self.applied = desired

    # ------------------------------------------------------------------ measure

    def keep_traffic_running(self) -> None:
        for name, traffic in self.traffic.items():
            if traffic.ensure_running():
                self.event(f"[yellow]restarted traffic[/] for {name}")

    def sample(self) -> None:
        ingress = f"{LIVE_PREFIX}{self.topology.ingress}"
        out = subprocess.run(
            ["ovs-ofctl", "-O", "OpenFlow13", "queue-stats", ingress],
            capture_output=True,
            text=True,
        ).stdout
        now = time.time()
        elapsed = now - self.last_time
        for key, total in parse_queue_stats(out).items():
            delta = total - self.last_bytes.get(key, total)
            self.last_bytes[key] = total
            if delta < 0:  # queue was rebuilt, counters restarted
                continue
            wire_mbps = delta * 8 / elapsed / 1e6
            self.samples.setdefault(key, deque(maxlen=SMOOTHING)).append(wire_mbps)
        self.last_time = now

    def data_mbps(self, path: str, queue: int) -> float | None:
        """Smoothed data rate of a queue on a path's uplink (wire rate minus headers)."""
        rates = self.samples.get((self.uplink(path), queue))
        if not rates:
            return None
        return sum(rates) / len(rates) / WIRE_OVERHEAD

    def best_effort(self) -> dict[str, float | None]:
        return {path: self.data_mbps(path, 0) for path in self.topology.paths}

    # ------------------------------------------------------------------ display

    def status(self) -> list[dict]:
        """Current state of every slice; shown in the table and written to STATUS_FILE."""
        rows = []
        for s in self.applied.slices:
            rate = self.data_mbps(slice_path(s, self.topology), s.queue_id)
            p95 = None
            ok = rate is not None and bandwidth_ok(s, rate)
            if s.max_latency_ms is not None:
                p95 = self.traffic[s.name].latency_p95()
                ok = ok and p95 is not None and p95 <= s.max_latency_ms
            starting = time.time() - self.applied_at.get(s.name, 0) < WARMUP_S
            rows.append(
                {
                    "path": slice_path(s, self.topology),
                    "spec": s,
                    "rate_mbps": rate,
                    "latency_p95_ms": p95,
                    "ok": ok,
                    "starting": starting,
                }
            )
        return rows

    def write_status(self) -> None:
        """Publish the current state: JSON file and Prometheus metrics."""
        status = self.status()
        metrics.update(status, self.best_effort(), self.gone)
        self.gone = []
        rows = [
            {
                "name": r["spec"].name,
                "path": slice_path(r["spec"], self.topology),
                "min_bandwidth_mbps": r["spec"].min_bandwidth_mbps,
                "max_latency_ms": r["spec"].max_latency_ms,
                "offered_mbps": offered_load_mbps(r["spec"]),
                "rate_mbps": r["rate_mbps"],
                "latency_p95_ms": r["latency_p95_ms"],
                "ok": r["ok"],
                "starting": r["starting"],  # applied < WARMUP_S ago: numbers not settled yet
            }
            for r in status
        ]
        STATUS_FILE.parent.mkdir(exist_ok=True)
        body = {"time": time.time(), "best_effort_mbps": self.best_effort(), "slices": rows}
        STATUS_FILE.write_text(json.dumps(body, indent=2) + "\n")

    def render(self) -> Group:
        table = Table(title=f"Live network · {LINK_MBPS:g} Mbit/s per path · {DEPLOYED_FILE.name}")
        for col in ("slice", "hosts", "path", "guaranteed", "now", "latency p95", "status"):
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
                slice_path(s, self.topology),
                f"{target} Mbit/s",
                now,
                latency,
                "[cyan]STARTING[/]"
                if row["starting"]
                else ("[green]OK[/]" if row["ok"] else "[red]BELOW TARGET[/]"),
            )
        for flow in self.topology.background:
            rate = self.data_mbps(flow.path, 0)
            table.add_row(
                "[dim]best effort[/]",
                f"[dim]{self.topology.ip(flow.src)} -> {self.topology.ip(flow.dst)}[/]",
                f"[dim]{flow.path}[/]",
                "[dim]none[/]",
                "…" if rate is None else f"[dim]{rate:.1f} Mbit/s[/]",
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
        if self.controller:
            self.controller.terminate()


def main() -> int:
    if os.geteuid() != 0:
        sys.exit("needs root (Mininet): use `make live`")
    live = LiveNetwork()
    try:
        with Live(live.render(), refresh_per_second=1) as screen:
            while True:
                live.reconcile()
                live.keep_traffic_running()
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
