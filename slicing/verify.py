"""Verify slice specs by measurement.

Builds the dumbbell network, starts the slicing controller with the slices,
configures the OVS queues, then measures every slice at the same time while a
best-effort UDP flood (h3 -> h4) saturates the bottleneck.
Exit code 0 only if every slice meets its target.

    make verify SLICES=slices/stage1.json
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.table import Table

from slicing.spec import SliceSpec, load_slices

ROOT = Path(__file__).resolve().parents[1]

LINK_MBPS = 10
BOTTLENECK_PORT = "s1-eth3"
OF_PORT = 6654  # leaves 6653 free for a manually started controller
COMPETITOR = ("10.0.0.3", "10.0.0.4")  # best-effort flood, never part of a slice
COMPETITOR_PORT = 5300
SLICE_BASE_PORT = 5201
RYU_LOG = Path("/tmp/verify-ryu.log")

console = Console()


@dataclass
class Result:
    spec: SliceSpec
    measured_mbps: float

    @property
    def passed(self) -> bool:
        return self.measured_mbps >= self.spec.min_bandwidth_mbps


# ------------------------------------------------------------------ pure parts


def qos_command(port: str, slices: list[SliceSpec], link_mbps: float = LINK_MBPS) -> list[str]:
    """ovs-vsctl command: queue 0 = best effort, one guaranteed queue per slice."""
    link = int(link_mbps * 1e6)
    queue_refs = ["queues:0=@q0"] + [f"queues:{s.queue_id}=@q{s.queue_id}" for s in slices]
    cmd = ["ovs-vsctl", "--", "set", "port", port, "qos=@qos"]
    cmd += ["--", "--id=@qos", "create", "qos", "type=linux-htb", f"other-config:max-rate={link}"]
    cmd += queue_refs
    cmd += ["--", "--id=@q0", "create", "queue", f"other-config:max-rate={link}"]
    for s in slices:
        rate = int(s.min_bandwidth_mbps * 1e6)
        cmd += ["--", f"--id=@q{s.queue_id}", "create", "queue"]
        cmd += [f"other-config:min-rate={rate}", f"other-config:max-rate={link}"]
    return cmd


def received_mbps(iperf3_json: str) -> float:
    """Throughput that reached the receiver, from `iperf3 -J` (TCP or UDP)."""
    end = json.loads(iperf3_json)["end"]
    if "sum_received" in end:  # TCP
        return end["sum_received"]["bits_per_second"] / 1e6
    udp = end["sum"]  # UDP: sent rate minus what the receiver reported lost
    return udp["bits_per_second"] * (1 - udp["lost_percent"] / 100) / 1e6


# ------------------------------------------------------------- network parts


def wait_for_port(port: int, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"controller did not open port {port}, see {RYU_LOG}")


def start_controller(slices_file: Path) -> subprocess.Popen:
    ryu = Path(os.environ["RYU_VENV"]) / "bin" / "ryu-manager"
    env = {**os.environ, "SLICES_FILE": str(slices_file.resolve())}
    log = RYU_LOG.open("w")
    proc = subprocess.Popen(
        [str(ryu), "--ofp-tcp-listen-port", str(OF_PORT), "controller/slicing_controller.py"],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    wait_for_port(OF_PORT)
    return proc


def measure(net, slices: list[SliceSpec], duration: int) -> tuple[list[Result], float]:
    """Returns slice results and the throughput the best-effort flood got."""
    hosts = {h.IP(): h for h in net.hosts}
    src, dst = (hosts[ip] for ip in COMPETITOR)

    servers = [dst.popen(["iperf3", "-s", "-1", "-p", str(COMPETITOR_PORT)])]
    for i, s in enumerate(slices):
        port = str(SLICE_BASE_PORT + i)
        servers.append(hosts[str(s.dst_ip)].popen(["iperf3", "-s", "-1", "-p", port]))
    time.sleep(1)

    # Flood and slices start together and run equally long, so every number
    # in the report comes from the same contended window
    flood = ["iperf3", "-c", dst.IP(), "-p", str(COMPETITOR_PORT), "-u", "-b", f"{2 * LINK_MBPS}M"]
    competitor = src.popen([*flood, "-t", str(duration), "-J"])

    clients = []
    for i, s in enumerate(slices):
        port = str(SLICE_BASE_PORT + i)
        cmd = ["iperf3", "-c", str(s.dst_ip), "-p", port, "-t", str(duration), "-J"]
        clients.append(hosts[str(s.src_ip)].popen(cmd))
    results = [
        Result(s, received_mbps(c.communicate()[0])) for s, c in zip(slices, clients, strict=True)
    ]
    flood_mbps = received_mbps(competitor.communicate()[0])

    for p in servers:
        p.kill()
    return results, flood_mbps


def run(slices_file: Path, slices: list[SliceSpec], duration: int) -> tuple[list[Result], float]:
    from mininet.clean import cleanup
    from mininet.log import setLogLevel
    from mininet.net import Mininet
    from mininet.node import RemoteController

    from network.topologies import Dumbbell

    setLogLevel("warning")
    cleanup()  # leftovers from a crashed run (note: also kills other ryu-managers)

    controller = start_controller(slices_file)
    net = Mininet(topo=Dumbbell(), controller=None)
    net.addController("c0", controller=RemoteController, ip="127.0.0.1", port=OF_PORT)
    try:
        net.start()
        net.waitConnected(timeout=10)
        subprocess.run(qos_command(BOTTLENECK_PORT, slices), check=True, stdout=subprocess.DEVNULL)
        if net.pingAll(timeout=1) > 0:
            raise RuntimeError("hosts cannot reach each other, see " + str(RYU_LOG))
        console.print(f"measuring {len(slices)} slice(s) for {duration}s under a UDP flood...")
        return measure(net, slices, duration)
    finally:
        net.stop()
        controller.terminate()


def print_results(results: list[Result], flood_mbps: float) -> None:
    table = Table(title=f"Slice verification (link {LINK_MBPS} Mbit/s, best-effort flood)")
    for col in ("slice", "path", "target", "measured", "result"):
        table.add_column(col)
    for r in results:
        verdict = "[green]PASS[/]" if r.passed else "[red]FAIL[/]"
        table.add_row(
            r.spec.name,
            f"{r.spec.src_ip} -> {r.spec.dst_ip}",
            f">= {r.spec.min_bandwidth_mbps:g} Mbit/s",
            f"{r.measured_mbps:.2f} Mbit/s",
            verdict,
        )
    console.print(table)
    console.print(f"best-effort flood (h3 -> h4) got {flood_mbps:.2f} Mbit/s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("slices_file", type=Path)
    parser.add_argument("--duration", type=int, default=10, help="seconds per measurement")
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        sys.exit("needs root (Mininet): use `make verify` or sudo")

    slices = load_slices(args.slices_file)
    results, flood_mbps = run(args.slices_file, slices, args.duration)
    print_results(results, flood_mbps)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
