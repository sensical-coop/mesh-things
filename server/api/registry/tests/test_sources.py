import json
import uuid
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from registry import broker_hosts
from registry.models import Mesh, Owner, Source, TermsKind
from registry.terms import VERSIONS

from .helpers import MESH_TERMS, RegistryTestCase

OWN_BROKER = {"REGISTRY__EMQX_API_URL": "https://mqtt.sensical.es:18084/api/v5"}


class SourceTestCase(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.operator = self.create_owner(name="Operator", email="operator@example.com")
        self.promote_to_operator(self.operator)

    def post(self, owner=None, **fields):
        body = {"server": "r.example.org:1883", "topic": "msh/#", "terms_version": VERSIONS[TermsKind.SOURCE], **fields}
        return self.client.post("/sources", body, format="json", **self.auth_headers(owner or self.operator))


class SourceTests(SourceTestCase):
    def test_an_operator_creates_a_source_with_its_bridge_and_never_sees_the_password_again(self):
        source = self.create_source(self.operator, username="u", password="hunter2")

        self.assertEqual((source["created_by_id"], source["status"]), (self.operator["id"], "connected"))
        self.assertEqual(str(self.fake_emqx.apply_source.call_args.args[0].id), source["id"])
        for body in (source, self.client.get(f"/sources/{source['id']}", **self.auth_headers(self.operator)).json(),
                     self.client.get("/sources", **self.auth_headers(self.operator)).json()[0]):
            self.assertNotIn("password", body)
        self.assertEqual(Source.objects.get(pk=source["id"]).password, "hunter2")

    def test_an_operator_works_on_their_own_sources_and_a_superuser_on_all(self):
        other = self.create_owner(name="Other operator", email="other-op@example.com")
        self.promote_to_operator(other)
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        mine = self.create_source(self.operator)
        theirs = self.create_source(other)
        self.fake_emqx.reset_mock()

        listed = self.client.get("/sources", **self.auth_headers(self.operator)).json()
        self.assertEqual([s["id"] for s in listed], [mine["id"]])
        url = f"/sources/{theirs['id']}"
        for method, body in (("get", None), ("put", {"label": "x"}), ("delete", None)):
            with self.subTest(method):
                resp = getattr(self.client, method)(url, body, format="json", **self.auth_headers(self.operator))
                self.assertEqual(resp.status_code, 404)
        self.fake_emqx.apply_source.assert_not_called()
        self.fake_emqx.delete_source.assert_not_called()
        everything = self.client.get("/sources", **self.auth_headers(admin)).json()
        self.assertEqual({s["id"] for s in everything}, {mine["id"], theirs["id"]})
        self.assertEqual(self.post(admin).status_code, 201)

    def test_invalid_servers_and_topics_are_refused(self):
        own = {"mqtt.sensical.es": ["2.29.16.246"], "alias.example.org": ["2.29.16.246"]}
        env = {**OWN_BROKER, "MQTT_BRIDGE__BROKER": "bridge.example.org", "REGISTRY__SINKS_BROKER": "sinks.example.org:8884"}
        cases = [
            ("no port", {"server": "r.example.org"}),
            ("port out of range", {"server": "r.example.org:99999"}),
            ("QoS 2", {"qos": 2}),
            ("a shared subscription", {"topic": "$share/g/msh/#"}),
            ("a $SYS topic", {"topic": "$SYS/#"}),
            ("our own broker", {"server": "MQTT.sensical.es:8883"}),
            ("our own broker by address", {"server": "2.29.16.246:8883"}),
            ("our own broker by alias", {"server": "alias.example.org:1883"}),
            ("the bridge's broker", {"server": "bridge.example.org:8883"}),
            ("the sinks' broker", {"server": "sinks.example.org:1883"}),
            ("everything, blocked by default", {"topic": "#"}),
            # Topics that would read back what sources and sinks republish.
            *[(f"topic {t}", {"topic": t}) for t in ("+/#", "+/+/LongFast/#", "mt-sources/#", "mt-sources-sinks/abc/#", "mt-sources-dev/x/#")],
        ]
        with patch.dict("os.environ", env), patch.object(broker_hosts, "resolve", side_effect=lambda h: own.get(h, [])):
            for label, fields in cases:
                with self.subTest(label):
                    self.assertEqual(self.post(**fields).status_code, 400)
            self.fake_emqx.apply_source.assert_not_called()
            self.assertEqual(self.post(topic="test/#").status_code, 201)

    @override_settings(SOURCES_BLOCKED_BROKERS=["*.meshtastic.org", "blocked.example.org:1883"],
                       SOURCES_BLOCKED_TOPICS=["#", "msh/#"])
    def test_the_blocklists_apply_on_create_and_update(self):
        for fields, status in [
            ({"server": "MQTT.meshtastic.org:1883", "topic": "test/#"}, 400),
            ({"server": "blocked.example.org:1883", "topic": "test/#"}, 400),
            ({"server": "blocked.example.org:8883", "topic": "test/#"}, 201),
            ({"topic": " msh/# "}, 400),
            ({"topic": "msh/EU_868/#"}, 201),
        ]:
            with self.subTest(fields):
                self.assertEqual(self.post(**fields).status_code, status)
        source = self.post(topic="msh/EU_868/#").json()

        with override_settings(SOURCES_BLOCKED_TOPICS=["msh/EU_868/#"]):
            resp = self.client.put(f"/sources/{source['id']}", {"topic": "msh/EU_868/#"}, format="json", **self.auth_headers(self.operator))
        self.assertEqual(resp.status_code, 400)


class SourceBridgeTests(SourceTestCase):
    """EMQX's bridge follows the row, and a failed broker call leaves the row as it was."""

    def setUp(self):
        super().setUp()
        self.source = self.create_source(self.operator, topic="msh/old/#")
        self.fake_emqx.apply_source.reset_mock()
        self.url = f"/sources/{self.source['id']}"

    def test_updating_and_deleting_reach_the_bridge(self):
        resp = self.client.put(self.url, {"topic": "msh/US/#"}, format="json", **self.auth_headers(self.operator))
        self.assertEqual(self.fake_emqx.apply_source.call_args.args[0].topic, "msh/US/#")
        self.assertEqual(resp.json()["topic"], "msh/US/#")

        self.assertEqual(self.client.delete(self.url, **self.auth_headers(self.operator)).status_code, 204)
        self.fake_emqx.delete_source.assert_called_once_with(self.source["id"])
        self.assertFalse(Source.objects.exists())

    def test_a_broker_failure_keeps_the_row_as_it_was(self):
        self.fake_emqx.apply_source.side_effect = [RuntimeError("emqx down"), None]
        resp = self.client.put(self.url, {"topic": "msh/new/#"}, format="json", **self.auth_headers(self.operator))
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(Source.objects.get().topic, "msh/old/#")
        # The old bridge is applied again.
        self.assertEqual(self.fake_emqx.apply_source.call_count, 2)
        self.assertEqual(self.fake_emqx.apply_source.call_args.args[0].topic, "msh/old/#")

        self.fake_emqx.delete_source.side_effect = RuntimeError("emqx down")
        self.assertEqual(self.client.delete(self.url, **self.auth_headers(self.operator)).status_code, 502)
        self.assertTrue(Source.objects.exists())

        self.fake_emqx.apply_source.side_effect = RuntimeError("emqx down")
        self.assertEqual(self.post(topic="msh/other/#").status_code, 502)
        self.assertEqual(Source.objects.count(), 1)

    def test_a_source_with_meshes_cannot_be_deleted(self):
        mesh = self.create_mesh(self.operator)
        self.client.put(f"/meshes/{mesh['id']}", {"source_id": self.source["id"]}, format="json", **self.auth_headers(self.operator))

        self.assertEqual(self.client.delete(self.url, **self.auth_headers(self.operator)).status_code, 409)
        self.fake_emqx.delete_source.assert_not_called()

    def test_the_status_is_unknown_without_a_broker_or_when_it_is_unreachable(self):
        self.fake_emqx.reset_mock()
        with patch("registry.emqx_client.emqx_configured", return_value=False), patch("registry.views.log") as log:
            listed = self.client.get("/sources", **self.auth_headers(self.operator)).json()
            detail = self.client.get(self.url, **self.auth_headers(self.operator)).json()
        self.assertEqual((listed[0]["status"], detail["status"]), ("unknown", "unknown"))
        # Without a broker nothing is asked, and nothing logged.
        self.fake_emqx.source_statuses.assert_not_called()
        self.fake_emqx.source_status.assert_not_called()
        log.warning.assert_not_called()

        self.fake_emqx.source_status.side_effect = RuntimeError("emqx down")
        self.assertEqual(self.client.get(self.url, **self.auth_headers(self.operator)).json()["status"], "unknown")


class SourceRestartTests(SourceTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.create_source(self.operator)
        self.fake_emqx.apply_source.reset_mock()

    def restart(self, owner):
        return self.client.post(f"/sources/{self.source['id']}/restart", **self.auth_headers(owner))

    def test_restarting_reapplies_the_bridge_then_resubscribes(self):
        resp = self.restart(self.operator)

        self.assertEqual(resp.json()["status"], "connected")
        self.assertEqual(str(self.fake_emqx.apply_source.call_args.args[0].id), self.source["id"])
        self.fake_emqx.restart_source.assert_called_once_with(self.source["id"])
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        self.assertEqual(self.restart(admin).status_code, 200)

    def test_a_restart_is_refused_for_another_operator_a_paused_source_or_a_broker_error(self):
        other = self.create_owner(name="Second operator", email="op2@example.com")
        self.promote_to_operator(other)
        self.assertEqual(self.restart(other).status_code, 404)

        self.fake_emqx.restart_source.side_effect = RuntimeError("emqx down")
        self.assertEqual(self.restart(self.operator).status_code, 502)
        self.fake_emqx.reset_mock()
        Source.objects.filter(pk=self.source["id"]).update(paused_at=timezone.now())
        self.assertEqual(self.restart(self.operator).status_code, 409)
        self.fake_emqx.apply_source.assert_not_called()

    def test_the_command_restarts_by_id_lists_without_one_and_refuses_what_it_cannot_restart(self):
        call_command("restart_source", self.source["id"], stdout=StringIO())
        self.fake_emqx.restart_source.assert_called_once_with(self.source["id"])
        self.fake_emqx.source_message_count.return_value = 42
        out = StringIO()
        call_command("restart_source", stdout=out)
        self.assertIn(f"{self.source['id']}  connected", out.getvalue())
        self.assertIn("messages=42", out.getvalue())

        self.fake_emqx.reset_mock()
        Source.objects.filter(pk=self.source["id"]).update(paused_at=timezone.now())
        for source_id in (str(uuid.uuid4()), "not-a-uuid", self.source["id"]):
            with self.subTest(source_id), self.assertRaises(CommandError):
                call_command("restart_source", source_id)
        self.fake_emqx.restart_source.assert_not_called()


class MeshSourceTests(SourceTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.create_source(self.operator)
        self.member = self.create_owner(name="Member", email="member@example.com")

    def create_on(self, owner, source_id):
        return self.client.post(
            "/meshes", {**MESH_TERMS, "channel_id": "LongFast", "psk_b64": "AQ==", "source_id": source_id},
            format="json", **self.auth_headers(owner),
        )

    def set_source(self, mesh, source_id, **fields):
        return self.client.put(
            f"/meshes/{mesh['id']}", {"source_id": source_id, **fields}, format="json", **self.auth_headers(self.operator)
        )

    def test_only_its_operator_or_a_superuser_puts_a_mesh_on_a_source(self):
        other = self.create_owner(name="Other operator", email="op2@example.com")
        self.promote_to_operator(other)
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        cases = [("its operator", self.operator, 201), ("a superuser", admin, 201), ("another operator", other, 400), ("a member", self.member, 400)]
        for label, owner, status in cases:
            with self.subTest(label):
                resp = self.create_on(owner, self.source["id"])
                self.assertEqual(resp.status_code, status)
                if status == 201:
                    self.assertEqual(resp.json()["source_id"], self.source["id"])

        # A member is told the same as for a source that does not exist, nor can set it on an update.
        mesh = self.create_mesh(self.member)
        resp = self.client.put(f"/meshes/{mesh['id']}", {"source_id": self.source["id"]}, format="json", **self.auth_headers(self.member))
        self.assertEqual(resp.status_code, 400)
        refused = self.create_on(self.member, self.source["id"]).json()
        missing_id = str(uuid.uuid4())
        missing = self.create_on(self.member, missing_id).json()
        self.assertEqual(json.dumps(refused).replace(self.source["id"], missing_id), json.dumps(missing))
        self.assertIsNone(self.create_mesh(self.member, channel_id="B")["source_id"])

    def test_resending_the_current_source_is_accepted_after_losing_the_role(self):
        mesh = self.create_mesh(self.operator)
        self.set_source(mesh, self.source["id"])
        Owner.objects.filter(pk=self.operator["id"]).update(role="member")

        self.assertEqual(self.set_source(mesh, self.source["id"], label="x").status_code, 200)

    def test_the_source_is_hidden_from_viewers_of_a_public_mesh(self):
        mesh = self.create_mesh(self.operator)
        self.set_source(mesh, self.source["id"], is_public=True)

        self.assertNotIn("source_id", self.client.get(f"/meshes/{mesh['id']}", **self.auth_headers(self.member)).json())

    def test_the_source_reaches_every_gateway_and_a_failure_restores_it(self):
        mesh = self.create_mesh(self.operator)
        self.create_gateway(self.operator, mesh, device_id=1)
        self.create_gateway(self.operator, mesh, device_id=2)
        self.fake_publisher.publish_gateway_upsert.reset_mock()

        self.assertEqual(self.set_source(mesh, self.source["id"]).status_code, 200)
        sent = [str(c.args[1].source_id) for c in self.fake_publisher.publish_gateway_upsert.call_args_list]
        self.assertEqual(sent, [self.source["id"]] * 2)
        self.fake_publisher.publish_gateway_upsert.reset_mock()
        self.create_gateway(self.operator, mesh, device_id=3)
        self.assertEqual(str(self.fake_publisher.publish_gateway_upsert.call_args.args[1].source_id), self.source["id"])

        other = self.create_source(self.operator, topic="msh/US/#")
        sent_sources = []

        def publish(gateway, published_mesh):
            sent_sources.append(str(published_mesh.source_id))
            if len(sent_sources) == 2:
                raise RuntimeError("kafka down")

        self.fake_publisher.publish_gateway_upsert.side_effect = publish
        self.assertEqual(self.set_source(mesh, other["id"]).status_code, 502)
        self.assertEqual(str(Mesh.objects.get(pk=mesh["id"]).source_id), self.source["id"])
        # The gateway republished before the failure is sent the restored value.
        self.assertEqual(sent_sources, [other["id"], other["id"], self.source["id"]])

    def test_meshes_filter_by_source(self):
        on_source = self.create_mesh(self.operator, channel_id="A")
        self.create_mesh(self.operator, channel_id="B")
        self.set_source(on_source, self.source["id"])

        resp = self.client.get(f"/meshes?source_id={self.source['id']}", **self.auth_headers(self.operator))

        self.assertEqual([m["id"] for m in resp.json()], [on_source["id"]])
        self.assertEqual(self.client.get("/meshes?source_id=nope", **self.auth_headers(self.operator)).status_code, 400)


class OwnerRoleTests(RegistryTestCase):
    def test_owners_start_as_members_and_a_superuser_grants_the_operator_role(self):
        owner = self.create_owner(name="Owner", email="owner@example.com")
        admin = self.create_owner(name="Admin", email="admin@example.com")
        self.promote_to_superuser(admin)
        self.assertEqual(self.client.get("/owners/me", **self.auth_headers(owner)).json()["role"], "member")

        url = f"/owners/{owner['id']}"
        self.assertEqual(self.client.put(url, {"role": "root"}, format="json", **self.auth_headers(admin)).status_code, 400)
        resp = self.client.put(url, {"role": "operator"}, format="json", **self.auth_headers(admin))
        self.assertEqual(resp.json()["role"], "operator")
        self.create_source(owner)


class SyncSourcesCommandTests(SourceTestCase):
    def setUp(self):
        super().setUp()
        self.kept = self.create_source(self.operator)
        self.missing = self.create_source(self.operator, topic="msh/US/#")
        self.orphan = str(uuid.uuid4())
        self.fake_emqx.managed_source_ids.return_value = {self.kept["id"], self.orphan}
        self.fake_emqx.apply_source.reset_mock()

    def test_check_reports_differences_without_changing_emqx(self):
        out = StringIO()

        with self.assertRaises(CommandError):
            call_command("sync_sources", "--check", stdout=out)

        self.assertIn(f"missing in EMQX: {self.missing['id']}", out.getvalue())
        self.assertIn(f"orphaned in EMQX: {self.orphan}", out.getvalue())
        self.fake_emqx.apply_source.assert_not_called()
        self.fake_emqx.delete_source.assert_not_called()

    def test_sync_applies_every_source_and_removes_orphans(self):
        call_command("sync_sources", stdout=StringIO())

        self.assertEqual(
            {str(c.args[0].id) for c in self.fake_emqx.apply_source.call_args_list},
            {self.kept["id"], self.missing["id"]},
        )
        self.fake_emqx.delete_source.assert_called_once_with(self.orphan)
