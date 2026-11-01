"""Verify slice specs by measurement.

Builds a throwaway test copy of the network in network/topology.yaml (nodes
ts1, th1, ..., controller on ports 6654/8081, so the live network is never
touched), starts the slicing controller with the slices, adds the link delays,
configures the OVS queues on every path, then measures every slice while
best-effort UDP floods saturate every path, in two phases:
  1. latency: ping each slice (p95 RTT, a lost ping counts as infinitely late)
  2. bandwidth: iperf3 on every slice at the same time
Separate phases, so a slice's own bulk test does not delay its pings. Before both,
every host pings every other host: isolated slices must be unreachable from outside,
everything else must be reachable.
Exit code 0 only if every slice meets every target.

    make verify SLICES=slices/stage1.json
"""

import argparse
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.table import Table

from slicing import topology as topo
from slicing.config import (
    FLOOD_FACTOR,
    LATENCY_WINDOW_FACTOR,
    LINK_MBPS,
    default_queue,
    traffic_command,
)
from slicing.spec import QueueConfig, SliceSpec, load_slice_file

ROOT = Path(__file__).resolve().parents[1]

# The verifier builds a throwaway test copy of the network: its own node names
# and controller ports, so it never touches the live network (6653 / 8080)
TWIN_PREFIX = "t"
OF_PORT = 6654
WSAPI_PORT = 8081
FLOOD_BASE_PORT = 5300  # one best-effort flood per path (topology "background")
SLICE_BASE_PORT = 5201
LOAD_BASE_PORT = 5401  # operating traffic during the latency phase
PING_INTERVAL_S = 0.2

# Busy-machine guard. Before measuring, each slice's path is pinged while the test
# copy is idle. On a quiet machine an idle path answers within ~0.3 ms of its own
# delay; more jitter than this means other programs are competing for the CPU, and
# every latency result would be noise (see NOTES.md: p95 2.2 ms quiet vs 12-19 ms busy).
CALM_PINGS = 30
CALM_MAX_JITTER_MS = 3.0


class MachineBusy(RuntimeError):
    """The machine is too busy for trustworthy measurements; nothing was measured."""


CAP_TOLERANCE = 1.05  # measurement noise allowed above a bandwidth cap
RYU_LOG = Path("/tmp/verify-ryu.log")

console = Console()


@dataclass
class Result:
    spec: SliceSpec
    measured_mbps: float
    latency_ms: float | None = None  # p95 RTT, only measured if the spec has a target
    isolation_leaks: list[str] = field(default_factory=list)  # "src -> dst" that got through

    @property
    def bandwidth_ok(self) -> bool:
        cap = self.spec.max_bandwidth_mbps
        under_cap = cap is None or self.measured_mbps <= cap * CAP_TOLERANCE
        return self.measured_mbps >= self.spec.min_bandwidth_mbps and under_cap

    @property
    def latency_ok(self) -> bool:
        if self.spec.max_latency_ms is None:
            return True
        return self.latency_ms is not None and self.latency_ms <= self.spec.max_latency_ms

    @property
    def passed(self) -> bool:
        return self.bandwidth_ok and self.latency_ok and not self.isolation_leaks


# ------------------------------------------------------------------ pure parts


def isolating_slice(src: str, dst: str, slices: list[SliceSpec]) -> SliceSpec | None:
    """The isolated slice that forbids this traffic, if any."""
    for s in slices:
        hosts = {str(s.src_ip), str(s.dst_ip)}
        if s.isolated and (src in hosts or dst in hosts) and {src, dst} != hosts:
            return s
    return None


def isolation_leaks(reached: set[tuple[str, str]], slices: list[SliceSpec]) -> dict[str, list[str]]:
    """Per isolated slice: the forbidden traffic that got through."""
    leaks: dict[str, list[str]] = {}
    for src, dst in sorted(reached):
        if s := isolating_slice(src, dst, slices):
            leaks.setdefault(s.name, []).append(f"{src} -> {dst}")
    return leaks


