"""Aggregation of mesh.traffic.v1 into the mesh_* measurements."""
import json
from datetime import datetime, timezone

from common.mesh_stats import (
    HOUR_MS,
    MESH_GATEWAY_TRAFFIC,
    MESH_HOPS,
    MESH_NODE_TRAFFIC,
    MESH_SIGNAL,
    MESH_TRAFFIC,
    MINUTE_MS,
    MeshStatsAggregator,
    hops_of,
    signal_bucket,
)

T0 = 1_760_000_400_000  # a whole hour, so minute and hour buckets share a start
assert T0 % HOUR_MS == 0


def _event(**overrides) -> dict:
    event = {
        "mesh_id": "m1",
        "gateway_id": 100,
        "node_id": 7,
        "packet_id": 1,
        "portnum": 67,
        "size": 20,
        "hop_start": 3,
        "hop_limit": 3,
        "rx_snr": 6.0,
        "rx_rssi": -95,
        "rejected": False,
    }
    event.update(overrides)
    return event


def _rows(agg, measurement):
    return {tuple(sorted(r["tags"].items())): r["fields"] for r in agg.rows() if r["measurement"] == measurement}


def test_a_packet_heard_by_two_gateways_is_one_packet_and_two_receptions():
    agg = MeshStatsAggregator()
    agg.add(_event(gateway_id=100), T0)
    agg.add(_event(gateway_id=200, hop_limit=2), T0 + 500)

    traffic = _rows(agg, MESH_TRAFFIC)[(("mesh_id", "m1"), ("portnum", "67"))]
    assert traffic["packets"] == 1 and traffic["receptions"] == 2 and traffic["bytes"] == 20
    assert _rows(agg, MESH_NODE_TRAFFIC)[(("mesh_id", "m1"), ("node_id", "7"))] == {"packets": 1, "receptions": 2}
    gateways = _rows(agg, MESH_GATEWAY_TRAFFIC)
    assert gateways[(("gateway_id", "100"), ("mesh_id", "m1"))]["direct_receptions"] == 1
    assert gateways[(("gateway_id", "200"), ("mesh_id", "m1"))]["direct_receptions"] == 0
    # Hops come from the first reception only.
    assert _rows(agg, MESH_HOPS) == {(("hops", "0"), ("mesh_id", "m1")): {"packets": 1}}


def test_the_same_packet_id_after_the_dedup_window_is_a_new_packet():
    agg = MeshStatsAggregator()
    agg.add(_event(), T0)
    agg.add(_event(), T0 + 11 * MINUTE_MS)

    assert sum(r["fields"]["packets"] for r in agg.rows() if r["measurement"] == MESH_TRAFFIC) == 2


def test_rejected_nodes_count_as_traffic_but_not_as_nodes():
    agg = MeshStatsAggregator()
    agg.add(_event(rejected=True, portnum=None), T0)

    traffic = _rows(agg, MESH_TRAFFIC)[(("mesh_id", "m1"), ("portnum", "unknown"))]
    assert traffic["rejected_packets"] == 1 and traffic["rejected_receptions"] == 1 and traffic["packets"] == 1
    assert _rows(agg, MESH_NODE_TRAFFIC) == {}


def test_signal_is_only_counted_when_heard_over_the_air():
    agg = MeshStatsAggregator()
    agg.add(_event(rx_snr=None, rx_rssi=None), T0)

    assert _rows(agg, MESH_SIGNAL) == {}
    gateway = _rows(agg, MESH_GATEWAY_TRAFFIC)[(("gateway_id", "100"), ("mesh_id", "m1"))]
    assert gateway["signal_receptions"] == 0 and gateway["receptions"] == 1


def test_field_types_never_change():
    agg = MeshStatsAggregator()
    agg.add(_event(rx_snr=6.0, rx_rssi=-95), T0)

    fields = _rows(agg, MESH_GATEWAY_TRAFFIC)[(("gateway_id", "100"), ("mesh_id", "m1"))]
    assert isinstance(fields["rx_snr_sum"], float) and isinstance(fields["rx_rssi_sum"], float)
    assert isinstance(fields["receptions"], int)


