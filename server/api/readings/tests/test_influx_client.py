"""Tests for influx route params"""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

from django.test import SimpleTestCase
from influxdb_client.client.flux_table import FluxRecord

from common.alarm_counts import ALARM_COUNTS_BUCKET, ALARMS_BUCKET, ALARMS_RETENTION_DAYS
from common.mesh_stats import MESH_STATS_BUCKET
from readings.influx_client import InfluxQueryClient

MESH_ID = "11111111-2222-3333-4444-555555555555"


class TimeseriesFluxTests(SimpleTestCase):
    def setUp(self):
        self.client = InfluxQueryClient.__new__(InfluxQueryClient)  # no real connection
        self.client.bucket = "telemetry"
        self.client._query_api = MagicMock()
        self.client._query_api.query.return_value = []

    def _flux(self, **overrides):
        kwargs = {
            "mesh_id": MESH_ID,
            "node_id": 123,
            "measurement": "environment_metrics",
            "field": None,
            "start": "-24h",
            "stop": "now()",
            "window": None,
            "agg": "mean",
        }
        kwargs.update(overrides)
        self.client.timeseries(**kwargs)
        return self.client._query_api.query.call_args.args[0]

    def test_the_query_follows_the_parameters(self):
        bookkeeping = 'not contains(value: r._field, set: ["packet_id", "timestamp_quality", "rx_time", "received_at"])'
        cases = [
            # parameters, fragments present, fragments absent
            ({}, ['from(bucket: "telemetry")', bookkeeping], ["aggregateWindow", "types.isType", 'import "types"']),
            ({"window": "6h"}, ["aggregateWindow(every: 6h, fn: mean, createEmpty: false)"], []),
            ({"window": "1h", "agg": "max"}, ["aggregateWindow(every: 1h, fn: max, createEmpty: false)"], []),
            ({"field": "temperature"}, ['r._field == "temperature"'], []),
            # A bookkeeping field can still be asked for by name.
            ({"field": "packet_id"}, ['r._field == "packet_id"'], ["not contains"]),
            ({"measurement": "alarms"}, [f'from(bucket: "{ALARMS_BUCKET}")'], []),
            ({"start": "2026-09-01", "stop": "2026-09-02T13:45:00Z"}, ["range(start: 2026-09-01T00:00:00Z, stop: 2026-09-02T13:45:00Z)"], []),
            ({"start": "2026-09-01"}, ["range(start: 2026-09-01T00:00:00Z, stop: now())"], []),
        ]
        for params, present, absent in cases:
            with self.subTest(params):
                flux = self._flux(**params)
                for fragment in present:
                    self.assertIn(fragment, flux)
                for fragment in absent:
                    self.assertNotIn(fragment, flux)

        # An invalid aggregate is refused before any query is sent.
        self.client._query_api.query.reset_mock()
        with self.assertRaises(ValueError):
            self._flux(window="1h", agg="drop")
        self.client._query_api.query.assert_not_called()

    def test_a_windowed_query_aggregates_numeric_fields_only(self):
        # Guards Flux's 'unsupported input type for mean aggregate: string'.
        flux = self._flux(window="6h")

        self.assertIn('import "types"', flux)
        self.assertIn('types.isType(v: r._value, type: "float")', flux)
        self.assertIn('types.isType(v: r._value, type: "int")', flux)
        self.assertLess(flux.index("types.isType"), flux.index("aggregateWindow"))

    def test_series_are_merged_across_gateways_and_read_once_except_alarms(self):
        for flux in (self._flux(), self._flux(window="1h")):
            # Merged per field, then deduplicated by time, and only then sorted or aggregated.
            group = flux.index('group(columns: ["_measurement", "_field"])')
            # Deduplicated by time: equal values at different times are separate readings.
            self.assertIn('|> unique(column: "_time")', flux)
            self.assertLess(group, flux.index("unique("))
            self.assertLess(group, flux.index('sort(columns: ["_time"])'))
            if "aggregateWindow" in flux:
                self.assertLess(flux.index("unique("), flux.index("aggregateWindow"))
        # Two channels can alarm on one packet; they are separate alarms, not copies.
        for flux in (self._flux(measurement="alarms"), self._flux(measurement="alarms", window="1h")):
            self.assertNotIn("unique(", flux)

    def test_latest_is_one_reading_per_field_from_the_right_bucket(self):
        self.client.latest(MESH_ID, 123, "device_metrics")
        flux = self.client._query_api.query.call_args.args[0]
        group = flux.index('group(columns: ["_measurement", "_field"])')
        self.assertLess(flux.index("last()"), group)
        self.assertIn("last()", flux[group:])
        # Bookkeeping fields are dropped after last(), so InfluxDB can still push last() down to storage.
        self.assertLess(flux.index("last()"), flux.index("not contains"))
        self.assertIn('not contains(value: r._field, set: ["packet_id", "timestamp_quality", "rx_time", "received_at"])', flux)

        self.client.latest(MESH_ID, 123, "alarms")
        self.assertIn(f'from(bucket: "{ALARMS_BUCKET}")', self.client._query_api.query.call_args.args[0])
        self.client._query_api.query.reset_mock()
        self.client.latest_all(MESH_ID, 123)
        buckets = [c.args[0].split('from(bucket: "')[1].split('"')[0] for c in self.client._query_api.query.call_args_list]
        self.assertEqual(buckets, ["telemetry", ALARMS_BUCKET])


