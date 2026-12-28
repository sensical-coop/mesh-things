"""The time a decoded reading was taken, shared so that every consumer agrees on it."""

MIN_FEASIBLE_TIME = 1577836800  # 2020-01-01 in epoch (s)
# How far ahead of its arrival a time may be, for clocks that run a little fast.
MAX_CLOCK_AHEAD_SECONDS = 600

PAYLOAD = "payload"
RX_TIME = "rx_time"
RECEIVED = "received"


def resolve_timestamp(event: dict) -> tuple[int, str]:
    """Epoch seconds of a decoded event and where they came from.

    The payload's own time wins when it is plausible, because a device
    delivering stored history reports when each reading was taken, not when it
    was received. Then the time the gateway heard the packet, and last the time
    the pipeline received it, for a gateway without a clock. A time well after
    the event was received comes from a wrong clock and is passed over.
    """
    received_at = event.get("received_at")
    latest = received_at / 1000 + MAX_CLOCK_AHEAD_SECONDS if received_at else float("inf")
    payload_time = (event.get("payload") or {}).get("time")
    if payload_time and MIN_FEASIBLE_TIME < payload_time <= latest:
        return payload_time, PAYLOAD
    rx_time = event.get("rx_time") or 0
    if received_at and not MIN_FEASIBLE_TIME < rx_time <= latest:
        return received_at // 1000, RECEIVED
    return rx_time, RX_TIME