def test_rows_are_stamped_at_their_bucket_start():
    agg = MeshStatsAggregator()
    agg.add(_event(), T0 + 90_000)

    times = {r["measurement"]: r["time"] for r in agg.rows()}
    assert times[MESH_TRAFFIC] == datetime.fromtimestamp((T0 + MINUTE_MS) / 1000, tz=timezone.utc)
    assert times[MESH_NODE_TRAFFIC] == datetime.fromtimestamp(T0 / 1000, tz=timezone.utc)


def test_offsets_are_held_back_until_every_bucket_holding_them_closes():
    agg = MeshStatsAggregator(grace_ms=MINUTE_MS)
    agg.add(_event(packet_id=1), T0, partition=0, offset=10)
    agg.add(_event(packet_id=2), T0 + 5 * MINUTE_MS, partition=0, offset=11)

    agg.close()
    # The minute buckets have closed, the hour has not: offset 10 is still needed.
    assert len(_rows(agg, MESH_TRAFFIC)) == 1
    assert agg.committable() == {0: 10}

    # Node gateways close last, once the dedup window has passed too.
    agg.close(watermark=T0 + HOUR_MS + 12 * MINUTE_MS)
    assert agg.rows() == []
    assert agg.committable() == {0: 12}


def _restarted(agg):
    """A new aggregator given what `agg` saved, through JSON as the writer stores it."""
    again = MeshStatsAggregator(grace_ms=agg.grace_ms)
    again.restore(json.loads(json.dumps(agg.snapshot())))
    return again


def test_a_restart_counts_a_packet_heard_across_an_hour_once():
    """The first reception's hour has closed and been written; the second reception comes after the restart."""
    straight = MeshStatsAggregator(grace_ms=MINUTE_MS)
    before = MeshStatsAggregator(grace_ms=MINUTE_MS)
    first = _event(gateway_id=100)
    second = _event(gateway_id=200, hop_limit=2)
    for agg in (straight, before):
        agg.add(first, T0 + HOUR_MS - 2 * MINUTE_MS, partition=0, offset=10)
        agg.close(watermark=T0 + HOUR_MS + 2 * MINUTE_MS)

    after = _restarted(before)
    assert after.read_to() == {0: 11}
    for agg in (straight, after):
        agg.add(second, T0 + HOUR_MS + 3 * MINUTE_MS, partition=0, offset=11)

    assert after.rows() == straight.rows()
    hour_one = [r for r in after.rows() if r["measurement"] == MESH_NODE_TRAFFIC and r["time"].timestamp() * 1000 == T0 + HOUR_MS]
    assert [r["fields"] for r in hour_one] == [{"packets": 0, "receptions": 1}]
    assert after.committable() == straight.committable()


def test_a_snapshot_carries_open_buckets_packets_and_links():
    agg = MeshStatsAggregator(grace_ms=MINUTE_MS)
    agg.add(_event(packet_id=1, rx_snr=6.0), T0 + 1000, partition=0, offset=1)
    agg.add(_event(packet_id=1, gateway_id=200, hop_limit=2, relay_node=0x4D), T0 + 2000, partition=0, offset=2)
    agg.add(_event(packet_id=2, node_id=8, rejected=True, portnum=None), T0 + 3000, partition=1, offset=7)

    again = _restarted(agg)

    assert again.rows() == agg.rows()
    assert again.committable() == agg.committable()
    later = T0 + HOUR_MS + 12 * MINUTE_MS
    assert again.close(watermark=later) == agg.close(watermark=later)


def test_a_late_reception_joins_the_oldest_open_bucket():
    agg = MeshStatsAggregator(grace_ms=MINUTE_MS)
    agg.add(_event(packet_id=1), T0 + 10 * MINUTE_MS)
    agg.close()
    agg.add(_event(packet_id=2), T0)

    starts = sorted(r["time"] for r in agg.rows() if r["measurement"] == MESH_TRAFFIC)
    assert starts[0] >= datetime.fromtimestamp((T0 + 8 * MINUTE_MS) / 1000, tz=timezone.utc)