class _FakeRecord:
    def __init__(self, values, field, value):
        self.values = values
        self._field = field
        self._value = value

    def get_field(self):
        return self._field

    def get_value(self):
        return self._value


class _FakeTable:
    def __init__(self, records):
        self.records = records


class DeviceMetricsTests(SimpleTestCase):
    """Flux filters and the derived ratios"""

    def setUp(self):
        self.client = InfluxQueryClient.__new__(InfluxQueryClient)
        self.client.bucket = "telemetry"
        self.client._query_api = MagicMock()

    def _quality_tables(self, channel="device_metrics.battery_level", **fields):
        values = {"completeness_ratio": 0.95, "observed": 190.0, "expected": 200.0, "largest_gap_seconds": 300.0}
        values.update(fields)
        return [_FakeTable([_FakeRecord({"channel": channel}, field, value)]) for field, value in values.items()]

    @staticmethod
    def _channel_table(channel, field, value):
        return _FakeTable([_FakeRecord({"channel": channel}, field, value)])

    def _alarm_tables(self, **counts):
        return [_FakeTable([_FakeRecord({"detector": detector}, "_value", count)]) for detector, count in counts.items()]

    def _range_hours(self, hours):
        return [_FakeTable([_FakeRecord({}, "_value", hours)])]

    def test_queries_quality_then_alarms_filtered_by_mesh_and_node(self):
        self.client._query_api.query.side_effect = [self._quality_tables(), self._alarm_tables(), [], []]

        self.client.device_metrics(MESH_ID, 123, "-1h", "now()")

        quality_flux, alarms_flux, _, _ = (c.args[0] for c in self.client._query_api.query.call_args_list)
        self.assertIn('r._measurement == "quality"', quality_flux)
        self.assertIn(f'r.mesh_id == "{MESH_ID}"', quality_flux)
        self.assertIn('r.node_id == "123"', quality_flux)
        self.assertIn('r._measurement == "alarms"', alarms_flux)
        self.assertIn(f'r.mesh_id == "{MESH_ID}"', alarms_flux)

    def test_points_ingested_sums_observed_across_channels(self):
        self.client._query_api.query.side_effect = [
            [
                self._channel_table("device_metrics.battery_level", "observed", 190.0),
                self._channel_table("environment_metrics.temperature", "observed", 80.0),
            ],
            self._alarm_tables(),
            [],
            [],
        ]

        result = self.client.device_metrics(MESH_ID, 123, "-1h", "now()")

        self.assertEqual(result["points_ingested"], 270.0)
        self.assertEqual({c["channel"] for c in result["channels"]}, {"device_metrics.battery_level", "environment_metrics.temperature"})

    def test_range_ratio_is_the_share_of_reported_hours_without_a_range_alarm(self):
        self.client._query_api.query.side_effect = [
            self._quality_tables(observed=200.0),
            self._alarm_tables(range=6, completeness=1),
            self._range_hours(6),
            self._range_hours(12),
        ]

        # 24 h asked for, but the device only reported in 12 of them.
        result = self.client.device_metrics(MESH_ID, 123, "-24h", "now()")

        self.assertEqual(result["alarms_by_detector"], {"range": 6, "completeness": 1})
        self.assertAlmostEqual(result["range_ratio"], 1 - 6 / 12)

    def test_range_ratio_is_none_when_the_device_did_not_report(self):
        self.client._query_api.query.side_effect = [[], [], [], []]

        result = self.client.device_metrics(MESH_ID, 123, "-1h", "now()")

        self.assertEqual(result["points_ingested"], 0)
        self.assertIsNone(result["range_ratio"])
        self.assertEqual(result["channels"], [])
        self.assertEqual(result["alarms_by_detector"], {})

    def test_a_recent_range_reads_each_alarm(self):
        self.client._query_api.query.side_effect = [[], [], [], []]

        self.client.device_metrics(MESH_ID, 123, "-30d", "now()")

        alarms_flux = self.client._query_api.query.call_args_list[1].args[0]
        self.assertIn(f'from(bucket: "{ALARMS_BUCKET}")', alarms_flux)
        self.assertIn("count()", alarms_flux)

    def test_a_range_reaching_past_the_retention_reads_the_daily_counts(self):
        self.client._query_api.query.side_effect = [[], [], [], []]

        self.client.device_metrics(MESH_ID, 123, "-31d", "now()")

        alarms_flux, range_flux, _ = (c.args[0] for c in self.client._query_api.query.call_args_list[1:])
        self.assertIn(f'from(bucket: "{ALARM_COUNTS_BUCKET}")', alarms_flux)
        self.assertIn('r._field == "alarms"', alarms_flux)
        self.assertIn('r._field == "hours_active"', range_flux)

    def test_an_absolute_range_is_placed_against_now(self):
        self.client._query_api.query.side_effect = [[], [], [], []]
        now = datetime(2026, 9, 29, tzinfo=timezone.utc)

        self.client.device_metrics(MESH_ID, 123, "2026-08-01", "2026-08-02", now=now)

        alarms_flux = self.client._query_api.query.call_args_list[1].args[0]
        self.assertIn(ALARM_COUNTS_BUCKET, alarms_flux)

    def test_invalid_mesh_id_is_rejected_before_querying(self):
        with self.assertRaises(ValueError):
            self.client.device_metrics("not-a-uuid", 123, "-1h", "now()")
        self.client._query_api.query.assert_not_called()


