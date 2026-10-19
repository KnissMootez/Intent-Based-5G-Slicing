"""Mininet topologies.

sudo mn --custom network/topologies.py --topo dumbbell ...
"""

from mininet.topo import Topo


class Dumbbell(Topo):
    """Host pairs sharing one bottleneck link.

    h1 (10.0.0.1) --+                       +-- h2 (10.0.0.2)
    h3 (10.0.0.3) --+                       +-- h4 (10.0.0.4)
    h5 (10.0.0.5) --s1 ==== bottleneck ==== s2-- h6 (10.0.0.6)
    h7 (10.0.0.7) --+     s1-eth3/s2-eth3   +-- h8 (10.0.0.8)

    Slices run between h1->h2, h5->h6 and h7->h8. h3 -> h4 is reserved for
    competing best-effort traffic. The bottleneck rate is set by OVS QoS on s1-eth3.

    `prefix` renames every node (prefix="t": ts1, th1, ...) so a throwaway test
    copy can run next to the live network without clashing bridge or link names.
    """

    def build(self, prefix=""):
        s1 = self.addSwitch(f"{prefix}s1", protocols="OpenFlow13")
        s2 = self.addSwitch(f"{prefix}s2", protocols="OpenFlow13")
        for n in range(1, 9):
            self.addHost(f"{prefix}h{n}", ip=f"10.0.0.{n}/24")

        # Port numbers are fixed so the bottleneck is always <prefix>s1-eth3
        self.addLink(s1, s2, port1=3, port2=3)
        for host, port in (("h1", 1), ("h3", 2), ("h5", 4), ("h7", 5)):
            self.addLink(f"{prefix}{host}", s1, port2=port)
        for host, port in (("h2", 1), ("h4", 2), ("h6", 4), ("h8", 5)):
            self.addLink(f"{prefix}{host}", s2, port2=port)


def bottleneck_port(prefix: str = "") -> str:
    return f"{prefix}s1-eth3"


topos = {"dumbbell": Dumbbell}
