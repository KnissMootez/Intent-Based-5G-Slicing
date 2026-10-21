"""The network topology, loaded from network/topology.yaml.

One file describes switches, links (with delays), hosts and named paths. From
it come the Mininet network (live and test copy) and the controller's
forwarding table, which is computed here in advance: the controller installs
every route up front and never floods, so the loop formed by two paths is safe.
"""

import json
import re
from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel, model_validator

ROOT = Path(__file__).resolve().parents[1]
TOPOLOGY_FILE = ROOT / "network" / "topology.yaml"
CONTROLLER_CONFIG = ROOT / "runs" / "controller-topology.json"


class Link(BaseModel):
    a: str
    a_port: int
    b: str
    b_port: int
    delay_ms: float = 0


class Background(BaseModel):
    src: str
    dst: str
    path: str


class Topology(BaseModel):
    ingress: str
    switches: list[str]
    links: list[Link]
    hosts: dict[str, tuple[str, int]]
    paths: dict[str, list[str]]
    default_path: str
    slice_pairs: list[tuple[str, str]]
    background: list[Background]

    @model_validator(mode="after")
    def _consistent(self):
        known = set(self.switches)
        used_ports: set[tuple[str, int]] = set()

        def claim(switch: str, port: int) -> None:
            if switch not in known:
                raise ValueError(f"unknown switch {switch}")
            if (switch, port) in used_ports:
                raise ValueError(f"port {port} on {switch} is used twice")
            used_ports.add((switch, port))

        for link in self.links:
            claim(link.a, link.a_port)
            claim(link.b, link.b_port)
            if link.delay_ms and self.ingress in (link.a, link.b):
                raise ValueError(f"no delay allowed next to {self.ingress}: its ports hold queues")
        for host, (switch, port) in self.hosts.items():
            if not re.fullmatch(r"h\d+", host):
                raise ValueError(f"host names must be h<number>, got {host}")
            claim(switch, port)
        for name, switches in self.paths.items():
            if switches[0] != self.ingress:
                raise ValueError(f"path {name} must start at {self.ingress}")
            for x, y in zip(switches, switches[1:], strict=False):
                self.port_between(x, y)  # raises if the switches are not linked
        if self.default_path not in self.paths:
            raise ValueError(f"default path {self.default_path} is not defined")
        for flow in self.background:
            if flow.path not in self.paths:
                raise ValueError(f"background path {flow.path} is not defined")
        for host in [h for pair in self.slice_pairs for h in pair] + [
            h for b in self.background for h in (b.src, b.dst)
        ]:
            if host not in self.hosts:
                raise ValueError(f"unknown host {host}")
        return self

    # ------------------------------------------------------------------ lookups

    @staticmethod
    def ip(host: str) -> str:
        return f"10.0.0.{host[1:]}"

    @staticmethod
    def mac(host: str) -> str:
        return f"00:00:00:00:00:{int(host[1:]):02x}"

    @staticmethod
    def dpid(switch: str) -> int:
        return int(re.sub(r"\D", "", switch))

    def port_between(self, x: str, y: str) -> int:
        """Port on switch x that leads to neighbouring switch y."""
        for link in self.links:
            if (link.a, link.b) == (x, y):
                return link.a_port
            if (link.b, link.a) == (x, y):
                return link.b_port
        raise ValueError(f"{x} and {y} are not linked")

    def uplink(self, path: str) -> int:
        """Ingress port where traffic on `path` leaves: its queues live here."""
        return self.port_between(self.ingress, self.paths[path][1])

    def rtt_ms(self, path: str) -> float:
        """Round-trip propagation delay of a path (both directions, no queueing)."""
        hops = self.paths[path]
        delay = 0.0
        for x, y in zip(hops, hops[1:], strict=False):
            for link in self.links:
                if {link.a, link.b} == {x, y}:
                    delay += link.delay_ms
        return 2 * delay

    # ------------------------------------------------------------- generation

    def forwarding(self) -> list[dict]:
        """Every route, computed up front: on each switch, per destination host and
        per path, the port to send out of. path None = the host is attached here."""
        entries = []
        for host, (home, port) in self.hosts.items():
            entries.append({"switch": home, "ip": self.ip(host), "path": None, "port": port})
            for name, hops in self.paths.items():
                if home not in hops:
                    continue
                target = hops.index(home)
                for i, switch in enumerate(hops):
                    if switch == home:
                        continue
                    nxt = hops[i + 1] if i < target else hops[i - 1]
                    out = self.port_between(switch, nxt)
                    entries.append(
                        {"switch": switch, "ip": self.ip(host), "path": name, "port": out}
                    )
        return entries

    def path_ids(self) -> dict[str, int]:
        return {name: i for i, name in enumerate(self.paths, start=1)}

    def controller_config(self) -> dict:
        """What the Ryu controller needs (it runs on Python 3.9 without this code)."""
        ids = self.path_ids()
        return {
            "path_ids": ids,
            "default_path_id": ids[self.default_path],
            "macs": {self.ip(h): self.mac(h) for h in self.hosts},
            "forwarding": [
                {
                    "dpid": self.dpid(e["switch"]),
                    "ip": e["ip"],
                    "path_id": ids[e["path"]] if e["path"] else None,
                    "port": e["port"],
                }
                for e in self.forwarding()
            ],
            "background": [
                {"src_ip": self.ip(b.src), "dst_ip": self.ip(b.dst), "path_id": ids[b.path]}
                for b in self.background
            ],
        }

    def delay_commands(self, prefix: str = "") -> list[list[str]]:
        """tc commands that add each link's delay, on both ends."""
        commands = []
        for link in self.links:
            if not link.delay_ms:
                continue
            for switch, port in ((link.a, link.a_port), (link.b, link.b_port)):
                intf = f"{prefix}{switch}-eth{port}"
                commands.append(
                    ["tc", "qdisc", "replace", "dev", intf, "root", "netem", "delay"]
                    + [f"{link.delay_ms:g}ms"]
                )
        return commands


@cache
def load(path: Path = TOPOLOGY_FILE) -> Topology:
    return Topology.model_validate(yaml.safe_load(path.read_text()))


def write_controller_config(topology: Topology | None = None) -> Path:
    topology = topology or load()
    CONTROLLER_CONFIG.parent.mkdir(exist_ok=True)
    CONTROLLER_CONFIG.write_text(json.dumps(topology.controller_config(), indent=2) + "\n")
    return CONTROLLER_CONFIG
