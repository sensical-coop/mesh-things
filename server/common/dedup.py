"""Marks the later copies of a packet, so each reading is stored and acted on once.

One packet reaches the pipeline once per gateway that heard it, and again when relayed.
Every copy is still published, since topology and the traffic statistics need each
reception, but all copies after the first carry `"duplicate": true`. Whatever stores or
acts on readings (InfluxDB, the archive, sinks, postprocessing, pattern detection) skips
those.

The first copy of each (mesh, node, packet id) is remembered in Redis, so a restart does
not forget it. The key holds the Kafka position of that first copy: when the same record
is read again after a crash, it is recognised as the first copy rather than taken for a
later one, so a replay never hides a reading.
"""
import os

DUPLICATE = "duplicate"
KEY_PREFIX = "decode:seen"
# Copies of one packet arrive within seconds; an hour also covers a gateway that queued them.
DEFAULT_TTL_SECONDS = 3600


def is_duplicate(event: dict) -> bool:
    """Whether a decoded event is a later copy of a packet already published."""
    return bool(event.get(DUPLICATE))


def packet_key(event: dict) -> str | None:
    """The key a packet is remembered by, or None when it cannot be identified."""
    node_id, packet_id = event.get("node_id"), event.get("packet_id")
    if not packet_id or node_id is None:
        return None
    # node_id is only unique within a mesh; a packet outside any mesh is scoped to its channel.
    scope = event.get("mesh_id") or f"channel:{event.get('channel_id')}"
    return f"{KEY_PREFIX}:{scope}:{node_id}:{packet_id}"


class PacketDedup:
    """Marks decoded events that repeat a packet already seen."""

    def __init__(self, store, ttl_seconds: int | None = None):
        self.store = store
        self.ttl_seconds = ttl_seconds or int(os.environ.get("DECODE_CONSUMER__DEDUP_TTL_SECONDS") or DEFAULT_TTL_SECONDS)

    def mark(self, event: dict, source: str) -> bool:
        """Mark `event` as a duplicate if another record published its packet first.

        Args:
            event: The decoded event, changed in place.
            source: Where this record was read from, as "<topic>:<partition>:<offset>".

        Returns:
            Whether the event was marked as a duplicate.

        Raises:
            redis.ConnectionError, redis.TimeoutError: Redis is unavailable.
        """
        key = packet_key(event)
        if key is None:
            return False
        # One atomic call (Redis 7): claims the key, or returns the first copy's source,
        # so a key that expires in between can never let two copies through unmarked.
        first = self.store.set(key, source, nx=True, ex=self.ttl_seconds, get=True)
        duplicate = first is not None and first != source
        if duplicate:
            event[DUPLICATE] = True
        return duplicate

    def release(self, event: dict, source: str) -> None:
        """Give up the claim `source` holds on its packet, once its record failed to publish.

        Otherwise a copy that is then refused on retry, as when its gateway was withdrawn
        in between, would leave every other copy marked and acted on by nobody.

        Raises:
            redis.ConnectionError, redis.TimeoutError: Redis is unavailable.
        """
        key = packet_key(event)
        # One decoder owns the raw topic, so nothing claims the key between the two calls.
        if key is not None and self.store.get(key) == source:
            self.store.delete(key)
