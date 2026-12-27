from datetime import datetime, timedelta, timezone

from django.core.cache import cache
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, OpenApiTypes, extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

import mesh_things
from mesh_things.channels import (
    channel_name,
    measurement_of,
    origin_of_measurement,
    payload_kind_of_measurement,
    split_channel,
)
from mesh_things.influx_query import duration_seconds
from mesh_things.portnums import portnum_name
from common.alarm_counts import ALARMS_RETENTION_DAYS
from common.mesh_stats import UNKNOWN
from registry.models import Device, visible_meshes_for
from .influx_client import get_client
from .measurement_catalog import get_measurement_types
from .serializers import (
    AlarmListResponseSerializer,
    MeshAlarmDaysResponseSerializer,
    DeviceQualityResponseSerializer,
    LatestReadingsResponseSerializer,
    MeshStatsResponseSerializer,
    MeshUptimeResponseSerializer,
    NodeTrafficResponseSerializer,
    ReadingsResponseSerializer,
)

_TIME_FORMS = (
    "a relative duration such as `-24h`, a date such as `2026-09-01`, or a "
    "timestamp such as `2026-09-01T13:45:00Z`"
)


def _query(name, description, **kwargs):
    return OpenApiParameter(name, OpenApiTypes.STR, OpenApiParameter.QUERY, description=description, **kwargs)


RANGE_PARAMS = [
    _query("start", f"Start of the range, as {_TIME_FORMS}.", default="-1h"),
    _query("stop", "End of the range, in the same forms as `start`, or `now()`.", default="now()"),
]

READINGS_PARAMS = RANGE_PARAMS + [
    _query(
        "payload_kind",
        "Family to read, for example `telemetry:environment_metrics`. Returns "
        "every channel in it. Required unless `channel` is given.",
    ),
    _query(
        "channel",
        "A single channel, for example `environment_metrics.temperature`. "
        "Takes precedence over `payload_kind`.",
    ),
    _query("window", "Bucket size to downsample into, for example `6h`. Off by default."),
    _query(
        "agg",
        "Aggregate applied to each bucket. Applies only when `window` is set.",
        enum=["mean", "max", "min", "last", "first", "sum", "count"],
        default="mean",
    ),
]

LATEST_PARAMS = [
    _query(
        "payload_kind",
        "Restrict to one family, for example `telemetry:environment_metrics`. "
        "Defaults to every one.",
    ),
    _query("lookback", f"Earliest time to search for a value, as {_TIME_FORMS}.", default="-30d"),
]

# latest_all returns a different body from the single-family case, so the schema
# advertises both rather than picking one.
LATEST_RESPONSE = OpenApiResponse(
    response=LatestReadingsResponseSerializer,
    description=(
        "With `payload_kind`, the `payload_kind`/`series` body the timeseries "
        "route returns. Without it, a flat `readings` list covering every channel."
    ),
)


class ReadingsAPIView(APIView):
    """Base for the reading endpoints."""

    permission_classes = [IsAuthenticated]


def _as_channels(measurement: str, series: list[dict]) -> list[dict]:
    """Storage speaks measurement/field; the API speaks channel."""
    return [{"channel": f"{measurement}.{s['field']}", "points": s["points"]} for s in series]


def _require_visible_mesh(request, mesh_id) -> None:
    """Reject a mesh the caller may not read, without revealing whether it exists.

    Readable means their own or public, and only public without credentials.
    """
    if request.user.is_superuser:
        return
    if not visible_meshes_for(request.user).filter(pk=mesh_id).exists():
        raise NotFound("Device not found")


def _resolve_device_uuid(request, device_uuid) -> tuple[str, int]:
    if request.user.is_authenticated:
        resolved = request.user.devices_by_uuid.get(str(device_uuid))
    else:
        resolved = (
            Device.objects.filter(pk=device_uuid, is_allowed=True, mesh__is_public=True)
            .values_list("mesh_id", "device_id")
            .first()
        )
        if resolved is not None:
            resolved = (str(resolved[0]), resolved[1])
    if resolved is None:
        raise NotFound("Device not found")
    return resolved


class HealthView(APIView):
    """Report whether the service and the timeseries database are reachable."""

    # Infra probe, not sensitive data.
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []

    @extend_schema(
        responses={
            200: OpenApiResponse(description="Both the service and InfluxDB are reachable."),
            503: OpenApiResponse(description="InfluxDB is unreachable."),
        }
    )
    def get(self, request):
        try:
            if not get_client().ping():
                raise RuntimeError("InfluxDB ping returned false")
        except Exception as e:
            return Response({"detail": f"InfluxDB unavailable: {e}"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"status": "ok"})