class DayRowsTests(SimpleTestCase):
    def setUp(self):
        self.client = InfluxQueryClient.__new__(InfluxQueryClient)
        self.client.bucket = "telemetry"
        self.client._query_api = MagicMock()

    @staticmethod
    def record(measurement, field, value, minute, node_id="7", **tags):
        values = {
            "result": "_result", "table": 0, "_measurement": measurement, "_field": field, "_value": value,
            "_time": datetime(2026, 9, 1, 13, minute, tzinfo=timezone.utc), "mesh_id": MESH_ID, "node_id": node_id,
            "gateway_id": "!aabbccdd", **tags,
        }
        return FluxRecord(table=0, values=values)

    def test_fields_of_one_time_and_node_share_a_row(self):
        self.client._query_api.query_stream.return_value = iter([
            self.record("environment_metrics", "temperature", 21.5, 5),
            self.record("environment_metrics", "relative_humidity", 40.0, 5),
            self.record("environment_metrics", "temperature", 22.0, 1, node_id="10"),
            self.record("nodeinfo", "user_id", "!0000000a", 0, node_id="10", long_name="Roof"),
        ])

        out = self.client.day_rows(MESH_ID, date(2026, 9, 1))

        env = out["environment_metrics"]
        self.assertEqual(env["fields"], ["relative_humidity", "temperature"])
        self.assertEqual(env["tags"], [])
        self.assertEqual(env["rows"], [
            {"time": "2026-09-01T13:01:00Z", "node_id": 10, "temperature": 22.0},
            {"time": "2026-09-01T13:05:00Z", "node_id": 7, "temperature": 21.5, "relative_humidity": 40.0},
        ])
        self.assertEqual(out["nodeinfo"]["tags"], ["long_name"])
        self.assertEqual(out["nodeinfo"]["rows"][0]["long_name"], "Roof")

    def test_the_protocol_a_reading_was_decoded_with_is_not_a_column(self):
        self.client._query_api.query_stream.return_value = iter([
            self.record("environment_metrics", "temperature", 21.5, 5, protocol="2.7"),
        ])

        env = self.client.day_rows(MESH_ID, date(2026, 9, 1))["environment_metrics"]

        self.assertEqual(env["tags"], [])
        self.assertNotIn("protocol", env["rows"][0])

    def test_the_query_covers_one_utc_day_without_quality(self):
        self.client._query_api.query_stream.return_value = iter([])

        self.client.day_rows(MESH_ID, date(2026, 9, 1), node_ids=[7, 10])

        flux = self.client._query_api.query_stream.call_args.args[0]
        self.assertIn("range(start: 2026-09-01T00:00:00Z, stop: 2026-09-02T00:00:00Z)", flux)
        self.assertIn('r._measurement != "quality"', flux)
        self.assertIn('(r.node_id == "7" or r.node_id == "10")', flux)