def unreachable(
    reached: set[tuple[str, str]], ips: list[str], slices: list[SliceSpec]
) -> list[tuple[str, str]]:
    """Host pairs that should reach each other but did not."""
    return [
        (src, dst)
        for src in ips
        for dst in ips
        if src != dst and (src, dst) not in reached and not isolating_slice(src, dst, slices)
    ]


def qos_command(
    port: str,
    slices: list[SliceSpec],
    queues: dict[str, QueueConfig] | None = None,
    link_mbps: float = LINK_MBPS,
) -> list[str]:
    """ovs-vsctl command: queue 0 = best effort, one guaranteed queue per slice.

    Uses the slice's queue config when given, otherwise derives it from the targets.
    """
    queues = queues or {}
    link = int(link_mbps * 1e6)
    queue_refs = ["queues:0=@q0"] + [f"queues:{s.queue_id}=@q{s.queue_id}" for s in slices]
    cmd = ["ovs-vsctl", "--", "set", "port", port, "qos=@qos"]
    cmd += ["--", "--id=@qos", "create", "qos", "type=linux-htb", f"other-config:max-rate={link}"]
    cmd += queue_refs
    cmd += ["--", "--id=@q0", "create", "queue", f"other-config:max-rate={link}"]
    for s in slices:
        q = queues.get(s.name) or default_queue(s, link_mbps)
        floor, cap = int(q.min_mbps * 1e6), int(q.max_mbps * 1e6)
        cmd += ["--", f"--id=@q{s.queue_id}", "create", "queue"]
        cmd += [f"other-config:min-rate={floor}", f"other-config:max-rate={cap}"]
    return cmd


def slice_path(spec: SliceSpec, topology: topo.Topology) -> str:
    return spec.path or topology.default_path


def qos_commands(
    topology: topo.Topology,
    slices: list[SliceSpec],
    queues: dict[str, QueueConfig] | None = None,
    prefix: str = "",
    link_mbps: float = LINK_MBPS,
) -> list[list[str]]:
    """One qos_command per path: each uplink carries the queues of its own slices."""
    from network.topologies import uplink_intf

    return [
        qos_command(
            uplink_intf(topology, path, prefix),
            [s for s in slices if slice_path(s, topology) == path],
            queues,
            link_mbps,
        )
        for path in topology.paths
    ]


def received_mbps(iperf3_json: str) -> float:
    """Throughput that reached the receiver, from `iperf3 -J` (TCP or UDP)."""
    end = json.loads(iperf3_json)["end"]
    if "sum_received" in end:  # TCP
        return end["sum_received"]["bits_per_second"] / 1e6
    udp = end["sum"]  # UDP: sent rate minus what the receiver reported lost
    return udp["bits_per_second"] * (1 - udp["lost_percent"] / 100) / 1e6


def busy_problem(jitter_ms: dict[str, float], limit_ms: float = CALM_MAX_JITTER_MS) -> str | None:
    """jitter_ms: per slice, idle-path p95 minus the path's own round trip."""
    noisy = {name: j for name, j in jitter_ms.items() if j > limit_ms}
    if not noisy:
        return None
    worst = max(noisy.values())
    return (
        f"machine too busy to measure reliably: an idle path already shows up to {worst:.1f} ms"
        f" of jitter (limit {limit_ms:g} ms); close other heavy programs and try again"
    )


def ping_p95_ms(ping_output: str, sent: int) -> float:
    """95th percentile RTT from `ping` output; lost replies count as infinite."""
    rtts = sorted(float(t) for t in re.findall(r"time=([\d.]+) ms", ping_output))
    rtts += [math.inf] * (sent - len(rtts))
    if not rtts:
        return math.inf
    return rtts[math.ceil(0.95 * len(rtts)) - 1]


# ------------------------------------------------------------- network parts