class ReadingsView(ReadingsAPIView):
    """Return a device's readings for one measurement over a time range.

    Each point's bookkeeping fields, `packet_id`, `timestamp_quality`, `rx_time` and
    `received_at`, are not readings and are left out unless one is asked for with
    `channel`.
    Downsampling covers numeric fields only, so text fields are also left out
    whenever `window` is set.

    Args:
        payload_kind: Family to read, for example `telemetry:environment_metrics`.
            Returns every channel in it. Required unless `channel` is given.
        channel: A single channel, for example `environment_metrics.temperature`.
            Takes precedence over `payload_kind`.
        start: Start of the range, as a relative duration such as `-24h`, a date
            such as `2026-09-01`, or a timestamp such as `2026-09-01T13:45:00Z`.
            Defaults to `-1h`.
        stop: End of the range, in the same forms as `start`, or `now()`.
            Defaults to `now()`.
        window: Bucket size to downsample into, for example `6h`. Off by default.
        agg: Aggregate applied to each bucket, one of `mean`, `max`, `min`,
            `last`, `first`, `sum` or `count`. Defaults to `mean` and applies
            only when `window` is set.
    """

    @extend_schema(parameters=READINGS_PARAMS, responses=ReadingsResponseSerializer)
    def get(self, request, mesh_id, node_id):
        _require_visible_mesh(request, mesh_id)
        params = request.query_params
        payload_kind, channel = params.get("payload_kind"), params.get("channel")
        if not payload_kind and not channel:
            raise ValidationError("payload_kind or channel is required")
        try:
            if channel:
                measurement, field = split_channel(channel)
            else:
                measurement, field = measurement_of(payload_kind), None
            series = get_client().timeseries(
                mesh_id,
                node_id,
                measurement,
                field,
                params.get("start", "-1h"),
                params.get("stop", "now()"),
                params.get("window"),
                params.get("agg", "mean"),
            )
        except ValueError as e:
            raise ValidationError(str(e))
        body = {
            "mesh_id": mesh_id,
            "node_id": node_id,
            "payload_kind": payload_kind or payload_kind_of_measurement(measurement),
            "series": _as_channels(measurement, series),
        }
        return Response(ReadingsResponseSerializer(body).data)


class LatestView(ReadingsAPIView):
    """Return a device's most recent readings.

    Without `payload_kind`, every channel the device has reported comes back in
    one call, each annotated with its unit from the measurement catalog. A
    device on a public mesh is readable without credentials.

    Args:
        payload_kind: Restrict to one family, for example
            `telemetry:environment_metrics`. Defaults to every one.
        lookback: Earliest time to search for a value, as a relative duration, a
            date or a timestamp. Defaults to `-30d`.
    """

    permission_classes = [AllowAny]

    @extend_schema(parameters=LATEST_PARAMS, responses={200: LATEST_RESPONSE})
    def get(self, request, mesh_id, node_id):
        _require_visible_mesh(request, mesh_id)
        params = request.query_params
        payload_kind = params.get("payload_kind")
        lookback = params.get("lookback", "-30d")
        try:
            if payload_kind:
                measurement = measurement_of(payload_kind)
                series = get_client().latest(mesh_id, node_id, measurement, lookback=lookback)
                body = {
                    "mesh_id": mesh_id,
                    "node_id": node_id,
                    "payload_kind": payload_kind,
                    "series": _as_channels(measurement, series),
                }
                return Response(ReadingsResponseSerializer(body).data)
            readings = get_client().latest_all(mesh_id, node_id, lookback=lookback)
        except ValueError as e:
            raise ValidationError(str(e))

        catalog = get_measurement_types()
        decorated = []
        for reading in readings:
            channel = channel_name(reading["measurement"], reading["field"])
            meta = catalog.get(channel, {})
            decorated.append(
                {
                    # The catalog is authoritative; a channel with no row yet
                    # still gets the namespace storage dropped.
                    "payload_kind": meta.get("payload_kind")
                    or payload_kind_of_measurement(reading["measurement"]),
                    "field_name": meta.get("field_name") or reading["field"],
                    "channel": channel,
                    "value": reading["value"],
                    "time": reading["time"],
                    "unit": meta.get("unit"),
                    "quantity_kind": meta.get("quantity_kind"),
                    "vocabulary_uri": meta.get("vocabulary_uri"),
                    "origin": origin_of_measurement(reading["measurement"]),
                }
            )
        body = {"mesh_id": mesh_id, "node_id": node_id, "readings": decorated}
        return Response(LatestReadingsResponseSerializer(body).data)