class MeshStatsTests(SimpleTestCase):
    """Flux shape and how the result tables are folded"""

    T0 = datetime(2026, 10, 1, tzinfo=timezone.utc)

    def setUp(self):
        self.client = InfluxQueryClient.__new__(InfluxQueryClient)
        self.client.bucket = "telemetry"
        self.client._query_api = MagicMock()

    def _table(self, *values):
        return _FakeTable([FluxRecord(table=0, values={"_time": self.T0, **v}) for v in values])

    def _run(self):
        self.client._query_api.query.side_effect = [
            [self._table({"portnum": "67", "_field": "packets", "_value": 3}, {"portnum": "67", "_field": "receptions", "_value": 6})],
            [self._table({"portnum": "67", "_value": 6})],
            [self._table({"node_id": "7", "_field": "packets", "_value": 3})],
            [self._table({"gateway_id": "100", "_field": "receptions", "_value": 6})],
            [self._table({"hops": "0", "_field": "packets", "_value": 3})],
            [self._table({"metric": "snr", "bucket": "5", "_field": "receptions", "_value": 6})],
            [self._table({"gateway_a": "100", "gateway_b": "200", "_field": "common_packets", "_value": 2})],
            [self._table({"gateway_id": "100", "relay": "77", "_field": "receptions", "_value": 4})],
            [self._table({"_value": 3})],
            [self._table({"_value": 1})],
            [self._table({"_field": "channel_utilization", "_value": 12.5})],
            [self._table({"_field": "channel_utilization", "_value": 40.0})],
            [self._table({"_field": "channel_utilization", "_value": 12.5})],
        ]
        result = self.client.mesh_stats(MESH_ID, "-24h", "2026-09-30T00:00:00Z", "15m", "1h")
        return result, [c.args[0] for c in self.client._query_api.query.call_args_list]

    def test_reads_traffic_per_minute_and_the_rest_from_whole_hours(self):
        _, queries = self._run()

        for flux in queries[:6]:
            self.assertIn(f'from(bucket: "{MESH_STATS_BUCKET}")', flux)
            self.assertIn(f'r.mesh_id == "{MESH_ID}"', flux)
        self.assertIn("range(start: -24h)", queries[0])
        self.assertIn("aggregateWindow(every: 15m, fn: sum, createEmpty: false)", queries[1])
        for flux in queries[2:10]:
            self.assertIn("range(start: 2026-09-30T00:00:00Z)", flux)
        self.assertIn('group(columns: ["metric", "bucket", "_field"])', queries[5])
        self.assertIn('group(columns: ["gateway_a", "gateway_b", "_field"])', queries[6])
        self.assertIn('group(columns: ["node_id"])', queries[8])
        self.assertIn('aggregateWindow(every: 1h, fn: sum, createEmpty: false, timeSrc: "_start")', queries[8])
        self.assertIn("r._value > 0", queries[8])
        self.assertIn('from(bucket: "telemetry")', queries[10])

    def test_folds_tables_by_their_tags(self):
        result, _ = self._run()

        self.assertEqual(
            result["traffic"],
            {"67": {"packets": 3, "receptions": 6, "points": [{"time": self.T0.isoformat(), "value": 6}]}},
        )
        self.assertEqual(result["nodes"], {"7": {"packets": 3}})
        self.assertEqual(result["gateways"], {"100": {"receptions": 6}})
        self.assertEqual(result["hops"], {"0": {"packets": 3}})
        self.assertEqual(result["signal"], {("snr", "5"): {"receptions": 6}})
        self.assertEqual(result["gateway_pairs"], {("100", "200"): {"common_packets": 2}})
        self.assertEqual(result["relays"], {("100", "77"): {"receptions": 4}})
        self.assertEqual(result["activity"]["nodes"], [{"time": self.T0.isoformat(), "value": 3}])
        self.assertEqual(result["airtime"]["channel_utilization"]["peak"], 40.0)

    def test_rejects_an_invalid_window_before_querying(self):
        with self.assertRaises(ValueError):
            self.client.mesh_stats(MESH_ID, "-24h", "2026-09-30T00:00:00Z", "15m) |> drop(", "1h")
        self.client._query_api.query.assert_not_called()