def test_events_without_a_mesh_are_ignored():
    agg = MeshStatsAggregator()
    agg.add(_event(mesh_id=None), T0)

    assert agg.rows() == []


def test_hops_and_signal_buckets():
    assert hops_of({"hop_start": 3, "hop_limit": 1}) == "2"
    assert hops_of({"hop_start": 0, "hop_limit": 3}) == "unknown"
    assert signal_bucket("snr", -7.25) == "-7.5"
    assert signal_bucket("rssi", -95) == "-100"


def test_direct_receptions_become_links_once_their_hour_closes():
    agg = MeshStatsAggregator(grace_ms=MINUTE_MS)
    agg.add(_event(packet_id=1, rx_snr=6.0), T0 + 1000)
    agg.add(_event(packet_id=2, rx_snr=4.0), T0 + 2000)
    agg.add(_event(packet_id=3, hop_limit=2), T0 + 3000)  # relayed, not direct
    agg.add(_event(packet_id=4, via_mqtt=True), T0 + 4000)

    assert agg.close() == []
    links = agg.close(watermark=T0 + HOUR_MS + 2 * MINUTE_MS)

    assert links == [
        {
            "mesh_id": "m1", "from_node": 7, "to_node": 100, "source": "direct",
            "samples": 2, "snr_sum": 10.0, "first_seen": T0 + 1000, "last_seen": T0 + 2000,
        }
    ]
    assert agg.close(watermark=T0 + 2 * HOUR_MS + 2 * MINUTE_MS) == []


def test_rejected_nodes_and_a_gateway_hearing_itself_make_no_link():
    agg = MeshStatsAggregator(grace_ms=MINUTE_MS)
    agg.add(_event(rejected=True), T0)
    agg.add(_event(packet_id=2, node_id=100), T0)

    assert agg.close(watermark=T0 + HOUR_MS + 2 * MINUTE_MS) == []


def test_gateways_hearing_the_same_packet_are_paired_once_with_their_signal_difference():
    agg = MeshStatsAggregator()
    agg.add(_event(gateway_id=300, rx_snr=2.0, rx_rssi=-100), T0)
    agg.add(_event(gateway_id=100, rx_snr=6.0, rx_rssi=-90), T0 + 100)
    agg.add(_event(gateway_id=200, rx_snr=None, rx_rssi=None), T0 + 200)
    agg.add(_event(gateway_id=100, rx_snr=6.0, rx_rssi=-90), T0 + 300)  # the same gateway again

    pairs = _rows(agg, "mesh_gateway_pairs")
    assert pairs[(("gateway_a", "100"), ("gateway_b", "300"), ("mesh_id", "m1"))] == {
        "common_packets": 1, "signal_pairs": 1, "snr_diff_sum": 4.0, "rssi_diff_sum": 10.0,
    }
    assert pairs[(("gateway_a", "100"), ("gateway_b", "200"), ("mesh_id", "m1"))]["signal_pairs"] == 0
    assert len(pairs) == 3


def test_relays_are_counted_per_gateway_for_relayed_receptions_only():
    agg = MeshStatsAggregator()
    agg.add(_event(packet_id=1, hop_limit=2, relay_node=0x4D), T0)
    agg.add(_event(packet_id=2, relay_node=0x4D), T0)  # direct: the relay byte is the sender's
    agg.add(_event(packet_id=3, hop_start=0, hop_limit=0, relay_node=0x4D), T0)  # hops unknown

    assert _rows(agg, "mesh_relays") == {
        (("gateway_id", "100"), ("mesh_id", "m1"), ("relay", "77")): {"receptions": 1}
    }


def test_packet_types_are_counted_per_node_once_per_packet():
    agg = MeshStatsAggregator()
    agg.add(_event(gateway_id=100), T0)
    agg.add(_event(gateway_id=200), T0 + 100)
    agg.add(_event(packet_id=2, portnum=None), T0)
    agg.add(_event(packet_id=3, rejected=True), T0)

    assert _rows(agg, "mesh_node_ports") == {
        (("mesh_id", "m1"), ("node_id", "7"), ("portnum", "67")): {"packets": 1},
        (("mesh_id", "m1"), ("node_id", "7"), ("portnum", "unknown")): {"packets": 1},
    }