class QualityView(ReadingsAPIView):
    """Return data-quality figures for a device over a time range.

    Covers the number of readings recorded, alarms raised per detector, the
    share of the hours the device reported in that stayed within its
    configured ranges, and how complete each channel was. Figures stay empty
    until the quality checks have run for the device.

    Alarms are kept one by one for 30 days. A range reaching further back is
    answered from daily counts, so it is rounded to whole days and does not
    include the current day.

    Args:
        start: Start of the range, as a relative duration such as `-24h`, a date
            such as `2026-09-01`, or a timestamp such as `2026-09-01T13:45:00Z`.
            Defaults to `-1h`.
        stop: End of the range, in the same forms as `start`, or `now()`.
            Defaults to `now()`.
    """

    @extend_schema(parameters=RANGE_PARAMS, responses=DeviceQualityResponseSerializer)
    def get(self, request, mesh_id, node_id):
        _require_visible_mesh(request, mesh_id)
        params = request.query_params
        start = params.get("start", "-1h")
        stop = params.get("stop", "now()")
        try:
            metrics = get_client().device_metrics(mesh_id, node_id, start, stop)
        except ValueError as e:
            raise ValidationError(str(e))
        body = {"mesh_id": mesh_id, "node_id": node_id, "start": start, "stop": stop, **metrics}
        return Response(DeviceQualityResponseSerializer(body).data)


# Range -> bucket size, so every range yields at most a few hundred points per series.
MESH_STATS_RANGES = {"1h": "1m", "24h": "15m", "7d": "1h", "30d": "6h"}
# Node and gateway counts are hourly, so their series cannot be finer than that.
ACTIVITY_WINDOWS = {"1h": "1h", "24h": "1h", "7d": "1d", "30d": "1d"}
NODE_TRAFFIC_WINDOWS = {"1h": "1h", "24h": "1h", "7d": "6h", "30d": "1d"}
MESH_STATS_TOP_PAIRS = 30
MESH_STATS_TOP_RELAYS = 50
MESH_STATS_TOP_NODES = 20
MESH_STATS_CACHE_SECONDS = 60


def _registrations(mesh_id) -> dict[int, str]:
    """Registration ID of every node registered on the mesh, by node number."""
    rows = Device.objects.filter(mesh_id=mesh_id, is_allowed=True).values_list("device_id", "id")
    return {node: str(pk) for node, pk in rows}


def _hourly_start(range_: str, now: datetime) -> datetime:
    """The whole hour on or before the start of the range, where hourly figures begin."""
    since = now - timedelta(seconds=duration_seconds(f"-{range_}"))
    return since.replace(minute=0, second=0, microsecond=0)


def _int_or_none(value: str) -> int | None:
    return None if value == UNKNOWN else int(value)


UPTIME_DAYS = 90
HOUR = timedelta(hours=1)
# An hour is written a few minutes after it ends, so a missing one means nothing before then.
HOUR_WRITE_DELAY = timedelta(minutes=5)
# 53 weeks, so a year of whole weeks fits whatever day today is.
ALARM_DAYS = 371


def _is_over(hour: datetime, now: datetime) -> bool:
    """Whether an hour has ended and been written, so that hearing nothing in it is a silence."""
    return hour + HOUR + HOUR_WRITE_DELAY <= now


def _heard_hours(mesh_id: str, now: datetime) -> set[datetime]:
    """Start of each hour of the last `UPTIME_DAYS` UTC days in which a gateway of the mesh received a packet."""
    since = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=UPTIME_DAYS - 1)
    return {datetime.fromisoformat(t) for t in get_client().heard_hours(mesh_id, since.strftime("%Y-%m-%dT%H:%M:%SZ"))}