class HeardHoursTests(MeshStatsTests):
    def test_reads_the_hours_any_gateway_received_a_packet(self):
        self.client._query_api.query.side_effect = [[self._table({"_value": 2})]]

        self.assertEqual(self.client.heard_hours(MESH_ID, "2026-07-06T00:00:00Z"), [self.T0.isoformat()])
        flux = self.client._query_api.query.call_args.args[0]
        self.assertIn(f'from(bucket: "{MESH_STATS_BUCKET}")', flux)
        self.assertIn(f'r._measurement == "mesh_gateway_traffic" and r.mesh_id == "{MESH_ID}"', flux)
        self.assertIn("range(start: 2026-07-06T00:00:00Z)", flux)
        self.assertIn('every: 1h, fn: sum, createEmpty: false, timeSrc: "_start"', flux)

    def test_reads_the_hours_any_mesh_was_heard(self):
        self.client._query_api.query.side_effect = [[self._table({"_value": 9})]]

        self.assertEqual(self.client.received_hours("2026-09-30T13:00:00Z"), [self.T0.isoformat()])
        flux = self.client._query_api.query.call_args.args[0]
        self.assertIn('r._measurement == "mesh_gateway_traffic"', flux)
        self.assertIn("range(start: 2026-09-30T13:00:00Z)", flux)
        self.assertNotIn("mesh_id", flux)


class NodeTrafficTests(MeshStatsTests):
    def test_filters_every_query_to_the_node(self):
        self.client._query_api.query.side_effect = [
            [
                self._table({"portnum": "67", "_field": "packets", "_value": 3}, {"portnum": "67", "_field": "packets", "_value": 1}),
                self._table({"portnum": "3", "_field": "packets", "_value": 1}),
            ],
            [self._table({"node_id": "7", "_field": "packets", "_value": 5}, {"node_id": "7", "_field": "receptions", "_value": 9})],
            [self._table({"node_id": "7", "_field": "packets", "_value": 5})],
            [
                self._table({"gateway_id": "100", "_field": "packets", "_value": 4}),
                self._table({"gateway_id": "100", "_field": "direct_packets", "_value": 2}),
                self._table({"gateway_id": "100", "_field": "direct_snr_sum", "_value": 13.0}),
                self._table({"gateway_id": "200", "_field": "packets", "_value": 1}),
            ],
        ]

        result = self.client.node_traffic(MESH_ID, 7, "2026-09-30T00:00:00Z", "6h")

        queries = [c.args[0] for c in self.client._query_api.query.call_args_list]
        self.assertEqual(len(queries), 4)
        for flux in queries:
            self.assertIn('r.node_id == "7"', flux)
        self.assertIn('group(columns: ["portnum", "_field"])', queries[0])
        self.assertIn('aggregateWindow(every: 6h, fn: sum, createEmpty: false, timeSrc: "_start")', queries[0])
        self.assertIn('r._measurement == "mesh_node_gateways"', queries[3])
        self.assertIn('r._field == "packets" or r._field == "direct_packets" or r._field == "direct_snr_sum"', queries[3])
        point = lambda value: [{"time": self.T0.isoformat(), "value": value}]  # noqa: E731
        # Every total is its series summed: one read, so they cannot disagree.
        self.assertEqual(
            result["ports"], {"67": {"packets": 4, "points": point(3) + point(1)}, "3": {"packets": 1, "points": point(1)}}
        )
        self.assertEqual(result["totals"], {"packets": 5, "receptions": 9})
        self.assertEqual(result["points"], point(5))
        self.assertEqual(
            result["gateways"],
            {
                "100": {"packets": 4, "direct_packets": 2, "snr_mean": 6.5, "snr": point(6.5)},
                "200": {"packets": 1, "direct_packets": 0, "snr_mean": None, "snr": []},
            },
        )