def _node_gateways(agg):
    return {dict(tags)["gateway_id"]: fields for tags, fields in _rows(agg, "mesh_node_gateways").items()}


def test_each_gateway_counts_a_nodes_packet_once_and_direct_if_heard_with_no_hop():
    agg = MeshStatsAggregator()
    agg.add(_event(gateway_id=100, rx_snr=6.0), T0)  # direct
    agg.add(_event(gateway_id=100, hop_limit=2, rx_snr=1.0), T0 + 300)  # the same packet relayed back
    agg.add(_event(gateway_id=200, hop_limit=2), T0 + 100)  # relayed only
    agg.add(_event(packet_id=2, gateway_id=200, hop_limit=2), T0 + 1000)  # relayed first...
    agg.add(_event(packet_id=2, gateway_id=200, rx_snr=4.0), T0 + 1200)  # ...then direct

    assert _node_gateways(agg) == {
        "100": {"packets": 1, "direct_packets": 1, "direct_snr_sum": 6.0},
        "200": {"packets": 2, "direct_packets": 1, "direct_snr_sum": 4.0},
    }


def _node_gateway_rows_by_hour(agg):
    return {
        (row["tags"]["gateway_id"], row["time"]): row["fields"]
        for row in agg.rows()
        if row["measurement"] == "mesh_node_gateways"
    }


def test_a_direct_reception_after_the_hour_counts_in_the_hour_the_packet_was_counted():
    agg = MeshStatsAggregator()
    agg.add(_event(hop_limit=2), T0 + HOUR_MS - 1000)  # relayed, last second of hour 0
    agg.add(_event(rx_snr=5.0), T0 + HOUR_MS + 1000)  # direct, hour 1, while hour 0 is open

    hour_0 = datetime.fromtimestamp(T0 / 1000, tz=timezone.utc)
    assert _node_gateway_rows_by_hour(agg) == {
        ("100", hour_0): {"packets": 1, "direct_packets": 1, "direct_snr_sum": 5.0}
    }


def test_a_direct_reception_within_the_dedup_window_counts_after_the_usual_close():
    agg = MeshStatsAggregator()
    agg.add(_event(hop_limit=2), T0 + HOUR_MS - 1000)
    agg.close(T0 + HOUR_MS + 2 * MINUTE_MS)  # past the grace, but hour 0 stays open for node gateways

    agg.add(_event(rx_snr=5.0), T0 + HOUR_MS + 3 * MINUTE_MS)

    hour_0 = datetime.fromtimestamp(T0 / 1000, tz=timezone.utc)
    assert _node_gateway_rows_by_hour(agg) == {
        ("100", hour_0): {"packets": 1, "direct_packets": 1, "direct_snr_sum": 5.0}
    }


def test_node_gateway_hours_close_once_the_dedup_window_has_passed():
    agg = MeshStatsAggregator()
    agg.add(_event(hop_limit=2), T0 + HOUR_MS - 1000)

    agg.close(T0 + HOUR_MS + 2 * MINUTE_MS)
    assert _node_gateway_rows_by_hour(agg) != {}

    agg.close(T0 + HOUR_MS + 12 * MINUTE_MS)
    assert _node_gateway_rows_by_hour(agg) == {}


def test_node_gateways_leave_out_mqtt_rejected_nodes_and_self_receptions():
    agg = MeshStatsAggregator()
    agg.add(_event(gateway_id=100, via_mqtt=True), T0)
    agg.add(_event(packet_id=2, rejected=True), T0)
    agg.add(_event(packet_id=3, gateway_id=7), T0)  # the node is its own gateway
    agg.add(_event(packet_id=4, gateway_id=None), T0)

    assert _node_gateways(agg) == {}


def test_a_direct_reception_without_signal_counts_the_packet_but_not_as_direct():
    agg = MeshStatsAggregator()
    agg.add(_event(rx_snr=None, rx_rssi=None), T0)

    assert _node_gateways(agg) == {"100": {"packets": 1, "direct_packets": 0, "direct_snr_sum": 0.0}}
