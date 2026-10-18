import json

from slicing.spec import SliceSpec
from slicing.verify import Result, qos_command, received_mbps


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
    assert "--id=@q1 create queue other-config:min-rate=7000000" in cmd
    assert "--id=@q2 create queue other-config:min-rate=1500000" in cmd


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
