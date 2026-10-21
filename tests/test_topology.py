import pytest
from pydantic import ValidationError

from slicing.topology import Topology, load

TOPO = load()


def route(switch, host, path):
    """Port `switch` uses to reach `host` on `path` (None = host attached there)."""
    ip = TOPO.ip(host)
    for e in TOPO.forwarding():
        if e["switch"] == switch and e["ip"] == ip and e["path"] in (path, None):
            return e["port"]
    return None


def test_the_shipped_topology_is_valid():
    assert TOPO.ingress == "s1"
    assert set(TOPO.paths) == {"fast", "slow"}


def test_fast_path_goes_through_s5_and_slow_through_s3_s4():
    # access side -> core side (h1 on s1 to h2 on s2)
    assert route("s1", "h2", "fast") == 5 and route("s5", "h2", "fast") == 2
    assert route("s1", "h2", "slow") == 6 and route("s3", "h2", "slow") == 2
    assert route("s4", "h2", "slow") == 2


def test_return_traffic_follows_the_same_path_backwards():
    assert route("s2", "h1", "fast") == 5 and route("s5", "h1", "fast") == 1
    assert route("s2", "h1", "slow") == 6 and route("s4", "h1", "slow") == 1
    assert route("s3", "h1", "slow") == 1


def test_the_last_switch_delivers_to_the_host_port():
    assert route("s2", "h6", "fast") == 3
    assert route("s1", "h5", "slow") == 3


def test_queues_live_on_the_ingress_uplinks():
    assert TOPO.uplink("fast") == 5
    assert TOPO.uplink("slow") == 6


def test_round_trip_delay_per_path():
    assert TOPO.rtt_ms("fast") == 2
    assert TOPO.rtt_ms("slow") == 14


def test_delays_are_applied_on_both_ends_of_a_link():
    commands = [" ".join(c) for c in TOPO.delay_commands(prefix="t")]
    assert "tc qdisc replace dev ts3-eth2 root netem delay 7ms" in commands
    assert "tc qdisc replace dev ts4-eth1 root netem delay 7ms" in commands
    assert not any("ts1-" in c for c in commands)  # ingress ports hold queues


def test_controller_config_is_self_contained():
    config = TOPO.controller_config()
    assert config["path_ids"] == {"fast": 1, "slow": 2}
    assert config["default_path_id"] == 1
    assert config["macs"]["10.0.0.10"] == "00:00:00:00:00:0a"
    assert {"src_ip": "10.0.0.9", "dst_ip": "10.0.0.10", "path_id": 2} in config["background"]


def valid_fields():
    return TOPO.model_dump()


@pytest.mark.parametrize(
    "change, message",
    [
        (
            lambda d: d["links"].append({"a": "s1", "a_port": 1, "b": "s2", "b_port": 9}),
            "used twice",
        ),
        (lambda d: d["links"][0].update(delay_ms=3), "no delay allowed next to s1"),
        (lambda d: d["paths"].update(broken=["s1", "s2"]), "not linked"),
        (lambda d: d["paths"].update(backwards=["s2", "s5", "s1"]), "must start at s1"),
        (lambda d: d.update(default_path="missing"), "default path"),
        (lambda d: d["slice_pairs"].append(("h1", "h99")), "unknown host h99"),
    ],
)
def test_broken_topologies_are_rejected(change, message):
    fields = valid_fields()
    change(fields)
    with pytest.raises(ValidationError, match=message):
        Topology.model_validate(fields)
