import math

from network.topologies import FileTopo, uplink_intf
from slicing.live import bandwidth_ok, parse_queue_stats, parse_rtt, plan
from slicing.spec import SliceSpec
from slicing.topology import load as load_topology

QUEUE_STATS = """OFPST_QUEUE reply (OF1.3) (xid=0x2): 3 queues
  port 3 queue 0: bytes=1200, pkts=10, errors=0, duration=12.5s
  port 3 queue 1: bytes=987654321, pkts=650000, errors=0, duration=12.5s
  port 3 queue 2: bytes=0, pkts=0, errors=0, duration=3.1s
"""


def spec(name, queue_id, mbps=10):
    return SliceSpec(
        name=name,
        src_ip=f"10.0.0.{queue_id * 2 - 1}",
        dst_ip=f"10.0.0.{queue_id * 2}",
        queue_id=queue_id,
        min_bandwidth_mbps=mbps,
    )


def test_queue_stats_are_parsed_per_queue():
    assert parse_queue_stats(QUEUE_STATS) == {(3, 0): 1200, (3, 1): 987654321, (3, 2): 0}


def test_plan_adds_new_removes_gone_and_replaces_changed():
    a, b, c = spec("a", 1), spec("b", 2), spec("c", 3)
    applied = {"a": a, "b": b}
    desired = {"a": a, "b": spec("b", 2, mbps=20), "c": c}
    to_add, to_remove = plan(desired, applied)
    assert [s.name for s in to_add] == ["b", "c"]
    assert to_remove == ["b"]
    assert plan({}, {"a": a}) == ([], ["a"])
    assert plan({"a": a}, {"a": a}) == ([], [])


def test_ping_lines():
    assert parse_rtt("64 bytes from 10.0.0.2: icmp_seq=3 ttl=64 time=0.214 ms") == 0.214
    assert parse_rtt("no answer yet for icmp_seq=4") == math.inf
    assert parse_rtt("PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.") is None


def test_test_copy_has_its_own_node_names():
    topology = load_topology()
    live, twin = FileTopo(topology=topology), FileTopo(topology=topology, prefix="t")
    assert set(live.switches()) == {"s1", "s2", "s3", "s4", "s5"}
    assert set(twin.switches()) == {"ts1", "ts2", "ts3", "ts4", "ts5"}
    assert "th1" in twin.hosts() and "h1" not in twin.hosts()
    assert uplink_intf(topology, "fast", "t") == "ts1-eth5"
    assert uplink_intf(topology, "slow") == "s1-eth6"


def test_paced_slice_is_ok_when_it_gets_what_it_sends():
    urllc = spec("urllc", 1, mbps=10).model_copy(update={"max_latency_ms": 10})
    assert bandwidth_ok(urllc, 7.9)  # sends 8 (80% of 10), gets ~8: fine
    assert not bandwidth_ok(urllc, 5.0)


def test_greedy_slice_must_reach_its_guarantee():
    video = spec("video", 1, mbps=40)
    assert bandwidth_ok(video, 65)
    assert not bandwidth_ok(video, 30)