def wait_for_port(port: int, log: Path, timeout: float = 10, host: str = "127.0.0.1") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            if s.connect_ex((host, port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"controller did not open port {port}, see {log}")


def start_controller(
    slices_file: Path | None,
    of_port: int = OF_PORT,
    wsapi_port: int = WSAPI_PORT,
    log: Path = RYU_LOG,
) -> subprocess.Popen:
    ryu = Path(os.environ["RYU_VENV"]) / "bin" / "ryu-manager"
    env = dict(os.environ)
    env["TOPOLOGY_FILE"] = str(topo.write_controller_config())
    env.pop("SLICES_FILE", None)
    if slices_file:
        env["SLICES_FILE"] = str(slices_file.resolve())
    proc = subprocess.Popen(
        [str(ryu), "--ofp-tcp-listen-port", str(of_port), "--wsapi-port", str(wsapi_port)]
        + ["controller/slicing_controller.py"],
        cwd=ROOT,
        env=env,
        stdout=log.open("w"),
        stderr=subprocess.STDOUT,
    )
    wait_for_port(of_port, log)
    return proc


def clean_network(prefix: str, of_port: int) -> None:
    """Remove leftovers of one network (by name prefix) from a crashed run.

    Unlike `mn -c`, this leaves every other network on the machine alone, so the
    test copy can be cleaned while the live network keeps running.
    """
    for switch in topo.load().switches:
        subprocess.run(["ovs-vsctl", "--if-exists", "del-br", f"{prefix}{switch}"], check=False)
    subprocess.run(["pkill", "-f", f"ofp-tcp-listen-port {of_port}"], check=False)
    links = subprocess.run(["ip", "-o", "link"], capture_output=True, text=True).stdout
    for name in re.findall(rf"^\d+: ({prefix}[sh]\d+-eth\d+)[@:]", links, re.M):
        # deleting one end of a link removes its peer too, so later deletes may miss
        subprocess.run(["ip", "link", "delete", name], check=False, stderr=subprocess.DEVNULL)


def start_floods(hosts: dict, duration: int) -> list[tuple]:
    """A best-effort UDP flood at twice the link rate on every path.
    Returns (path, server, client) per flood; the client prints JSON (-J)."""
    topology = topo.load()
    pending = []
    for i, flow in enumerate(topology.background):
        src, dst = hosts[topology.ip(flow.src)], hosts[topology.ip(flow.dst)]
        port = str(FLOOD_BASE_PORT + i)
        pending.append((flow.path, dst.popen(["iperf3", "-s", "-1", "-p", port]), src, dst, port))
    time.sleep(0.5)
    rate = f"{FLOOD_FACTOR * LINK_MBPS:g}M"
    floods = []
    for path, server, src, dst, port in pending:
        cmd = ["iperf3", "-c", dst.IP(), "-p", port, "-u", "-b", rate, "-t", str(duration), "-J"]
        floods.append((path, server, src.popen(cmd)))
    return floods


def measure_latency(hosts: dict, slices: list[SliceSpec], duration: int) -> dict[str, float]:
    targets = [s for s in slices if s.max_latency_ms is not None]
    if not targets:
        return {}
    duration *= LATENCY_WINDOW_FACTOR
    floods = start_floods(hosts, duration + 1)
    # Each slice carries its operating traffic while it is pinged: the same load
    # it carries on the live network (slicing.config traffic model)
    load = []
    for i, s in enumerate(targets):
        port = LOAD_BASE_PORT + i
        load.append(hosts[str(s.dst_ip)].popen(["iperf3", "-s", "-1", "-p", str(port)]))
        time.sleep(0.2)
        cmd = traffic_command(s, str(s.dst_ip), port) + ["-t", str(duration + 1)]
        load.append(hosts[str(s.src_ip)].popen(cmd))
    time.sleep(1)  # let the flood fill the best-effort queue first
    count = int(duration / PING_INTERVAL_S)
    pings = {
        s.name: hosts[str(s.src_ip)].popen(
            ["ping", "-i", str(PING_INTERVAL_S), "-c", str(count), "-W", "1", str(s.dst_ip)]
        )
        for s in targets
    }
    latency = {name: ping_p95_ms(p.communicate()[0].decode(), count) for name, p in pings.items()}
    for _, server, client in floods:
        client.communicate()
        server.kill()
    for p in load:
        p.kill()
    return latency


def measure_bandwidth(
    hosts: dict, slices: list[SliceSpec], duration: int
) -> tuple[dict[str, float], dict[str, float]]:
    """Returns throughput per slice and what each path's flood got, same window."""
    servers = []
    for i, s in enumerate(slices):
        port = str(SLICE_BASE_PORT + i)
        servers.append(hosts[str(s.dst_ip)].popen(["iperf3", "-s", "-1", "-p", port]))
    floods = start_floods(hosts, duration)

    clients = {}
    for i, s in enumerate(slices):
        port = str(SLICE_BASE_PORT + i)
        cmd = ["iperf3", "-c", str(s.dst_ip), "-p", port, "-t", str(duration), "-J"]
        clients[s.name] = hosts[str(s.src_ip)].popen(cmd)
    mbps = {name: received_mbps(c.communicate()[0]) for name, c in clients.items()}
    flood_mbps = {path: received_mbps(client.communicate()[0]) for path, _, client in floods}

    for p in [*(server for _, server, _ in floods), *servers]:
        p.kill()
    return mbps, flood_mbps


def calibrate(net, slices: list[SliceSpec], topology: topo.Topology) -> dict[str, float]:
    """Idle-path jitter per slice: p95 of quick pings minus the path's own round trip."""
    hosts = {h.IP(): h for h in net.hosts}
    pings = {
        s.name: hosts[str(s.src_ip)].popen(
            ["ping", "-i", "0.1", "-c", str(CALM_PINGS), "-W", "1", str(s.dst_ip)]
        )
        for s in slices
    }
    return {
        name: ping_p95_ms(p.communicate()[0].decode(), CALM_PINGS)
        - topology.rtt_ms(slice_path(next(s for s in slices if s.name == name), topology))
        for name, p in pings.items()
    }


def ping_all(net) -> set[tuple[str, str]]:
    """Every host pings every other host at once; returns the (src, dst) that got a reply."""
    pings = {
        (a.IP(), b.IP()): a.popen(["ping", "-c", "3", "-i", "0.2", "-W", "1", b.IP()])
        for a in net.hosts
        for b in net.hosts
        if a is not b
    }
    for p in pings.values():
        p.communicate()
    return {pair for pair, p in pings.items() if p.returncode == 0}


def measure(
    net, slices: list[SliceSpec], duration: int, leaks: dict[str, list[str]] | None = None
) -> tuple[list[Result], dict[str, float]]:
    """Returns slice results and the throughput each path's best-effort flood got."""
    hosts = {h.IP(): h for h in net.hosts}
    leaks = leaks or {}
    latency = measure_latency(hosts, slices, duration)
    mbps, flood_mbps = measure_bandwidth(hosts, slices, duration)
    results = [Result(s, mbps[s.name], latency.get(s.name), leaks.get(s.name, [])) for s in slices]
    return results, flood_mbps


def run(
    slices_file: Path,
    slices: list[SliceSpec],
    duration: int,
    queues: dict[str, QueueConfig] | None = None,
) -> tuple[list[Result], dict[str, float]]:
    from mininet.log import setLogLevel
    from mininet.net import Mininet
    from mininet.node import RemoteController

    from network.topologies import FileTopo

    setLogLevel("warning")
    clean_network(TWIN_PREFIX, OF_PORT)
    topology = topo.load()

    controller = start_controller(slices_file)
    net = Mininet(topo=FileTopo(topology=topology, prefix=TWIN_PREFIX), controller=None)
    net.addController("c0", controller=RemoteController, ip="127.0.0.1", port=OF_PORT)
    try:
        net.start()
        net.waitConnected(timeout=10)
        setup = topology.delay_commands(TWIN_PREFIX)
        setup += qos_commands(topology, slices, queues, TWIN_PREFIX)
        for cmd in setup:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
        reached = ping_all(net)
        if missing := unreachable(reached, [h.IP() for h in net.hosts], slices):
            raise RuntimeError(f"hosts cannot reach each other: {missing}, see {RYU_LOG}")
        if problem := busy_problem(calibrate(net, slices, topology)):
            raise MachineBusy(problem)
        console.print(f"measuring {len(slices)} slice(s) for {duration}s under UDP floods...")
        return measure(net, slices, duration, isolation_leaks(reached, slices))
    finally:
        net.stop()
        controller.terminate()


def result_json(results: list[Result], flood_mbps: dict[str, float]) -> str:
    rows = [
        {
            "name": r.spec.name,
            "measured_mbps": r.measured_mbps,
            "latency_ms": r.latency_ms,
            "isolation_leaks": r.isolation_leaks,
        }
        for r in results
    ]
    return json.dumps({"results": rows, "flood_mbps": flood_mbps})


def _verdict(ok: bool) -> str:
    return "[green]PASS[/]" if ok else "[red]FAIL[/]"


def print_results(results: list[Result], flood_mbps: dict[str, float]) -> None:
    topology = topo.load()
    table = Table(title=f"Slice verification (links {LINK_MBPS:g} Mbit/s, best-effort floods)")
    for col in ("slice", "hosts", "path", "bandwidth", "latency p95", "isolation", "result"):
        table.add_column(col)
    for r in results:
        target = f">= {r.spec.min_bandwidth_mbps:g}"
        if r.spec.max_bandwidth_mbps is not None:
            target += f", <= {r.spec.max_bandwidth_mbps:g} +{CAP_TOLERANCE - 1:.0%}"
        bandwidth = f"{r.measured_mbps:.2f} Mbit/s ({target})"
        latency = "-"
        if r.spec.max_latency_ms is not None:
            latency = f"{r.latency_ms:.1f} ms (<= {r.spec.max_latency_ms:g})"
        table.add_row(
            r.spec.name,
            f"{r.spec.src_ip} -> {r.spec.dst_ip}",
            slice_path(r.spec, topology),
            f"{bandwidth} {_verdict(r.bandwidth_ok)}",
            f"{latency} {_verdict(r.latency_ok)}" if latency != "-" else latency,
            _verdict(not r.isolation_leaks) if r.spec.isolated else "-",
            _verdict(r.passed),
        )
    console.print(table)
    for r in results:
        if r.isolation_leaks:
            console.print(f"isolation leak in {r.spec.name}: {', '.join(r.isolation_leaks)}")
    for path, mbps in flood_mbps.items():
        console.print(f"best-effort flood on the {path} path got {mbps:.2f} Mbit/s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("slices_file", type=Path)
    parser.add_argument("--duration", type=int, default=10, help="seconds per measurement")
    parser.add_argument("--json-out", type=Path, help="also write the result here")
    parser.add_argument(
        "--controller-slices",
        type=Path,
        help="give the controller this file instead (test: proves a missing rule gets caught)",
    )
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        sys.exit("needs root (Mininet): use `make verify` or sudo")

    slice_file = load_slice_file(args.slices_file)
    try:
        results, flood_mbps = run(
            args.controller_slices or args.slices_file,
            slice_file.slices,
            args.duration,
            slice_file.queues,
        )
    except MachineBusy as e:
        console.print(f"[yellow]NOT MEASURED:[/] {e}")
        if args.json_out:
            args.json_out.write_text(json.dumps({"busy": str(e)}))
        return 2
    print_results(results, flood_mbps)
    if args.json_out:
        args.json_out.write_text(result_json(results, flood_mbps))
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
