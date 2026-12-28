from mesh_things.timestamps import PAYLOAD, RECEIVED, RX_TIME, resolve_timestamp

RX_TIME_S = 1700000000


def test_the_payload_time_wins_when_plausible():
    event = {"rx_time": RX_TIME_S, "received_at": 1700000005000, "payload": {"time": 1699999000}}

    assert resolve_timestamp(event) == (1699999000, PAYLOAD)


def test_an_implausible_payload_time_falls_back_to_the_gateway():
    event = {"rx_time": RX_TIME_S, "received_at": 1700000005000, "payload": {"time": 12}}

    assert resolve_timestamp(event) == (RX_TIME_S, RX_TIME)


def test_a_time_well_after_the_arrival_is_passed_over():
    received = RX_TIME_S + 5
    for payload_time, rx_time, expected in (
        (received + 600, RX_TIME_S, (received + 600, PAYLOAD)),
        (received + 601, RX_TIME_S, (RX_TIME_S, RX_TIME)),
        (received + 601, received + 601, (received, RECEIVED)),
    ):
        event = {"rx_time": rx_time, "received_at": received * 1000, "payload": {"time": payload_time}}

        assert resolve_timestamp(event) == expected


def test_a_gateway_without_a_clock_falls_back_to_the_pipeline():
    event = {"rx_time": 0, "received_at": 1700000005999, "payload": {}}

    assert resolve_timestamp(event) == (1700000005, RECEIVED)


def test_an_event_without_a_reception_time_keeps_the_gateway_time():
    assert resolve_timestamp({"rx_time": RX_TIME_S}) == (RX_TIME_S, RX_TIME)
