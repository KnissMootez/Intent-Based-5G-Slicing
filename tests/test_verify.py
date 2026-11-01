import json
import math

from slicing.spec import QueueConfig, SliceSpec
from slicing.verify import (
    Result,
    isolation_leaks,
    ping_p95_ms,
    qos_command,
    received_mbps,
    unreachable,
)


def make_slice(**overrides):
    fields = {
        "name": "s",
        "src_ip": "10.0.0.1",
        "dst_ip": "10.0.0.2",
        "queue_id": 1,
        "min_bandwidth_mbps": 7,
    }
    return SliceSpec(**{**fields, **overrides})


def test_qos_command_creates_best_effort_and_one_queue_per_slice():
    slices = [make_slice(), make_slice(name="b", queue_id=2, min_bandwidth_mbps=1.5)]
    cmd = " ".join(qos_command("s1-eth3", slices, link_mbps=10))

    assert "set port s1-eth3 qos=@qos" in cmd
    assert "type=linux-htb other-config:max-rate=10000000" in cmd
    assert "queues:0=@q0 queues:1=@q1 queues:2=@q2" in cmd
    assert "--id=@q1 create queue other-config:min-rate=7319060" in cmd  # 7 * 1514/1448
    assert "--id=@q2 create queue other-config:min-rate=1568370" in cmd
    assert "min-rate=7319060 other-config:max-rate=10000000" in cmd  # no cap: whole link


def test_qos_command_caps_a_slice_at_its_max():
    cmd = " ".join(qos_command("s1-eth3", [make_slice(min_bandwidth_mbps=1, max_bandwidth_mbps=2)]))
    # 1 and 2 Mbit/s of data -> 1.046 and 2.091 Mbit/s on the wire
    assert (
        "--id=@q1 create queue other-config:min-rate=1045580 other-config:max-rate=2091160" in cmd
    )


def test_result_fails_above_the_cap():
    spec = make_slice(min_bandwidth_mbps=1, max_bandwidth_mbps=2)
    assert Result(spec, 1.9).passed
    assert Result(spec, 2.05).passed  # within measurement tolerance
    assert not Result(spec, 9.3).passed


def test_received_mbps_tcp_uses_receiver_side():
    out = {"end": {"sum_sent": {"bits_per_second": 9e6}, "sum_received": {"bits_per_second": 8e6}}}
    assert received_mbps(json.dumps(out)) == 8


def test_received_mbps_udp_subtracts_loss():
    out = {"end": {"sum": {"bits_per_second": 20e6, "lost_percent": 75}}}
    assert received_mbps(json.dumps(out)) == 5


def test_result_passes_only_at_or_above_target():
    spec = make_slice(min_bandwidth_mbps=7)
    assert Result(spec, 7.0).passed
    assert Result(spec, 9.4).passed
    assert not Result(spec, 6.99).passed


PING = """PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.
64 bytes from 10.0.0.2: icmp_seq=1 ttl=64 time=0.412 ms
64 bytes from 10.0.0.2: icmp_seq=2 ttl=64 time=3.10 ms
64 bytes from 10.0.0.2: icmp_seq=3 ttl=64 time=1.05 ms
"""


def test_ping_p95_takes_the_slow_tail():
    assert ping_p95_ms(PING, sent=3) == 3.10


def test_ping_p95_counts_lost_replies_as_infinite():
    assert ping_p95_ms(PING, sent=20) == math.inf  # 17 of 20 lost
    assert ping_p95_ms("", sent=5) == math.inf


def test_result_latency_target():
    spec = make_slice(min_bandwidth_mbps=1, max_latency_ms=10)
    assert Result(spec, 5.0, latency_ms=2.5).passed
    assert not Result(spec, 5.0, latency_ms=12.0).passed
    assert not Result(spec, 0.5, latency_ms=2.5).passed  # bandwidth still checked
    assert Result(make_slice(), 9.0).passed  # no latency target, nothing to check


def test_qos_command_uses_the_queue_config_when_given():
    queues = {"s": QueueConfig(min_mbps=1.2, max_mbps=1.3)}
    cmd = " ".join(qos_command("s1-eth3", [make_slice(min_bandwidth_mbps=1)], queues))
    assert "other-config:min-rate=1200000 other-config:max-rate=1300000" in cmd


ISOLATED = make_slice(isolated=True)  # 10.0.0.1 <-> 10.0.0.2
IPS = ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_traffic_crossing_into_an_isolated_slice_is_a_leak():
    reached = {("10.0.0.1", "10.0.0.2"), ("10.0.0.3", "10.0.0.1")}
    assert isolation_leaks(reached, [ISOLATED]) == {"s": ["10.0.0.3 -> 10.0.0.1"]}
    assert isolation_leaks(reached, [make_slice()]) == {}  # not isolated: allowed


def test_a_leak_fails_the_slice():
    assert not Result(ISOLATED, 9.0, isolation_leaks=["10.0.0.3 -> 10.0.0.1"]).passed
    assert Result(ISOLATED, 9.0).passed


def test_isolation_only_excuses_the_pairs_it_blocks():
    isolated_pair = [("10.0.0.1", "10.0.0.2"), ("10.0.0.2", "10.0.0.1")]
    assert unreachable(set(isolated_pair), IPS, [ISOLATED]) == []
    assert unreachable(set(), IPS, [ISOLATED]) == isolated_pair  # its own pair must work
    assert len(unreachable(set(), IPS, [])) == 6  # nothing isolated: every pair must work


def test_calm_machine_passes_the_busy_check():
    from slicing.verify import busy_problem

    assert busy_problem({"urllc-h1-h2": 0.3, "embb-h5-h6": 1.1}) is None


def test_jitter_on_an_idle_path_means_the_machine_is_busy():
    from slicing.verify import busy_problem

    problem = busy_problem({"urllc-h1-h2": 0.3, "embb-h5-h6": 16.6})
    assert "too busy" in problem and "16.6 ms" in problem
