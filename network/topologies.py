"""Mininet topologies.

FileTopo builds whatever network/topology.yaml describes; the live network and
the test copy both use it. Dumbbell is the hand-built network of stage 1, kept
for the manual demo (network/contention_test.mn):

    sudo mn --custom network/topologies.py --topo dumbbell ...
"""

from mininet.topo import Topo

from slicing.topology import Topology


class FileTopo(Topo):
    """The topology file as a Mininet network.

    `prefix` renames every node (prefix="t": ts1, th1, ...) so a throwaway test
    copy can run next to the live network without clashing bridge or link names.
    """

    def build(self, topology: Topology, prefix: str = ""):
        for switch in topology.switches:
            self.addSwitch(
                f"{prefix}{switch}", protocols="OpenFlow13", dpid=f"{topology.dpid(switch):016x}"
            )
        for host, (switch, port) in topology.hosts.items():
            self.addHost(f"{prefix}{host}", ip=f"{topology.ip(host)}/24", mac=topology.mac(host))
            self.addLink(f"{prefix}{host}", f"{prefix}{switch}", port2=port)
        for link in topology.links:
            self.addLink(
                f"{prefix}{link.a}", f"{prefix}{link.b}", port1=link.a_port, port2=link.b_port
            )


def uplink_intf(topology: Topology, path: str, prefix: str = "") -> str:
    """Interface on the ingress switch where `path` leaves: its queues live here."""
    return f"{prefix}{topology.ingress}-eth{topology.uplink(path)}"


class Dumbbell(Topo):
    """Stage 1: two host pairs sharing one bottleneck link (s1-eth3)."""

    def build(self):
        s1 = self.addSwitch("s1", protocols="OpenFlow13")
        s2 = self.addSwitch("s2", protocols="OpenFlow13")
        for n in range(1, 5):
            self.addHost(f"h{n}", ip=f"10.0.0.{n}/24")
        self.addLink(s1, s2, port1=3, port2=3)
        for host, port in (("h1", 1), ("h3", 2)):
            self.addLink(host, s1, port2=port)
        for host, port in (("h2", 1), ("h4", 2)):
            self.addLink(host, s2, port2=port)


topos = {"dumbbell": Dumbbell}