class AlarmListFluxTests(SimpleTestCase):
    """One alarm per row, from the alarms bucket, with the filters asked for."""

    def setUp(self):
        self.client = InfluxQueryClient.__new__(InfluxQueryClient)
        self.client.bucket = "telemetry"
        self.client._query_api = MagicMock()
        self.client._query_api.query.return_value = []
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)

    def flux(self, **kwargs):
        self.client.alarms(MESH_ID, "-24h", "now()", now=self.now, **kwargs)
        return self.client._query_api.query.call_args.args[0]

    def test_the_mesh_newest_first_from_the_alarms_bucket(self):
        flux = self.flux()

        self.assertIn(f'from(bucket: "{ALARMS_BUCKET}")', flux)
        self.assertIn(f'r.mesh_id == "{MESH_ID}"', flux)
        self.assertNotIn("r.node_id", flux)
        self.assertIn('sort(columns: ["_time", "node_id", "detector", "channel", "source", "repeat", "rule_id"], desc: true)', flux)
        self.assertIn("limit(n: 100)", flux)
        self.assertIn("range(start: -24h, stop: now())", flux)

    def test_a_start_older_than_the_retention_is_brought_forward_to_it(self):
        flux = self.flux_from("-400d")

        oldest = self.now - timedelta(days=ALARMS_RETENTION_DAYS)
        self.assertIn(f"range(start: {oldest:%Y-%m-%dT%H:%M:%S.%f}Z, stop: now())", flux)

    def flux_from(self, start):
        self.client.alarms(MESH_ID, start, "now()", now=self.now)
        return self.client._query_api.query.call_args.args[0]

    def test_a_range_that_ended_before_the_retention_has_no_alarms(self):
        self.assertEqual(self.client.alarms(MESH_ID, "-60d", "-45d", now=self.now), ([], None))
        self.client._query_api.query.assert_not_called()

    def test_alarm_days_counts_kept_alarms_and_reads_older_days_from_the_daily_counts(self):
        def day(month, number, count):
            return _FakeTable([_FakeRecord({"_time": datetime(2026, month, number, tzinfo=timezone.utc)}, "_value", count)])

        self.client._query_api.query.side_effect = [[day(12, 24, 2)], [day(9, 1, 7), day(9, 2, 0)]]
        listed_since = datetime(2026, 11, 25, tzinfo=timezone.utc)

        days = self.client.alarm_days(MESH_ID, datetime(2025, 12, 19, tzinfo=timezone.utc), listed_since)

        # The second of September only had a silence going on, which is not an alarm raised.
        self.assertEqual(days, [(date(2026, 9, 1), 7), (date(2026, 12, 24), 2)])
        kept, counted = (call.args[0] for call in self.client._query_api.query.call_args_list)
        self.assertIn(f'from(bucket: "{ALARMS_BUCKET}")', kept)
        self.assertIn("range(start: 2026-11-25T00:00:00.000000Z)", kept)
        self.assertIn('r._field == "message"', kept)
        # Each count carries the day it covers, not the midnight that closes it.
        self.assertIn('timeSrc: "_start"', kept)
        self.assertIn(f'from(bucket: "{ALARM_COUNTS_BUCKET}")', counted)
        self.assertIn("stop: 2026-11-25T00:00:00.000000Z", counted)
        self.assertIn(f'r.mesh_id == "{MESH_ID}"', counted)

    def test_the_filters_narrow_the_query(self):
        flux = self.flux(node_id=7, detector="range", channel="environment_metrics.temperature", repeats=False, limit=5)

        self.assertIn('r.node_id == "7"', flux)
        self.assertIn('r.detector == "range"', flux)
        self.assertIn('r.channel == "environment_metrics.temperature"', flux)
        self.assertIn("not exists r.repeat", flux)
        self.assertIn("limit(n: 5)", flux)

    def test_before_pages_back_within_the_range(self):
        flux = self.flux(before="2026-12-24T09:30:00Z")

        self.assertIn("stop: 2026-12-24T09:30:00.000000Z", flux)

    def test_before_keeps_fractional_seconds(self):
        flux = self.flux(before="2026-12-24T09:30:00.900000Z")

        self.assertIn("stop: 2026-12-24T09:30:00.900000Z", flux)

    def test_an_unsafe_channel_or_cursor_is_refused(self):
        for bad in [{"channel": 'x" or true or "'}, {"before": "yesterday"}, {"before": "2026-12-24T09:30:00Z~x"}]:
            with self.subTest(bad), self.assertRaises(ValueError):
                self.flux(**bad)

    def alarm(self, hour, node, second=0):
        return FluxRecord(table=0, values={
            "_time": datetime(2026, 12, 24, hour, 0, second, tzinfo=timezone.utc), "node_id": str(node),
            "detector": "range", "message": "out of range",
        })

    def test_a_full_page_gives_a_cursor_that_counts_the_alarms_already_given_at_its_time(self):
        self.client._query_api.query.return_value = [_FakeTable([self.alarm(11, 1), self.alarm(10, 3), self.alarm(10, 2)])]

        rows, cursor = self.client.alarms(MESH_ID, "-24h", "now()", limit=2, now=self.now)

        self.assertEqual([row["node_id"] for row in rows], [1, 3])
        self.assertEqual(cursor, "2026-12-24T10:00:00.000000Z~1")

    def test_a_cursor_includes_its_time_and_passes_over_the_alarms_already_given(self):
        # Two alarms at 10:00 fill pages of one: the second page skips the first of them.
        self.client._query_api.query.return_value = [_FakeTable([self.alarm(10, 3), self.alarm(10, 2)])]

        rows, cursor = self.client.alarms(
            MESH_ID, "-24h", "now()", before="2026-12-24T10:00:00.000000Z~1", limit=1, now=self.now,
        )

        flux = self.client._query_api.query.call_args.args[0]
        self.assertIn("stop: 2026-12-24T10:00:00.000001Z", flux)
        self.assertIn("limit(n: 2)", flux)
        self.assertEqual([row["node_id"] for row in rows], [2])
        self.assertEqual(cursor, "2026-12-24T10:00:00.000000Z~2")

    def test_a_cursor_takes_any_count_it_may_have_given(self):
        self.flux(before="2026-12-24T10:00:00.000000Z~250000", limit=1)

        self.assertIn("limit(n: 250001)", self.client._query_api.query.call_args.args[0])

    def test_a_page_that_is_not_full_has_no_cursor(self):
        self.client._query_api.query.return_value = [_FakeTable([self.alarm(10, 3)])]

        rows, cursor = self.client.alarms(MESH_ID, "-24h", "now()", limit=2, now=self.now)

        self.assertEqual(len(rows), 1)
        self.assertIsNone(cursor)

    def test_records_become_rows(self):
        absence = FluxRecord(table=0, values={
            "_time": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc), "node_id": "7", "detector": "absence",
            "message": "silent for 2h", "source": "batch",
        })
        repeat = FluxRecord(table=0, values={
            "_time": datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc), "node_id": "7", "detector": "range",
            "channel": "environment_metrics.temperature", "value": 41.5, "message": "above 40", "repeat": "true",
            "rule_id": "r1", "severity": "critical",
        })
        self.client._query_api.query.return_value = [_FakeTable([absence, repeat])]

        (first, second), _ = self.client.alarms(MESH_ID, "-24h", "now()")

        self.assertEqual(
            first,
            {"time": "2026-12-24T10:00:00+00:00", "node_id": 7, "channel": None, "detector": "absence",
             "rule_id": None, "severity": None, "value": None, "message": "silent for 2h", "source": "batch",
             "repeat": False},
        )
        self.assertEqual((second["rule_id"], second["severity"]), ("r1", "critical"))
        self.assertEqual((second["channel"], second["value"], second["repeat"], second["source"]),
                         ("environment_metrics.temperature", 41.5, True, None))
