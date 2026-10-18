"""Mininet topologies.

sudo mn --custom network/topologies.py --topo dumbbell ...
"""

from mininet.topo import Topo


class Dumbbell(Topo):
    """Two host pairs sharing one bottleneck link.

    h1 (10.0.0.1) --+                       +-- h2 (10.0.0.2)
                    s1 ==== bottleneck ==== s2
    h3 (10.0.0.3) --+     s1-eth3/s2-eth3   +-- h4 (10.0.0.4)

    h1 -> h2 is the slice, h3 -> h4 is competing best-effort traffic.
    The bottleneck rate is set by OVS QoS on s1-eth3 (network/qos_stage1.sh).
    """

    def build(self):
        s1 = self.addSwitch("s1", protocols="OpenFlow13")
        s2 = self.addSwitch("s2", protocols="OpenFlow13")
        for n in range(1, 5):
            self.addHost(f"h{n}", ip=f"10.0.0.{n}/24")

        self.addLink("h1", s1, port2=1)
        self.addLink("h3", s1, port2=2)
        self.addLink(s1, s2, port1=3, port2=3)
        self.addLink("h2", s2, port2=1)
        self.addLink("h4", s2, port2=2)


topos = {"dumbbell": Dumbbell}