def _silences(heard: set[datetime], since: datetime, now: datetime) -> list[dict]:
    """Runs of whole hours since `since` in which a mesh heard before then or later was not heard."""
    silent = []
    hour = max(since, min(heard, default=now))
    while _is_over(hour, now):
        if hour not in heard:
            silent.append(hour)
        hour += HOUR
    if not silent:
        return []
    received = {
        datetime.fromisoformat(t) for t in get_client().received_hours(silent[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
    }
    runs: list[dict] = []
    for hour in silent:
        receiving = hour in received
        if runs and runs[-1]["stop"] == hour and runs[-1]["server_receiving"] == receiving:
            runs[-1]["stop"] = hour + HOUR
        else:
            runs.append({"start": hour, "stop": hour + HOUR, "server_receiving": receiving})
    return runs


def _with_zeros(points: list[dict], first_heard: datetime, since: datetime, window: str, now: datetime) -> list[dict]:
    """The points with a 0 for each bucket nothing was counted in since the mesh was first heard."""
    step = duration_seconds(window)

    def bucket(at: datetime) -> datetime:
        return datetime.fromtimestamp(at.timestamp() // step * step, timezone.utc)

    # By bucket, since the first point may be stamped at `since` rather than at its bucket's start.
    filled = {bucket(datetime.fromisoformat(point["time"])): point for point in points}
    start = bucket(max(since, first_heard))
    while _is_over(max(start, since), now):
        filled.setdefault(start, {"time": max(start, since).isoformat(), "value": 0})
        start += timedelta(seconds=step)
    return [filled[start] for start in sorted(filled)]


def _mesh_stats(mesh_id, range_, now: datetime) -> dict:
    window = MESH_STATS_RANGES[range_]
    hourly_start = _hourly_start(range_, now)
    raw = get_client().mesh_stats(
        mesh_id, f"-{range_}", hourly_start.strftime("%Y-%m-%dT%H:%M:%SZ"), window, ACTIVITY_WINDOWS[range_]
    )
    hours_heard = _heard_hours(mesh_id, now)
    activity = raw["activity"]
    if hours_heard:
        activity = {
            kind: _with_zeros(points, min(hours_heard), hourly_start, ACTIVITY_WINDOWS[range_], now)
            for kind, points in activity.items()
        }

    traffic = sorted(
        (
            {
                "portnum": _int_or_none(portnum),
                "name": portnum_name(_int_or_none(portnum)),
                "packets": int(row.get("packets", 0)),
                "receptions": int(row.get("receptions", 0)),
                "points": row["points"],
            }
            for portnum, row in raw["traffic"].items()
        ),
        key=lambda t: -t["receptions"],
    )
    totals = {
        field: int(sum(row.get(field, 0) for row in raw["traffic"].values()))
        for field in ("packets", "receptions", "bytes", "rejected_packets")
    }
    totals["decoded_packets"] = totals["packets"] - int(raw["traffic"].get(UNKNOWN, {}).get("packets", 0))

    sent = {int(node): row for node, row in raw["nodes"].items() if row.get("packets")}
    busiest = sorted(sent.items(), key=lambda item: (-item[1]["packets"], item[0]))[:MESH_STATS_TOP_NODES]
    gateway_rows = {int(gateway): row for gateway, row in raw["gateways"].items()}
    registered = _registrations(mesh_id)
    nodes = [
        {
            "node_id": node,
            "device_uuid": registered.get(node),
            "packets": int(row.get("packets", 0)),
            "receptions": int(row.get("receptions", 0)),
        }
        for node, row in busiest
    ]
    gateway_total = sum(row.get("receptions", 0) for row in gateway_rows.values())
    gateways = []
    for gateway, row in sorted(gateway_rows.items(), key=lambda item: -item[1].get("receptions", 0)):
        heard = row.get("signal_receptions", 0)
        gateways.append(
            {
                "node_id": gateway,
                "device_uuid": registered.get(gateway),
                "receptions": int(row.get("receptions", 0)),
                "share": row.get("receptions", 0) / gateway_total if gateway_total else 0.0,
                "direct_receptions": int(row.get("direct_receptions", 0)),
                "rx_snr_mean": row.get("rx_snr_sum", 0) / heard if heard else None,
                "rx_rssi_mean": row.get("rx_rssi_sum", 0) / heard if heard else None,
            }
        )

    hops = sorted(
        ({"hops": _int_or_none(h), "packets": int(row.get("packets", 0))} for h, row in raw["hops"].items()),
        key=lambda h: (h["hops"] is None, h["hops"] or 0),
    )
    signal = {"snr": [], "rssi": []}
    for (metric, bucket), row in raw["signal"].items():
        if metric in signal:
            signal[metric].append({"bucket": float(bucket), "receptions": int(row.get("receptions", 0))})
    for buckets in signal.values():
        buckets.sort(key=lambda b: b["bucket"])

    gateway_pairs = sorted(
        (
            {
                "gateway_a": int(a),
                "gateway_b": int(b),
                "device_uuid_a": registered.get(int(a)),
                "device_uuid_b": registered.get(int(b)),
                "common_packets": int(row.get("common_packets", 0)),
                "snr_diff_mean": row["snr_diff_sum"] / row["signal_pairs"] if row.get("signal_pairs") else None,
                "rssi_diff_mean": row["rssi_diff_sum"] / row["signal_pairs"] if row.get("signal_pairs") else None,
            }
            for (a, b), row in raw["gateway_pairs"].items()
        ),
        key=lambda p: -p["common_packets"],
    )[:MESH_STATS_TOP_PAIRS]
    by_last_byte: dict[int, list[dict]] = {}
    for node, uuid in sorted(registered.items()):
        by_last_byte.setdefault(node & 0xFF, []).append({"node_id": node, "device_uuid": uuid})
    relays = sorted(
        (
            {
                "gateway_id": int(gateway),
                "device_uuid": registered.get(int(gateway)),
                "relay": int(relay),
                "receptions": int(row.get("receptions", 0)),
                "candidates": by_last_byte.get(int(relay), []),
            }
            for (gateway, relay), row in raw["relays"].items()
        ),
        key=lambda r: -r["receptions"],
    )[:MESH_STATS_TOP_RELAYS]

    airtime = [
        {"channel": channel_name("device_metrics", field), **values}
        for field, values in sorted(raw["airtime"].items())
    ]
    utilization = raw["airtime"].get("channel_utilization", {})
    return {
        "mesh_id": mesh_id,
        "range": range_,
        "window": window,
        "activity_window": ACTIVITY_WINDOWS[range_],
        "hourly_start": hourly_start,
        "generated_at": now,
        "summary": {
            **totals,
            "receptions_per_packet": totals["receptions"] / totals["packets"] if totals["packets"] else None,
            "active_nodes": len(sent),
            "channel_utilization_mean": utilization.get("mean"),
            "channel_utilization_peak": utilization.get("peak"),
        },
        "traffic": traffic,
        "airtime": airtime,
        "nodes": nodes,
        "gateways": gateways,
        "hops": hops,
        "signal": signal,
        "gateway_pairs": gateway_pairs,
        "relays": relays,
        "activity": activity,
        "silences": _silences(hours_heard, hourly_start, now),
    }


class MeshStatsView(ReadingsAPIView):
    """Return traffic and congestion figures for a mesh over a fixed range.

    Counts every packet the mesh's registered gateways hear, including text
    messages, routing traffic and packets that could not be decrypted. A packet
    heard by several gateways is one packet and several receptions. Packets from
    nodes the owner rejected count towards the totals but are never listed as
    nodes. Channel utilization and airtime are the figures the nodes report
    about themselves.

    Busiest nodes, gateways, hops, signal, gateway pairs, relays and activity
    are kept per hour, so they start at `hourly_start`, the whole hour on or
    before the start of the range. Figures from the last few minutes are still
    being counted and may grow.

    Activity is 0 where nothing was counted. `silences` lists the whole hours in
    which none of the mesh's gateways delivered a packet, not even their own, so
    a 0 there does not show that the nodes were quiet. With `server_receiving`
    true, the server received packets from other meshes during those hours,
    which points to this mesh's gateways, their connection, or the mesh being
    paused. With it false, no packet from any mesh was recorded, so there is no
    telling whether the mesh or the server was down. Both start once the mesh
    was first heard within the last 90 days, and leave out the current hour
    until it has been heard or is over.

    Gateway pairs compare gateways that heard the same packets. Relays say which
    nodes passed packets on to each gateway; the firmware reports only the last
    byte of a relay's node number, so each comes with the registered nodes it
    could be.

    Results are computed at most once a minute per mesh and range, so a repeated
    call within that minute returns the same figures. A public mesh is readable
    without credentials.

    Args:
        range: Period to cover, ending now. One of `1h`, `24h`, `7d` or `30d`.
            Defaults to `24h`.
    """

    permission_classes = [AllowAny]

    @extend_schema(
        parameters=[_query("range", "Period to cover, ending now.", enum=list(MESH_STATS_RANGES), default="24h")],
        responses=MeshStatsResponseSerializer,
    )
    def get(self, request, mesh_id):
        _require_visible_mesh(request, mesh_id)
        range_ = request.query_params.get("range", "24h")
        if range_ not in MESH_STATS_RANGES:
            raise ValidationError(f"range must be one of {', '.join(MESH_STATS_RANGES)}")
        # The version in the key keeps a body cached before a release from being served after it.
        key = f"mesh-stats:{mesh_things.__version__}:{mesh_id}:{range_}"
        body = cache.get(key)
        if body is None:
            body = MeshStatsResponseSerializer(_mesh_stats(str(mesh_id), range_, datetime.now(timezone.utc))).data
            cache.set(key, body, MESH_STATS_CACHE_SECONDS)
        return Response(body)


def _mesh_uptime(mesh_id: str, now: datetime) -> dict:
    heard = _heard_hours(mesh_id, now)
    days: dict = {}
    hour = min(heard, default=now)
    while hour < now:
        if hour in heard or _is_over(hour, now):
            day = days.setdefault(hour.date(), {"date": hour.date(), "hours_heard": 0, "hours": 0})
            day["hours"] += 1
            day["hours_heard"] += hour in heard
        hour += HOUR
    return {"mesh_id": mesh_id, "generated_at": now, "days": list(days.values())}


class MeshUptimeView(ReadingsAPIView):
    """Return how many hours of each of the last 90 days a mesh was heard.

    An hour counts as heard when at least one of the mesh's gateways received a
    packet in it. Days are UTC. The figures start at the first hour heard within
    the 90 days, and earlier days are left out: there is no telling a mesh that
    was silent then from one that did not exist or whose history is no longer
    kept. The current hour counts only once it has been heard. A mesh not heard
    at all has no days.

    Results are computed at most once a minute per mesh. A public mesh is
    readable without credentials.
    """

    permission_classes = [AllowAny]

    @extend_schema(responses=MeshUptimeResponseSerializer)
    def get(self, request, mesh_id):
        _require_visible_mesh(request, mesh_id)
        key = f"mesh-uptime:{mesh_things.__version__}:{mesh_id}"
        body = cache.get(key)
        if body is None:
            body = MeshUptimeResponseSerializer(_mesh_uptime(str(mesh_id), datetime.now(timezone.utc))).data
            cache.set(key, body, MESH_STATS_CACHE_SECONDS)
        return Response(body)


def _node_traffic(mesh_id: str, node_id: int, range_: str, now: datetime) -> dict:
    hourly_start = _hourly_start(range_, now)
    window = NODE_TRAFFIC_WINDOWS[range_]
    raw = get_client().node_traffic(mesh_id, node_id, hourly_start.strftime("%Y-%m-%dT%H:%M:%SZ"), window)
    ports = sorted(
        (
            {"portnum": _int_or_none(portnum), "name": portnum_name(_int_or_none(portnum)), **port}
            for portnum, port in raw["ports"].items()
        ),
        key=lambda p: -p["packets"],
    )
    gateway_ids = [int(gateway_id) for gateway_id in raw["gateways"]]
    # The response is cached for every caller, so only allowed gateways are named.
    registered = dict(
        Device.objects.filter(mesh_id=mesh_id, device_id__in=gateway_ids, is_allowed=True).values_list("device_id", "id")
    )
    gateways = sorted(
        (
            {"gateway_id": int(gateway_id), "gateway_uuid": registered.get(int(gateway_id)), **gateway}
            for gateway_id, gateway in raw["gateways"].items()
        ),
        key=lambda g: -g["packets"],
    )
    return {
        "mesh_id": mesh_id,
        "node_id": node_id,
        "range": range_,
        "window": window,
        "hourly_start": hourly_start,
        "packets": int(raw["totals"].get("packets", 0)),
        "receptions": int(raw["totals"].get("receptions", 0)),
        "ports": ports,
        "points": raw["points"],
        "gateways": gateways,
    }


class NodeTrafficView(ReadingsAPIView):
    """Return how much a node transmitted over a fixed range, and of which kinds of packet.

    Counts every packet the mesh's gateways heard from the node, including ones
    that could not be decrypted (`portnum` null). Kept per hour, so the range
    starts at `hourly_start`, the whole hour on or before its start. Each kind
    of packet carries its own series per `window` alongside the total, so a
    chart can be stacked by kind.

    `gateways` lists the gateways that heard the node over the air, most
    packets first: how many of its packets each heard, how many of those with
    no hop in between, and the mean SNR of those direct receptions, overall
    and per `window`. A packet that does not report its hop count, as sent by
    older firmware, is counted but never as direct. Receptions forwarded
    through MQTT are not counted. The instance records the gateway figures
    from the hour it started offering them, so a range reaching further back
    shows them for part of it only. A device on a public mesh is readable
    without credentials.

    Args:
        range: Period to cover, ending now. One of `1h`, `24h`, `7d` or `30d`.
            Defaults to `24h`.
    """

    permission_classes = [AllowAny]

    @extend_schema(
        parameters=[_query("range", "Period to cover, ending now.", enum=list(NODE_TRAFFIC_WINDOWS), default="24h")],
        responses=NodeTrafficResponseSerializer,
    )
    def get(self, request, mesh_id, node_id):
        _require_visible_mesh(request, mesh_id)
        range_ = request.query_params.get("range", "24h")
        if range_ not in NODE_TRAFFIC_WINDOWS:
            raise ValidationError(f"range must be one of {', '.join(NODE_TRAFFIC_WINDOWS)}")
        key = f"node-traffic:{mesh_things.__version__}:{mesh_id}:{node_id}:{range_}"
        body = cache.get(key)
        if body is None:
            body = NodeTrafficResponseSerializer(
                _node_traffic(str(mesh_id), int(node_id), range_, datetime.now(timezone.utc))
            ).data
            cache.set(key, body, MESH_STATS_CACHE_SECONDS)
        return Response(body)


class DeviceTrafficView(NodeTrafficView):
    # Published as the operation description, so callers by registration ID see the same caveats.
    __doc__ = NodeTrafficView.__doc__

    @extend_schema(
        parameters=[_query("range", "Period to cover, ending now.", enum=list(NODE_TRAFFIC_WINDOWS), default="24h")],
        responses=NodeTrafficResponseSerializer,
    )
    def get(self, request, device_uuid):
        mesh_id, node_id = _resolve_device_uuid(request, device_uuid)
        return super().get(request, mesh_id, node_id)


ALARM_PAGE = 100
ALARM_PAGE_MAX = 500
ALARM_PARAMS = [
    _query("start", f"Start of the range, as {_TIME_FORMS}.", default="-24h"),
    _query("stop", "End of the range, in the same forms as `start`, or `now()`.", default="now()"),
    _query("detector", "Only alarms from this detector, for example `range` or `absence`."),
    _query("channel", "Only alarms on this channel, for example `environment_metrics.temperature`."),
    _query("repeats", "`true` (the default) or `false` to leave out the re-raises of a condition already alarmed."),
    _query("before", "Only alarms raised before this time, or the previous page's `next_before` for the next page."),
    OpenApiParameter(
        "limit", OpenApiTypes.INT, OpenApiParameter.QUERY,
        description=f"Number of alarms to return, up to {ALARM_PAGE_MAX}.", default=ALARM_PAGE,
    ),
]


def _alarm_page(request, mesh_id, node_id=None) -> Response:
    params = request.query_params
    start = params.get("start", "-24h")
    stop = params.get("stop", "now()")
    repeats = params.get("repeats", "true")
    if repeats not in ("true", "false"):
        raise ValidationError({"repeats": "Must be true or false."})
    try:
        limit = int(params.get("limit", ALARM_PAGE))
    except ValueError:
        raise ValidationError({"limit": "Must be a number."})
    if not 1 <= limit <= ALARM_PAGE_MAX:
        raise ValidationError({"limit": f"Must be between 1 and {ALARM_PAGE_MAX}."})
    try:
        rows, next_before = get_client().alarms(
            str(mesh_id), start, stop, node_id=node_id, detector=params.get("detector"),
            channel=params.get("channel"), repeats=repeats == "true", before=params.get("before"), limit=limit,
        )
    except ValueError as e:
        raise ValidationError(str(e))
    registrations = _registrations(mesh_id)
    for row in rows:
        row["device_uuid"] = registrations.get(row["node_id"])
    body = {
        "mesh_id": str(mesh_id),
        "node_id": node_id,
        "start": start,
        "stop": stop,
        "alarms": rows,
        "next_before": next_before,
    }
    return Response(AlarmListResponseSerializer(body).data)


class MeshAlarmsView(ReadingsAPIView):
    """List the alarms raised on a mesh, newest first.

    Each alarm is the moment a detector found a condition, or raised it again
    while it held, not when it cleared, so this shows what fired rather than
    what is active now. Alarms are kept one by one for 30 days, and older ones
    are not listed. A public mesh's alarms are readable without credentials,
    like its readings.

    Args:
        start: Start of the range, as a relative duration such as `-24h`, a date
            such as `2026-09-01`, or a timestamp. Defaults to `-24h`.
        stop: End of the range, in the same forms as `start`, or `now()`.
            Defaults to `now()`.
        detector: Only alarms from this detector, for example `range`.
        channel: Only alarms on this channel, for example
            `environment_metrics.temperature`.
        repeats: `false` leaves out the re-raises of a condition already
            alarmed, so a condition that holds for hours is one alarm. Defaults
            to `true`.
        before: Only alarms raised before this time. Pass the previous page's
            `next_before` to read further back.
        limit: Number of alarms to return, up to 500. Defaults to 100.
    """

    permission_classes = [AllowAny]

    @extend_schema(parameters=ALARM_PARAMS, responses=AlarmListResponseSerializer)
    def get(self, request, mesh_id):
        _require_visible_mesh(request, mesh_id)
        return _alarm_page(request, mesh_id)


def _mesh_alarm_days(mesh_id: str, now: datetime) -> dict:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # The day the retention starts in has already lost some of its alarms.
    listed_since = today - timedelta(days=ALARMS_RETENTION_DAYS - 1)
    days = get_client().alarm_days(mesh_id, today - timedelta(days=ALARM_DAYS - 1), listed_since)
    return {
        "mesh_id": mesh_id,
        "generated_at": now,
        "listed_since": listed_since.date(),
        "days": [{"date": day, "alarms": alarms} for day, alarms in days],
    }


class MeshAlarmDaysView(ReadingsAPIView):
    """Return how many alarms were raised on a mesh on each of the last 371 days.

    Days are UTC and only those with an alarm are listed. An alarm raised again
    while its condition held counts each time, as in the mesh's alarms. From
    `listed_since` on, a day left out had no alarms. Before it only daily
    counts are kept, so a day left out had none or was never counted.

    Results are computed at most once a minute per mesh. A public mesh is
    readable without credentials.
    """

    permission_classes = [AllowAny]

    @extend_schema(responses=MeshAlarmDaysResponseSerializer)
    def get(self, request, mesh_id):
        _require_visible_mesh(request, mesh_id)
        key = f"mesh-alarm-days:{mesh_things.__version__}:{mesh_id}"
        body = cache.get(key)
        if body is None:
            body = MeshAlarmDaysResponseSerializer(_mesh_alarm_days(str(mesh_id), datetime.now(timezone.utc))).data
            cache.set(key, body, MESH_STATS_CACHE_SECONDS)
        return Response(body)


class DeviceAlarmsView(ReadingsAPIView):
    """List the alarms raised on one device, newest first, addressed by its registration ID.

    Each alarm is the moment a detector found a condition, or raised it again
    while it held, not when it cleared. Alarms are kept one by one for 30 days.
    A device on a public mesh is readable without credentials.

    Args:
        start: Start of the range, as a relative duration such as `-24h`, a date
            such as `2026-09-01`, or a timestamp. Defaults to `-24h`.
        stop: End of the range, in the same forms as `start`, or `now()`.
            Defaults to `now()`.
        detector: Only alarms from this detector, for example `absence`.
        channel: Only alarms on this channel, for example
            `environment_metrics.temperature`.
        repeats: `false` leaves out the re-raises of a condition already
            alarmed. Defaults to `true`.
        before: Only alarms raised before this time. Pass the previous page's
            `next_before` to read further back.
        limit: Number of alarms to return, up to 500. Defaults to 100.
    """

    permission_classes = [AllowAny]

    @extend_schema(parameters=ALARM_PARAMS, responses=AlarmListResponseSerializer)
    def get(self, request, device_uuid):
        mesh_id, node_id = _resolve_device_uuid(request, device_uuid)
        return _alarm_page(request, mesh_id, node_id)


class DeviceQualityView(QualityView):
    """Data-quality figures for a device, addressed by its registration ID."""

    @extend_schema(parameters=RANGE_PARAMS, responses=DeviceQualityResponseSerializer)
    def get(self, request, device_uuid):
        mesh_id, node_id = _resolve_device_uuid(request, device_uuid)
        return super().get(request, mesh_id, node_id)


class DeviceReadingsView(ReadingsView):
    """Readings over a time range, addressed by the device's registration ID.

    Each point's bookkeeping fields, `packet_id`, `timestamp_quality`, `rx_time` and
    `received_at`, are not readings and are left out unless one is asked for with
    `channel`.
    Downsampling covers numeric fields only, so text fields are also left out
    whenever `window` is set.
    """

    @extend_schema(parameters=READINGS_PARAMS, responses=ReadingsResponseSerializer)
    def get(self, request, device_uuid):
        mesh_id, node_id = _resolve_device_uuid(request, device_uuid)
        return super().get(request, mesh_id, node_id)


class DeviceLatestView(LatestView):
    """Most recent readings, addressed by the device's registration ID.

    A device on a public mesh is readable without credentials. Rejected
    registrations are not.
    """

    @extend_schema(parameters=LATEST_PARAMS, responses={200: LATEST_RESPONSE})
    def get(self, request, device_uuid):
        mesh_id, node_id = _resolve_device_uuid(request, device_uuid)
        return super().get(request, mesh_id, node_id)
