"""GET /devices: filters as `operator:values`, ordering, and opt-in pages."""
from datetime import timedelta

from django.utils import timezone

from registry.models import Device, DevicePostprocessing, Mesh

from .helpers import RegistryTestCase


class DeviceListTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.create_owner()
        self.mesh = self.create_mesh(self.owner, channel_id="A")
        self.other_mesh = self.create_mesh(self.owner, channel_id="B")
        now = timezone.now()
        rows = [
            # node, mesh, gateway, name, label, short name, heard minutes ago, discovered minutes ago
            (1, self.mesh, True, "Hilltop", None, "HILL", 5, 60),
            (2, self.mesh, False, None, "barn", None, None, 30),
            (3, self.mesh, False, None, None, None, 1, 90),
            (0x19BA4462, self.other_mesh, True, "Valley", None, "VAL", 20, 120),
        ]
        self.devices = {}
        for node, mesh, gateway, name, label, short_name, heard, discovered in rows:
            create = self.create_gateway if gateway else self.create_node
            uuid = create(self.owner, mesh, device_id=node)["uuid"]
            Device.objects.filter(pk=uuid).update(
                name=name, label=label, short_name=short_name,
                last_seen=now - timedelta(minutes=heard) if heard is not None else None,
                discovered_at=now - timedelta(minutes=discovered),
            )
            self.devices[node] = uuid

    def nodes(self, **params):
        resp = self.client.get("/devices", params, **self.auth_headers(self.owner))
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        return [d["node_id"] for d in (body["results"] if isinstance(body, dict) else body)]


class FilterTests(DeviceListTestCase):
    def test_each_filter_takes_its_operators_and_a_bare_value(self):
        Device.objects.filter(pk=self.devices[2]).update(archive_enabled=True, is_allowed=False)
        DevicePostprocessing.objects.create(device_id=self.devices[3], blueprint_version=self._blueprint_version())
        mesh, other = self.mesh["id"], self.other_mesh["id"]
        hexed = 0x19BA4462
        cases = [
            ({"mesh_id": mesh}, [2, 1, 3]),
            ({"mesh_id": f"is:{mesh}"}, [2, 1, 3]),
            ({"mesh_id": f"is_not:{mesh}"}, [hexed]),
            ({"mesh_id": f"is_any_of:{mesh}|{other}"}, [2, 1, hexed, 3]),
            ({"mesh_id": f"is_not_any_of:{mesh}|{other}"}, []),
            ({"is_gateway": "true"}, [1, hexed]),
            ({"is_gateway": "is_not:true"}, [2, 3]),
            ({"is_allowed": "is:false"}, [2]),
            ({"archive_enabled": "true"}, [2]),
            ({"has_postprocessing": "is:true"}, [3]),
            ({"has_postprocessing": "is_not:true"}, [2, 1, hexed]),
            ({"is_gateway": "true", "mesh_id": f"is_not:{other}"}, [1]),
        ]
        for params, expected in cases:
            with self.subTest(params):
                self.assertEqual(self.nodes(ordering="name", **params), expected)

    def test_search_matches_names_and_the_node_number(self):
        hexed = 0x19BA4462
        cases = [
            ("hill", [1]),
            ("contains:ALLE", [hexed]),
            ("starts_with:ba", [2]),
            ("ends_with:top", [1]),
            ("is:val", [hexed]),
            ("not_contains:hill", [2, hexed, 3]),
            ("is_not:barn", [1, hexed, 3]),
            ("3", [3]),
            ("!19ba4462", [hexed]),
        ]
        for value, expected in cases:
            with self.subTest(value):
                self.assertEqual(self.nodes(search=value, ordering="name"), expected)

    def test_malformed_filters_are_refused_naming_the_field(self):
        cases = [
            ("is_gateway", "maybe"),
            ("is_gateway", "contains:true"),
            ("mesh_id", "not-a-uuid"),
            ("mesh_id", "is:"),
            ("is_allowed", "is:true|false"),
            ("telemetry_variant", "has_some_of:00000000-0000-0000-0000-000000000000"),
            ("search", "has_any_of:hill"),
        ]
        for field, value in cases:
            with self.subTest(f"{field}={value}"):
                resp = self.client.get("/devices", {field: value}, **self.auth_headers(self.owner))
                self.assertEqual(resp.status_code, 400)
                self.assertIn(field, resp.json())

    def _blueprint_version(self):
        from registry.models import BlueprintVersion, PostprocessingBlueprint

        blueprint = PostprocessingBlueprint.objects.create(name="b", owner_id=self.owner["id"])
        return BlueprintVersion.objects.create(blueprint=blueprint, number=1)


class OrderingTests(DeviceListTestCase):
    def test_each_ordering_puts_empty_values_last_in_either_direction(self):
        hexed = 0x19BA4462
        cases = [
            # The shown name, ignoring case: the node's name, else its label. Unnamed devices come last.
            ("name", [2, 1, hexed, 3]),
            ("-name", [hexed, 1, 2, 3]),
            # Never heard since discovery sorts by when it was discovered.
            ("last_seen", [2, hexed, 1, 3]),
            ("-last_seen", [3, 1, hexed, 2]),
            ("node_id", [1, 2, 3, hexed]),
            ("-node_id", [hexed, 3, 2, 1]),
        ]
        for ordering, expected in cases:
            with self.subTest(ordering):
                self.assertEqual(self.nodes(ordering=ordering), expected)
        resp = self.client.get("/devices", {"ordering": "firmware"}, **self.auth_headers(self.owner))
        self.assertEqual(resp.status_code, 400)

    def test_ties_break_on_the_uuid_so_pages_never_overlap(self):
        Device.objects.filter(pk__in=self.devices.values()).update(name="Same", label=None)

        pages = [self.nodes(ordering="name", limit=1, offset=offset) for offset in range(4)]

        self.assertEqual(sorted(n for page in pages for n in page), sorted(self.devices))


class PageTests(DeviceListTestCase):
    def test_a_page_holds_its_slice_and_the_total_after_the_filters(self):
        resp = self.client.get("/devices", {"limit": 2, "offset": 1, "ordering": "node_id"}, **self.auth_headers(self.owner))

        self.assertEqual(resp.json(), {"results": resp.json()["results"], "count": 4})
        self.assertEqual([d["node_id"] for d in resp.json()["results"]], [2, 3])
        filtered = self.client.get("/devices", {"limit": 1, "is_gateway": "true"}, **self.auth_headers(self.owner)).json()
        self.assertEqual(filtered["count"], 2)
        # Without limit the whole list comes back as before.
        self.assertEqual(len(self.client.get("/devices", **self.auth_headers(self.owner)).json()), 4)

    def test_the_count_leaves_out_what_a_viewer_may_not_see(self):
        Mesh.objects.filter(pk=self.mesh["id"]).update(is_public=True)
        Device.objects.filter(pk=self.devices[2]).update(is_allowed=False)
        viewer = self.create_owner(name="Viewer", email="viewer@example.com")

        page = self.client.get("/devices", {"limit": 10}, **self.auth_headers(viewer)).json()

        self.assertEqual((page["count"], sorted(d["node_id"] for d in page["results"])), (2, [1, 3]))

    def test_invalid_pages_are_refused(self):
        for params in ({"limit": 0}, {"limit": 501}, {"limit": "x"}, {"limit": 5, "offset": -1}, {"offset": 5}):
            with self.subTest(params):
                self.assertEqual(self.client.get("/devices", params, **self.auth_headers(self.owner)).status_code, 400)
