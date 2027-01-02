# Generated from openapi.json by mesh_things.client._stubgen. Do not edit.
from datetime import date, datetime
from typing import Any, Literal

class Algorithms:
    def list(self) -> Any:
        """List the functions available to postprocessing steps.

        Each entry declares the inputs it needs, the outputs it produces and the
        parameters it accepts.
        """

class DataDeletions:
    def list(self, *, mesh_id: str | None = None, status: str | None = None) -> Any:
        """List scheduled deletions of stored readings, newest first. Superusers only.

        A mesh's readings are scheduled for deletion when the mesh is deleted,
        moved off its source, or its source's terms lapse. They stay in place
        until `delete_after`, then are deleted from both the time-series store
        and the archive.

        Args:
            status: `pending`, the default, `cancelled`, `done`, or `all`.
            mesh_id: Restrict to one mesh.
        """

    def run(self, deletion_id: str) -> Any:
        """Delete the readings of a scheduled deletion within a minute, without waiting for `delete_after`. Superusers only.

        Use it when a mesh's data has to go before its grace period ends, for
        example at its owner's request, after deleting the mesh. Only a pending
        deletion can be run. Its `delete_after` becomes now, and the instance's
        lifecycle worker deletes the readings from the time-series store and the
        archive within about a minute; follow its `status` in the deletion list.
        A deletion of readings older than the owner's plan keeps deletes only
        those the plan already drops today; the daily trim takes the rest as they
        age.
        If that fails, the deletion stays pending, with the error in
        `last_error`, and is tried again a minute later.

        Readings still on their way to storage when the deletion runs can arrive
        after it. Every done deletion is repeated once a day for a week, so these
        are removed within a day.

        The archive is deleted by hour, so for a mesh moved off its source, the
        readings of the hour the move happened in go too, including any stored
        after it.
        """

class Detectors:
    def list(self) -> Any:
        """List the alarm detectors and what each one needs to trigger.

        - `scope`: whether an alarm of this kind watches one `measurement` channel or
        the whole `device`.
        - `requires` is the device config that must also be set before the
        detector can trigger in the first place.
        """

class Devices:
    def alarm_rules_create(self, device_uuid: str, *, body: dict[str, Any]) -> Any:
        """Create an alarm on one of the device's channels, or on the whole device.

        A channel takes up to 10, so one can warn at 30 and another be critical
        at 40. Nothing is saved if the stream tier cannot be notified.

        Args:
            channel: Channel to watch. Required, except for `absence`, which watches the whole device.
            detector: What to check. See GET /detectors. Required.
            name: Name shown in the console and in emails.
            severity: `critical` alarms are emailed at once, `warning` ones may wait for a summary.
                Defaults to `warning`.
            is_enabled: False creates it paused.
            valid_min: Alarm below this value. `range` needs this, `valid_max` or both.
            valid_max: Alarm above this value.
            duration_seconds: How long the same value (`flat_value`) or the silence (`absence`) lasts
                before it alarms, from 60 seconds to 30 days. Required for both.
        """

    def alarm_rules_delete(self, device_uuid: str, rule_id: str) -> Any:
        """Delete an alarm. Alarms it already raised stay in the history."""

    def alarm_rules_list(self, device_uuid: str) -> Any:
        """List the alarm rules of a device, on its channels and on the device as a whole."""

    def alarm_rules_update(self, device_uuid: str, rule_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Change an alarm, or pause it with `is_enabled`.

        Fields left out keep their value, and null clears a limit. Its channel
        and detector are fixed. Nothing is saved if the stream tier cannot be
        notified.
        """

    def create(self, *, body: dict[str, Any]) -> Any:
        """Register a device on a mesh the caller owns.

        Registering a gateway authorizes its traffic to be decoded. A
        device can only move to another mesh once its current registration has
        been disallowed.
        """

    def delete(self, device_uuid: str) -> Any:
        """Delete a device registration.

        The device is deregistered from the decoder first, and the record is
        kept if that fails.
        """

    def get(self, device_uuid: str) -> Any:
        """Return one registered device.

        Rejected registrations are visible only to the mesh's owner.
        """

    def list(self, *, archive_enabled: bool | None = None, has_postprocessing: bool | None = None, is_allowed: bool | None = None, is_gateway: bool | None = None, limit: int | None = None, mesh_id: str | None = None, mesh_id__in: str | list[str] | None = None, mesh_id__not_in: str | list[str] | None = None, offset: int | None = None, ordering: str | list[Literal['-created_at', '-last_seen', '-name', '-node_id', 'created_at', 'last_seen', 'name', 'node_id']] | None = None, search: str | None = None, telemetry_variant: str | list[str] | None = None, telemetry_variant__all: str | list[str] | None = None, telemetry_variant__none: str | list[str] | None = None) -> Any:
        """List the devices the caller may read, or every device for a superuser.

        Alongside devices on their own meshes, this includes those on public
        meshes. Rejected registrations are shown only to the mesh's owner.

        Without `limit` the response is the whole list. With it, the response is
        one page: `results`, the total `count` after the filters, and the `next`
        and `previous` page links. `limit` is capped at 500, and a `limit` that is
        not a positive integer is ignored, returning the whole list.
        """

    def measurements_get(self, device_uuid: str, measurement_id: str) -> Any:
        """Return one of this device's measurement channels."""

    def measurements_list(self, device_uuid: str) -> Any:
        """List the measurement channels this device produces, measured and computed alike.

        Entries appear on their own as telemetry arrives.
        """

    def postprocessings_backfills_create(self, device_uuid: str, postprocessing_id: str, *, body: dict[str, Any]) -> Any:
        """Recompute a postprocessing's derived channels over stored history.

        Readings already stored between `start` and `stop` are run through the
        postprocessing with the calibration in force when each was taken, and
        the results replace any derived values stored for the same times.
        Backfilled values are stored and archived but never raise alarms. The
        request is queued and runs within about a minute; its progress is
        reported in `status`. The postprocessing must be runnable, although it
        does not need to be enabled.

        Args:
            start: Start of the range to recompute.
            stop: End of the range. Defaults to now. At most 90 days after `start`.
            include_dependants: Also recompute every enabled postprocessing that reads this one's outputs. Defaults
                to false.
        """

    def postprocessings_backfills_list(self, device_uuid: str, postprocessing_id: str) -> Any:
        """List the backfills requested for a postprocessing and how they went, oldest first."""

    def postprocessings_calibrations_create(self, device_uuid: str, postprocessing_id: str, *, body: dict[str, Any]) -> Any:
        """Record a calibration for one step, in force from `valid_from` onwards.

        History is kept: readings are processed with the calibration in force
        when they were taken, so recalibrating a sensor never rewrites the
        past. Every required calibration parameter of the step's algorithm
        must be given. Rolled back if the stream tier cannot be notified.

        Args:
            step_key: Step being calibrated.
            params: Calibration parameters of the step's algorithm.
            valid_from: Time at which this calibration takes effect. Defaults to now.
        """

    def postprocessings_calibrations_delete(self, device_uuid: str, postprocessing_id: str, calibration_id: str) -> Any:
        """Delete a calibration recorded by mistake.

        Refused when it would leave an enabled postprocessing without a
        calibration it needs. To change a calibration from some point onwards,
        record a new one instead.
        """

    def postprocessings_calibrations_list(self, device_uuid: str, postprocessing_id: str) -> Any:
        """List the calibration history of a postprocessing, per step and oldest first."""

    def postprocessings_create(self, device_uuid: str, *, body: dict[str, Any] | None = None) -> Any:
        """Attach a blueprint to a device.

        Slots not given in `input_bindings` are bound to the device's channel
        named by their `default_channel` when it has one. The derived channels
        the blueprint produces are registered on the device straight away, so
        alarms can be created on them before any data arrives. A postprocessing
        starts disabled unless `is_enabled` is set, and can only be enabled
        once every slot is bound and every step that needs one has a
        calibration. Changes are rolled back if the stream tier cannot be
        notified.

        Args:
            blueprint_id: Blueprint to attach, the caller's own or a public one. Required.
            blueprint_version: Version number. Defaults to the latest.
            input_bindings: {slot: measurement id of this device}.
            output_prefix: Prepended to every derived field name, so a blueprint can run twice on one device.
            tolerance_seconds: Maximum distance between samples joined into one row. Defaults to half the device's
                reading interval.
            is_enabled: Start running straight away. Defaults to false.
        """

    def postprocessings_delete(self, device_uuid: str, postprocessing_id: str) -> Any:
        """Detach a blueprint from a device.

        Its derived channels are removed from the device, while readings
        already stored remain queryable. Refused while another postprocessing
        on the device reads one of those channels.
        """

    def postprocessings_get(self, device_uuid: str, postprocessing_id: str) -> Any:
        """Return one blueprint attachment on a device."""

    def postprocessings_list(self, device_uuid: str) -> Any:
        """List the blueprints attached to a device, with their wiring, outputs and state.

        `problems` lists what keeps a postprocessing from being enabled, and is
        empty once it can run.
        """

    def postprocessings_update(self, device_uuid: str, postprocessing_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Rewire, move to another version, or enable or disable a postprocessing.

        Moving to another version keeps bindings for slots it still declares
        and calibrations for steps with the same key and algorithm. Derived
        channels the new wiring no longer produces are removed from the device,
        which is refused while another postprocessing reads them. Changes are
        rolled back if the stream tier cannot be notified.

        Args:
            blueprint_version: Version number of the same blueprint.
            input_bindings: {slot: measurement id of this device}. Null unbinds a slot. Slots not given keep
                their binding.
            output_prefix: Prepended to every derived field name.
            tolerance_seconds: Maximum distance between samples joined into one row. Null uses half the device's
                reading interval.
            is_enabled: Run or stop the postprocessing.
        """

    def telemetry_variants_list(self, device_uuid: str) -> Any:
        """List the telemetry types this device has been seen reporting.

        Entries appear on their own as telemetry arrives and cannot be edited here.
        """

    def update(self, device_uuid: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a registered device.

        Position and identity fields are filled in from what the device reports
        until they are set here, after which the values given take precedence.
        Disallowing a gateway stops its traffic being decoded. Turning a node into
        a gateway registers it with the decoder, which refuses a node number that
        another allowed gateway on the instance already uses.

        `archive_enabled` stores the device's readings in the Parquet archive from
        then on. It is accepted only on a mesh owned by an operator and on
        instances that run the archive. Turning it off stops storing new readings
        and keeps those already stored.

        Nothing in the request is applied if the pipeline cannot be told about a
        change to `archive_enabled`, `is_allowed` or `is_gateway`.
        """

class Health:
    def get(self) -> Any:
        """Report whether the service and its database are reachable."""

class Measurements:
    def create(self, *, body: dict[str, Any]) -> Any:
        """Add a measurement type to the shared catalog. Superusers only."""

    def delete(self, measurement_id: str) -> Any:
        """Remove a measurement type from the catalog. Superusers only."""

    def get(self, measurement_id: str) -> Any:
        """Return one measurement type."""

    def list(self, *, field_name: str | None = None, kind: Literal['computed', 'device', 'telemetry'] | None = None, payload_kind: str | None = None) -> Any:
        """List the shared catalog of measurement types and their units.

        Sensor fields are named `telemetry:<variant>`. Blueprint outputs from
        every postprocessing share `computed:derived`, and data quality metrics
        use `computed:quality`.

        Args:
            kind: Restrict to one namespace, one of `telemetry`, `device` or
                `computed`.
            payload_kind: Restrict to one exact payload kind, such as
                `telemetry:environment_metrics`.
            field_name: Restrict to one field name, such as `temperature`.
        """

    def update(self, measurement_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a measurement type. Its payload kind and field name are fixed. Superusers only."""

class Meshes:
    def alarm_rules_list(self, mesh_id: str) -> Any:
        """List the alarm rules of every device on a mesh.

        Rules on rejected registrations are shown only to the mesh's owner.
        """

    def create(self, *, body: dict[str, Any]) -> Any:
        """Create a mesh owned by the caller.

        A mesh on the default broker needs its mesh terms accepted, which are
        recorded with it. A mesh on a source is covered by the source's terms.

        Args:
            source_id: Source the mesh's traffic is bridged from, which must be
                one the caller created, or any source for a superuser. Leave
                unset for traffic on this instance's own broker.
            discover_gateways: Register gateways automatically once one of their
                packets decodes with this mesh's channel and pre-shared key.
                Defaults to `false`. Only an operator may switch it on for a mesh
                with a default or blank key.
            protocol: Meshtastic protocol version the mesh's devices run, which
                its packets are decoded with. Defaults to `2.8`. A version past
                its sunset is refused. Readings are stored in the same units
                whatever the version.
            terms_version: The `version` of the mesh terms accepted. Required
                without a source, ignored with one, and ignored on an instance
                that does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def delete(self, mesh_id: str) -> Any:
        """Delete a mesh and every device registered on it.

        Its gateways are deregistered from the decoder and its broker login is
        revoked first, and nothing is removed if that fails. The mesh's stored readings are deleted after the
        grace period, so export them first if they are needed.
        """

    def devices_list(self, mesh_id: str, *, telemetry_variant: str | list[str] | None = None, telemetry_variant__all: str | list[str] | None = None, telemetry_variant__none: str | list[str] | None = None) -> Any:
        """List every device registered on this mesh, gateways and nodes alike.

        A public mesh's devices are readable without credentials. Rejected
        registrations and admin keys are shown only to the mesh's owner. The
        list is always complete, for maps that need every device at once.
        """

    def gateway_broker_create(self, mesh_id: str) -> Any:
        """Create this mesh's broker login, or replace its password.

        Every gateway of the mesh uses the same login, which may only publish
        that gateway's own Meshtastic traffic. Replacing the password disconnects
        the mesh's gateways until the new one is entered on each of them. The
        current password is kept if the broker cannot be told. Refused to an API
        key that expires, and with `409` while the mesh takes its traffic from a
        source.
        """

    def gateway_broker_get(self, mesh_id: str) -> Any:
        """Return the MQTT broker and the login this mesh's gateways connect with.

        Only the mesh's owner and superusers can read it. Answers `404` until a
        login has been created, while the mesh takes its traffic from a source,
        and when this instance has no broker for gateways.
        """

    def get(self, mesh_id: str) -> Any:
        """Return one mesh.

        A public mesh is readable without credentials. The pre-shared key, the
        source, the terms status and the count of archived devices are included
        only for the mesh's owner and superusers.
        """

    def links_list(self, mesh_id: str, *, node_id: int | str | None = None, since: Literal['24h', '30d', '7d'] | None = None) -> Any:
        """List the radio links heard on this mesh, longest first.

        A link is one node heard by another, as one source reports it:
        `traceroute` hops, `neighborinfo` reports, or `direct` receptions by a
        gateway with no hop in between. Each is directional, since the SNR is
        measured by the receiving node, so a pair heard both ways has two links.
        Direct links are added once an hour. Links not heard for 30 days are
        deleted. Each end carries the registered device's name and position,
        so the links can be labelled and mapped without listing the mesh's
        devices. A public mesh's links are readable without credentials.

        Args:
            since: Maximum time since a link was last heard, one of `24h`, `7d`
                or `30d`. Defaults to `7d`.
            node_id: Only links to or from this node.
        """

    def list(self, *, owned: bool | None = None, source_id: str | None = None) -> Any:
        """List the meshes the caller may read, or every mesh for a superuser.

        Alongside their own, this includes public meshes. Without credentials,
        only public meshes are listed. The pre-shared key, the source, the
        terms status and the count of archived devices are included only for
        meshes the caller owns, or every mesh for a superuser.

        Args:
            owned: Restrict to meshes the caller owns. Defaults to false.
            source_id: Restrict to meshes bridged from one source. Matches
                only meshes the caller owns, or any mesh for a superuser.
        """

    def terms_acceptance_create(self, mesh_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current mesh terms again, renewing the mesh. Its owner only.

        With a retention period configured, an acceptance lapses after that
        period and the mesh is paused: its gateways are deregistered and its
        readings are scheduled for deletion. Renewing resumes it and cancels the
        deletion, as long as the grace period has not ended. A mesh on a source
        is covered by the source's terms and answers `409`. Answers `404` on an
        instance that does not enforce terms.

        Args:
            terms_version: The `version` of the mesh terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def terms_get(self, *, locale: str | None = None) -> Any:
        """Return the terms an owner accepts to create a mesh on the default broker.

        Every statement must be accepted. Send the returned `version` back as
        `terms_version` when creating the mesh, or when moving a mesh from a
        source onto the default broker. The footnote states how long the mesh's
        data is kept. Answers `404` on an instance that does not enforce terms.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

    def traceroutes_list(self, mesh_id: str, *, before: str | datetime | date | None = None, limit: int | None = None, node_id: int | str | None = None) -> Any:
        """List the traceroutes heard on this mesh, newest first.

        A traceroute heard by several gateways is listed once, with the most
        complete route any of them saw. `towards` runs from the node that started
        the traceroute to its target and `back` returns; each SNR is the one
        measured on arriving at the next node. A reply carries both directions,
        a request only the hops taken so far. Traceroutes are kept 30 days. A
        public mesh's traceroutes are readable without credentials.

        Args:
            limit: Number of traceroutes to return, up to 500. Defaults to 50.
            before: Only traceroutes heard before this time, as an ISO 8601
                timestamp. Pass the `heard_at` of the last one received to read
                the next page.
            node_id: Only traceroutes from, to or through this node.
        """

    def update(self, mesh_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a mesh.

        Changing the channel_id, the pre-shared key, the source or the protocol
        redistributes them to every allowed gateway on the mesh, and the whole
        update is rolled back if that fails. Once the source changes, the mesh's
        gateways are only accepted through the new one.

        Args:
            source_id: Source to bridge the mesh's traffic from, which must be one
                the caller created, or any source for a superuser, and not paused.
                Null moves it to the default broker. Moving a mesh off a source
                schedules the readings stored until then for deletion after the
                grace period; moving it back within that period cancels it.
            discover_gateways: Register gateways automatically once one of their
                packets decodes with this mesh's channel and pre-shared key. A
                gateway is skipped when another mesh shares the same source,
                channel and key, when it is registered elsewhere, or when it was
                rejected on this mesh. Switching it off keeps the gateways
                already found. Only an operator may switch it on for a mesh with
                a default or blank key.
            protocol: Meshtastic protocol version the mesh's devices run. Packets
                received after the change are decoded with it; readings already
                stored are left as they are. A version past its sunset is refused,
                unless the mesh is already on it.
            terms_version: The `version` of the mesh terms accepted. Required when
                moving the mesh onto the default broker unless it already holds a
                current acceptance, or the instance does not enforce terms;
                ignored otherwise.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

class Metrics:
    def get(self) -> Any:
        """Return totals for registered owners, meshes, devices and active gateways."""

class OperatorRequests:
    def get(self, request_id: str) -> Any:
        """Return one operator request. Superusers only."""

    def list(self, *, status: str | None = None) -> Any:
        """List operator requests, newest first. Superusers only.

        Args:
            status: `pending`, the default, `approved`, `rejected`, or `all`.
        """

    def update(self, request_id: str, *, body: dict[str, Any]) -> Any:
        """Approve or reject a pending operator request. Superusers only.

        Approving makes the requester an operator. The requester is emailed
        the decision, and the decision stands even if that email fails. Refused
        to an API key that expires.

        Args:
            decision: `approve` or `reject`. Required.
            note: Message to the requester, included in the email. Optional.
        """

class Owners:
    def create(self, *, body: dict[str, Any]) -> Any:
        """Register an owner and sign it in with a session cookie.

        Signing up accepts the current account terms, which are recorded. A new
        owner stays inactive until its email address is verified, and until then
        can only reach its own account. Signing up does not return an API key:
        keys for scripts can be created once the address is verified.

        Args:
            terms_version: The `version` of the account terms accepted, as
                served by the terms endpoint. Required, and refused once the
                terms have changed, unless the instance does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
            next: Frontend page the verification link leads to once the email is
                verified. Optional, and limited to the pages the instance allows,
                such as `/start`.
        """

    def csrf_cookie_get(self) -> Any:
        """Set the CSRF cookie a browser client needs before logging in."""

    def delete(self, owner_id: str) -> Any:
        """Remove an owner, along with their meshes, devices, blueprints and sinks. Superusers only.

        Their gateways are deregistered from the decoder and the credentials of
        their sinks revoked first, and nothing is removed if that fails.
        Blueprints other owners' devices still use are kept without an owner,
        editable by superusers only.
        """

    def get(self, owner_id: str) -> Any:
        """Return one owner.

        The full record comes back when the caller is the owner being requested, or
        a superuser. Everyone else gets the public fields only.
        """

    def list(self) -> Any:
        """List registered owners.

        A superuser sees the full record for every owner. Everyone else,
        including an authenticated owner reading their own row, gets the public
        fields only, so that the rows are all the same shape. Use the profile
        route to read your own record in full.
        """

    def login_create(self, *, body: dict[str, Any]) -> Any:
        """Sign in with email and password, returning the owner's record and a session cookie.

        An owner whose email is not verified yet is signed in too, with `is_active`
        false in the record, and can only reach its own account until it verifies.
        Attempts are limited per email and source address; once the limit is
        reached even the correct password is refused with `429` for about a minute.
        """

    def logout_create(self) -> Any:
        """End the current session."""

    def me_api_keys_create(self, *, body: dict[str, Any]) -> Any:
        """Create an API key and return it.

        The key is shown in this response only and cannot be retrieved again.
        Refused to an API key that expires, and with a 409 to an account that
        already has 20 keys. Expired keys do not count.

        Args:
            name: Name to tell the key apart by. Required, up to 100 characters.
            expires_in: How long the key works: `24h`, `7d`, `30d`, or `never`.
                Required. A key that never expires gives access to the account
                until it is revoked, so prefer one that does.
        """

    def me_api_keys_delete(self, key_id: str) -> Any:
        """Revoke one of the authenticated owner's API keys. It stops working immediately.

        Refused to an API key that expires.
        """

    def me_api_keys_list(self) -> Any:
        """List the authenticated owner's API keys, newest first.

        Expired keys are listed until they are revoked. The keys themselves are
        never included.
        """

    def me_change_password_create(self, *, body: dict[str, Any]) -> Any:
        """Change the authenticated owner's password, confirming the current one first.

        The new password must differ from the current one. The session that made the change
        stays signed in. Other sessions of the owner are signed out. Refused to an API key that
        expires.
        """

    def me_delete(self) -> Any:
        """Delete the authenticated owner, along with their meshes, devices, blueprints and sinks.

        Their gateways are deregistered from the decoder and the credentials of
        their sinks revoked first, and nothing is removed if that fails.
        Blueprints other owners' devices still use are kept without an owner,
        editable by superusers only.
        """

    def me_devices_get(self, *, owned: bool | None = None) -> Any:
        """List the devices the authenticated owner may access, across all their meshes.

        Args:
            owned: Restrict to devices on meshes the caller owns. Defaults to false,
                which adds those on public meshes, or every device for a superuser.
        """

    def me_gateway_broker_get(self) -> Any:
        """Return the MQTT broker and login a gateway uses to send its mesh's traffic here.

        Every gateway shares the same login, which may only publish Meshtastic
        traffic. A gateway's packets are stored once it is registered on a mesh,
        by its owner or by gateway discovery. Answers `404` when this instance has
        no broker for gateways, in which case its administrator provides one.
        """

    def me_get(self) -> Any:
        """Return the authenticated owner's own record."""

    def me_operator_request_create(self, *, body: dict[str, Any]) -> Any:
        """Ask for the operator role, which lets an owner create sources.

        Every superuser is emailed and one of them approves or rejects the
        request. Only one request can be pending at a time, and an owner who
        is already an operator cannot file one. Limited to 3 requests a day.

        Args:
            reason: Reason the role is needed. Shown to superusers. Required.
        """

    def me_operator_request_get(self) -> Any:
        """Return the caller's most recent operator request and its status."""

    def me_plan_get(self) -> Any:
        """Return the caller's plan, its limits, and how much of each the account uses.

        An account without a plan granted by a superuser is on Free. When
        `limits_enabled` is false the instance limits nobody, and superusers are
        never limited. `limit_hits` lists the limits of the current plan the
        account reached: the first time for each, its owner is emailed an offer
        of a higher plan.

        `usage` can be over `limits` after a plan ends. Nothing is removed for
        it: what the account holds keeps working, and only new meshes, devices,
        sources and sinks are refused until it is back under the limit.
        """

    def me_plan_request_create(self, *, body: dict[str, Any]) -> Any:
        """Ask for a plan for some months, which a superuser approves or rejects.

        Every superuser is emailed. Billing, where the plan has a price, is
        arranged with the cooperative directly. Once approved, the caller starts
        the plan when they are ready, and its months count from then. Only one
        request can be open at a time, pending or approved and not started. The
        plan cannot be the one the caller is already on, unless that plan has an
        end: asking for it again renews it. Limited to 3 requests a day.

        Args:
            plan: Code of a plan from the plan list. Required.
            reason: What the plan is for. Shown to superusers. Required.
            months: How long the plan is wanted for, from 1 to 36 months. Required.
        """

    def me_plan_request_get(self) -> Any:
        """Return the caller's most recent plan request and its status."""

    def me_plan_request_start_create(self) -> Any:
        """Start the caller's approved plan request, and return the plan it puts them on.

        The account moves to the plan now, replacing any earlier one, and the
        approved months count from now: a started plan cannot be paused or
        started again. When they run out, the account returns to Free. Answers
        `409` when no approved request is waiting to start.
        """

    def me_resend_verification_create(self, *, body: dict[str, Any] | None = None) -> Any:
        """Send a fresh verification email to the authenticated owner.

        Args:
            next: Frontend page the new link leads to once the email is verified.
                Optional, and limited to the pages the instance allows, such as
                `/start`.
        """

    def me_terms_acceptance_create(self, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current account terms, when they have changed since signing up.

        Account terms never lapse, so this pauses and resumes nothing. Answers
        `404` on an instance that does not enforce terms.

        Args:
            terms_version: The `version` of the account terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def me_update(self, *, body: dict[str, Any] | None = None) -> Any:
        """Update the authenticated owner's name, email address, or email preferences.

        Changing the email address deactivates the account until the new one
        is verified, and sends a fresh verification email. An API key that
        expires cannot change it.

        Args:
            alarm_email_cooldown_seconds: Length of a device's alarm window,
                in seconds. The first alarm on a device is emailed straight
                away; any further alarms on that device during the window are
                sent as one summary when it ends. Accepts 0 (email on every
                alarm, no summaries) up to 2592000 (30 days). Leave unset or
                null to use the server default.
            status_alerts_enabled: Email me when a source I created stays
                disconnected or stops receiving messages, a sink I created
                with meshes or devices attached has nobody connected, or a
                device on a mesh I own runs a newer protocol than the mesh
                declares. Defaults to false. Superusers are always emailed
                about silent sources.
            source_rate_alerts_enabled: Email me when a source I created
                averages more messages per second over an hour than this
                instance allows. Defaults to false. Superusers are always
                emailed about busy sources.
        """

    def plan_delete(self, owner_id: str) -> Any:
        """Revoke an owner's plan, which returns the account to Free. Superusers only.

        Nothing the account holds is removed; anything beyond the Free limits
        stays, and only new meshes, devices, sources and sinks are refused. While
        plans are enforced, readings older than Free keeps are scheduled for
        deletion after the grace period, as any deletion is, and the deletion is
        cancelled if the account is granted a plan that keeps them first. The
        owner is emailed the Free limits and the date of that deletion; an
        account already on Free is left as it is and not emailed.
        """

    def plan_get(self, owner_id: str) -> Any:
        """Return an owner's plan, limits and usage. Superusers only."""

    def plan_update(self, owner_id: str, *, body: dict[str, Any]) -> Any:
        """Put an owner on a plan from now, with limits of their own where agreed. Superusers only.

        Replaces any earlier grant, including its limits and end. The owner is emailed
        the plan, its limits and the note, and the date of any deletion the move
        schedules. Nothing the account already holds is removed if the new limits
        are lower; only new meshes, devices, sources and sinks are refused. A
        plan that keeps readings for less time schedules the older ones for
        deletion after the grace period, while plans are enforced. A plan that
        keeps every reading cancels any such deletion still pending. One that
        only keeps them longer leaves its date, and deletes only what that plan
        does not keep by then.

        Args:
            plan: Code of the plan. Required.
            max_meshes: Meshes for this account, in place of the plan's. Null
                keeps the plan's.
            max_active_devices: Active devices for this account. Null keeps the
                plan's.
            max_sources: Sources for this account. Null keeps the plan's.
            max_sinks: Sinks for this account. Null keeps the plan's.
            note: Why the plan was granted, for example the agreement it comes
                from. Shown to the owner.
            months: Months the plan lasts, from 1 to 36, after which the account
                returns to Free. Null, the default, keeps it until revoked.
        """

    def request_password_reset_create(self, *, body: dict[str, Any]) -> Any:
        """Email a password reset link.

        The response is the same whether or not the address is registered, so it
        cannot be used to discover accounts.
        """

    def reset_password_create(self, *, body: dict[str, Any]) -> Any:
        """Set a new password using the token from the password reset link.

        The token works once and expires after one hour by default. An invalid or
        expired token is refused with `400`; request a new link to try again.

        Args:
            token: The token from the password reset link. Required.
            new_password: The new password. Required.
        """

    def update(self, owner_id: str, *, body: dict[str, Any]) -> Any:
        """Change an owner's role. Superusers only, and refused to an API key that expires.

        Args:
            role: `member`, the default, or `operator`, which may also manage
                sources and archive devices. Granting `operator` also approves any
                pending operator request from this owner, without emailing them.
                Taking it away stops archiving the owner's devices, and the role
                is kept if the pipeline cannot be told.
        """

    def verify_email_get(self, *, token: str) -> Any:
        """Confirm an owner's email address using the token from the verification link."""

class PlanLimitHits:
    def list(self, *, current: str | None = None, kind: str | None = None, plan: str | None = None) -> Any:
        """List the accounts held to a limit of their plan, most recent first. Superusers only.

        An account is listed once per plan and limit, with how often and when it
        was refused something, or had a heard device rejected, for lack of room,
        and when it was emailed an offer of a higher plan. The list stays empty
        while the instance does not limit accounts.

        Args:
            plan: Code of a plan. Defaults to every plan.
            kind: `meshes`, `active_devices`, `sources` or `sinks`. Defaults to every limit.
            current: `true`, the default, lists only limits of the plan each account is
                on now; `false` also lists those of plans it has since left.
        """

class PlanRequests:
    def get(self, request_id: str) -> Any:
        """Return one plan request. Superusers only."""

    def list(self, *, status: str | None = None) -> Any:
        """List plan requests, newest first. Superusers only.

        Args:
            status: `pending`, the default, `approved`, `rejected`, or `all`.
        """

    def update(self, request_id: str, *, body: dict[str, Any]) -> Any:
        """Approve or reject a pending plan request. Superusers only.

        Approving does not change the requester's plan yet: they are emailed to
        start it from their plan page, and its months count from then. Until
        they do, rejecting the approved request withdraws it. The decision
        stands even if the email fails.

        Args:
            decision: `approve` or `reject`. Required.
            note: Message to the requester, included in the email and kept on
                the grant. Optional.
            months: Months to approve, from 1 to 36, in place of those asked
                for. Defaults to the requested months.
        """

class Plans:
    def list(self) -> Any:
        """List the plans an account can be on, with their limits and prices, cheapest first.

        Prices are in euros, without VAT, and null where they are agreed with
        each account. Superusers also see the plans kept for grants only.
        """

    def partial_update(self, plan_code: str, *, body: dict[str, Any] | None = None) -> Any:
        """Change a plan's name, description, limits or prices. Superusers only.

        The new limits apply to every account on the plan straight away, except
        where an account's grant sets its own. Nothing an account already holds
        is removed when a limit goes down; only new meshes, devices, sources and
        sinks are refused. A shorter `retention_days` schedules the readings it
        no longer keeps for deletion after the grace period, for every account
        on the plan.

        Args:
            name: Name shown to owners.
            description: Short description shown to owners.
            max_meshes: Meshes per account. Null is unlimited.
            max_active_devices: Active devices per account. Null is unlimited.
            max_sources: Sources per account. Null is unlimited.
            max_sinks: Sinks per account. Null is unlimited.
            retention_days: Days of readings kept, deleted daily past that while
                plans are enforced. Null keeps them for as long as the terms do.
            monthly_price: Euros per month, without VAT. Null is agreed with
                each account.
            yearly_price: Euros for a year paid at once, without VAT. Null is
                agreed with each account.
            operator_monthly_price: Euros per month, without VAT, that the
                operator role adds to the plan. Null where it is not offered at
                a set price.
            is_public: Whether owners see the plan and can ask for it.
            sort_order: Position in the list, lowest first.
        """

class PostprocessingBackfills:
    def claim_create(self, backfill_id: str) -> Any:
        """Claim a pending backfill for processing and return everything needed to run it. Superusers only.

        Only one caller can claim a backfill. A backfill left running for over
        an hour is presumed abandoned and can be claimed again.
        """

    def list(self, *, status: Literal['done', 'failed', 'pending', 'running'] | None = None) -> Any:
        """List backfills across every device, oldest first. Superusers only.

        Args:
            status: Restrict to one status, such as `pending`.
        """

    def update(self, backfill_id: str, *, body: dict[str, Any]) -> Any:
        """Record how a claimed backfill finished. Superusers only.

        Args:
            status: `done` or `failed`.
            points_published: Derived values published.
            error: Reason for the failure.
        """

class PostprocessingBlueprints:
    def create(self, *, body: dict[str, Any]) -> Any:
        """Create a postprocessing blueprint together with its first version.

        A version declares the input slots it reads and an ordered list of
        steps. Each step runs one algorithm, takes its inputs from a slot or
        from an earlier step's output, and names the derived channels its
        outputs are stored as. Calibration parameters are not set here: each
        device supplies its own when the blueprint is attached to it.

        Args:
            name: Unique among the caller's blueprints.
            description: Free text.
            is_public: Lets any owner attach the blueprint to their devices. Defaults to false.
            inputs: Input slots, each with an optional `default_channel`.
            steps: Steps, each with a `key` that stays the same across versions.
            notes: Free text describing this version.
        """

    def delete(self, blueprint_id: str) -> Any:
        """Delete a blueprint and all of its versions.

        Refused while any device still uses one of its versions.
        """

    def get(self, blueprint_id: str) -> Any:
        """Return one postprocessing blueprint and its latest version."""

    def list(self, *, owned: bool | None = None) -> Any:
        """List the postprocessing blueprints the caller may use: their own and public ones.

        A superuser sees every blueprint.

        Args:
            owned: Restrict to the caller's own blueprints, excluding public ones.
        """

    def update(self, blueprint_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Rename or describe a blueprint, or change whether it is public.

        Steps cannot be changed here: create a new version instead. Making a
        blueprint private does not detach it from devices already using it.
        """

    def versions_create(self, blueprint_id: str, *, body: dict[str, Any]) -> Any:
        """Add a version of a blueprint.

        Versions are immutable, so this is how a blueprint's steps change.
        Devices keep running the version they use until they are moved to the
        new one. Keeping a step's `key` and algorithm lets a device keep its
        calibration when it moves.

        Args:
            inputs: Input slots, each with an optional `default_channel`.
            steps: Steps, each with a `key` that stays the same across versions.
            notes: Free text describing what changed.
        """

    def versions_get(self, blueprint_id: str, number: int) -> Any:
        """Return one version of a blueprint and its steps."""

    def versions_list(self, blueprint_id: str) -> Any:
        """List every version of a blueprint, oldest first."""

class Protocols:
    def list(self) -> Any:
        """Return the Meshtastic protocol versions a mesh can be declared on, oldest first.

        Each version carries its status and sunset date. A deprecated version is still
        decoded, and owners of meshes on it are reminded to move. A version past its sunset
        can no longer be chosen for a mesh, but meshes already on it keep decoding.
        Readings are stored in the same units and channel names whatever the version.
        """

class Readings:
    def archive_meshes_credentials_create(self, mesh_id: str) -> Any:
        """Issue temporary S3 credentials that can read this mesh's archive and nothing else.

        Use them with DuckDB, pandas or any S3 client to query the archive as a
        partitioned dataset. The secret is shown in this response only. The
        credentials cannot be revoked and stay valid until `expires_at`, even if
        the caller loses access to the mesh in the meantime. Requested with an API
        key that expires, they stop working no later than the key, and a key with
        less than 15 minutes left is refused. Available to the mesh's owner while
        they are an operator, and to superusers.
        """

    def archive_meshes_get(self, mesh_id: str, *, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
        """List the hourly Parquet files archived for a mesh, oldest first.

        Only devices whose archive is switched on are stored, from the moment it
        was switched on, so the list stays empty until one of them reports.
        Available to the mesh's owner while they are an operator, and to
        superusers.

        Args:
            start: Earliest day to include, as `YYYY-MM-DD`. Defaults to the first archived day.
            stop: Latest day to include, as `YYYY-MM-DD`. Defaults to the last archived day.
        """

    def archive_meshes_partitions_get(self, mesh_id: str, day: str, hour: int) -> Any:
        """Download one hour of a mesh's archive as a Parquet file.

        Answers with a redirect to a temporary link, valid for the same time as
        issued credentials and never longer than the API key used, that any HTTP
        client can follow. The file does not carry `mesh_id` as a column. Available
        to the mesh's owner while they are an operator, and to superusers.
        """

    def devices_alarms_get(self, device_uuid: str, *, before: str | datetime | date | None = None, channel: str | None = None, detector: str | None = None, limit: int | None = None, repeats: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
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

    def devices_get(self, device_uuid: str, *, agg: Literal['count', 'first', 'last', 'max', 'mean', 'min', 'sum'] | None = None, channel: str | None = None, payload_kind: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None, window: str | None = None) -> Any:
        """Readings over a time range, addressed by the device's registration ID.

        Each point's bookkeeping fields, `packet_id`, `timestamp_quality`, `rx_time` and
        `received_at`, are not readings and are left out unless one is asked for with
        `channel`.
        Downsampling covers numeric fields only, so text fields are also left out
        whenever `window` is set.
        """

    def devices_latest_get(self, device_uuid: str, *, lookback: str | datetime | date | None = None, payload_kind: str | None = None) -> Any:
        """Most recent readings, addressed by the device's registration ID.

        A device on a public mesh is readable without credentials. Rejected
        registrations are not.
        """

    def devices_quality_get(self, device_uuid: str, *, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
        """Data-quality figures for a device, addressed by its registration ID."""

    def devices_traffic_get(self, device_uuid: str, *, range: Literal['1h', '24h', '30d', '7d'] | None = None) -> Any:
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

    def exports_list(self) -> Any:
        """List the caller's exports of every mesh from the last 30 days, newest first.

        A ready export becomes `expired` 24 hours after it finished, when its file
        is deleted; request it again to rebuild it. Empty on an instance without
        object storage.
        """

    def meshes_alarms_daily_get(self, mesh_id: str) -> Any:
        """Return how many alarms were raised on a mesh on each of the last 371 days.

        Days are UTC and only those with an alarm are listed. An alarm raised again
        while its condition held counts each time, as in the mesh's alarms. From
        `listed_since` on, a day left out had no alarms. Before it only daily
        counts are kept, so a day left out had none or was never counted.

        Results are computed at most once a minute per mesh. A public mesh is
        readable without credentials.
        """

    def meshes_alarms_get(self, mesh_id: str, *, before: str | datetime | date | None = None, channel: str | None = None, detector: str | None = None, limit: int | None = None, repeats: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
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

    def meshes_exports_create(self, mesh_id: str, *, body: dict[str, Any]) -> Any:
        """Request a download of a mesh's readings over a range of days, as one zip.

        The zip is built in the background: poll the export until its status is
        `ready`, then download it from `url`. The owner is also emailed when it is
        ready or has failed. A CSV export reads every stored reading, a file per
        measurement and day with a column per field, plus `channels.csv` with each
        channel's unit. A Parquet export holds the hourly archive files, only for
        devices whose archive is on. Each owner has one export queued or running at a
        time, and repeating that same request returns it. Available to the mesh's
        owner and to superusers; Parquet also needs the operator role.

        Args:
            format: `csv` or `parquet`. Required.
            start: First day, as `YYYY-MM-DD` in UTC. Required.
            stop: Last day, included, as `YYYY-MM-DD` in UTC. Required. At most a year after `start`.
            node_ids: Node numbers to limit a CSV export to. Defaults to every device of the mesh.
        """

    def meshes_exports_get(self, mesh_id: str, export_id: str) -> Any:
        """Return one of the caller's exports: its status, progress in days and, once ready, a download link.

        The link is valid until `expires_at`, 24 hours after the export finished,
        and works for anyone who has it. The status then becomes `expired`. A link
        requested with an API key that expires sooner stops working with the key.
        """

    def meshes_exports_list(self, mesh_id: str) -> Any:
        """List the caller's exports of a mesh from the last 30 days, newest first.

        A ready export becomes `expired` 24 hours after it finished, when its file
        is deleted. Available to the mesh's owner and to superusers.
        """

    def meshes_nodes_get(self, mesh_id: str, node_id: int | str, *, agg: Literal['count', 'first', 'last', 'max', 'mean', 'min', 'sum'] | None = None, channel: str | None = None, payload_kind: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None, window: str | None = None) -> Any:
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

    def meshes_nodes_latest_get(self, mesh_id: str, node_id: int | str, *, lookback: str | datetime | date | None = None, payload_kind: str | None = None) -> Any:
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

    def meshes_nodes_quality_get(self, mesh_id: str, node_id: int | str, *, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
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

    def meshes_nodes_traffic_get(self, mesh_id: str, node_id: int | str, *, range: Literal['1h', '24h', '30d', '7d'] | None = None) -> Any:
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

    def meshes_stats_get(self, mesh_id: str, *, range: Literal['1h', '24h', '30d', '7d'] | None = None) -> Any:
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

    def meshes_uptime_get(self, mesh_id: str) -> Any:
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

class Sinks:
    def create(self, *, body: dict[str, Any] | None = None) -> Any:
        """Create a sink and return the credentials its consumer subscribes with. Operators only.

        The consumer connects to `broker` over TLS as `username` with the returned
        password and subscribes under `topic_filter`, where each message is one
        reading or alarm as JSON. The password is shown in this response only.
        Refused to an API key that expires.
        The caller must first accept the current sink terms. Nothing is kept if
        the broker or the pipeline cannot be set up, or if the broker does not
        yet keep sink topics private.

        Args:
            label: Name for the sink.
            streams: Readings to send: `decoded`, `derived` and `alarms`.
                Defaults to `decoded`. Derived readings are sent only by
                instances that run postprocessing, and alarms only by those that
                run quality checks.
            mesh_ids: Meshes whose every node is sent, including nodes that
                appear later. Each must be one the caller may edit, owned by an
                operator.
            device_ids: Registrations of single devices to send, under the same
                conditions.
            terms_version: The `version` of the sink terms the caller accepted.
                Required unless the instance does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def credentials_create(self, sink_id: str) -> Any:
        """Replace a sink's password and disconnect its consumers. Operators only, on the sinks they created.

        The new password is shown in this response only. The old one is kept if
        the broker cannot be told. Refused to an API key that expires.
        """

    def delete(self, sink_id: str) -> Any:
        """Delete a sink, revoke its credentials and disconnect its consumers. Operators only.

        A sink with meshes or devices attached cannot be deleted. Nothing is
        removed if the broker cannot be told. Its terms acceptances are kept.
        """

    def get(self, sink_id: str) -> Any:
        """Return one sink and how many consumers are connected to it. Operators only.

        An operator can read only the sinks they created; a superuser can read
        any. The password is never included.
        """

    def list(self) -> Any:
        """List the sinks the caller created, or every sink for a superuser. Operators only.

        Each carries how many consumers are connected, null for all of them when
        the broker cannot be asked. Passwords are never included.
        """

    def terms_acceptance_create(self, sink_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current sink terms again, renewing the sink. Only the operator who created it.

        With a retention period configured, an acceptance lapses after that
        period and the sink is paused: nothing is sent and its consumers are
        refused. Renewing a paused sink resumes it with the same credentials.
        Answers `404` on an instance that does not enforce terms.

        Args:
            terms_version: The `version` of the sink terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def terms_get(self, *, locale: str | None = None) -> Any:
        """Return the terms an operator must accept to create a sink. Operators only.

        Every statement must be accepted. Send the returned `version` back as
        `terms_version` when creating the sink. Answers `404` on an instance that
        does not enforce terms or has no sinks.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

    def update(self, sink_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a sink. Operators only, on the sinks they created.

        Any subset of the create fields may be sent, except the terms. A list
        sent replaces the current one, so an empty `mesh_ids` detaches every
        mesh. Changes the pipeline cannot be told about are rolled back.
        """

class Sources:
    def create(self, *, body: dict[str, Any]) -> Any:
        """Create a source and start bridging its remote topic into this instance. Operators only.

        The caller must first accept the current source terms. The acceptance
        is recorded with the source. Nothing is kept if the bridge cannot be set
        up.

        Args:
            server: Remote broker as `host:port`. Cannot be this instance's own
                broker or one the server has blocked.
            ssl: Connect to the remote broker over TLS. Defaults to true.
            username: Remote broker username, if it requires one.
            password: Remote broker password. Accepted but never returned.
            topic: Remote topic filter, for example `msh/EU_868/2/e/MyChannel/#`.
                `$share`, `$SYS` and filters the server has blocked, such as `#`,
                are rejected.
            qos: 0 or 1. Defaults to 1.
            terms_version: The `version` of the source terms the caller accepted.
                Required, and refused once the terms have changed, unless the
                instance does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def delete(self, source_id: str) -> Any:
        """Delete a source and stop bridging it. Operators only, on the sources they created.

        A source with meshes attached cannot be deleted. Nothing is removed if
        the bridge cannot be torn down. Its terms acceptances are kept.
        """

    def get(self, source_id: str) -> Any:
        """Return one source and the live status of its bridge. Operators only.

        An operator can read only the sources they created; a superuser can read
        any. The status is `unknown` when the broker cannot be reached to check
        it, and `paused` once its terms have lapsed.
        """

    def list(self) -> Any:
        """List the sources the caller created, or every source for a superuser. Operators only.

        Each carries its bridge's status, `unknown` for all of them when the
        broker cannot be asked. Remote passwords are never included.
        """

    def restart_create(self, source_id: str) -> Any:
        """Restart a source's bridge and return the source with its new status. Operators only, on the sources they created.

        Reapplies the source's settings on the broker and subscribes to the
        remote topic again. Use it when a source shows `connected` but its
        meshes have stopped receiving data. A paused source answers `409`, and
        `502` means the broker could not restart it.
        """

    def terms_acceptance_create(self, source_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current source terms again, renewing the source. Only the operator who created it.

        With a retention period configured, an acceptance lapses after that
        period and the source is paused. Renewing a paused source restarts its
        bridge and cancels the deletion of its meshes' data, as long as the
        grace period has not ended. Answers `404` on an instance that does not
        enforce terms.

        Args:
            terms_version: The `version` of the source terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    def terms_get(self, *, locale: str | None = None) -> Any:
        """Return the terms an operator must accept to add a source. Operators only.

        Every statement must be accepted. Send the returned `version` back as
        `terms_version` when creating the source. The footnote states how long
        the source's data is kept. Answers `404` on an instance that does not
        enforce terms.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

    def update(self, source_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a source and reconfigure its bridge. Operators only, on the sources they created.

        Any subset of the create fields may be sent. The update is rolled back
        if the bridge cannot be reconfigured. A paused source is updated
        without touching the broker. Send an empty `password` to remove it.
        """

class Status:
    def email_get(self) -> Any:
        """Report whether the instance's emails are being accepted by its mail server. Superusers only.

        Covers every email registry sends: alarms and their summaries, sign up,
        password resets, terms and status notices. `ok` is false while the most
        recent one failed to send, and turns true again with the next success.
        It says nothing about delivery beyond the mail server, such as spam
        filtering. Counts cover the last 24 hours and start empty after Redis is
        cleared.
        """

class TelemetryVariants:
    def delete(self, telemetry_variant_id: str) -> Any:
        """Delete a telemetry variant. Superusers only."""

    def get(self, telemetry_variant_id: str) -> Any:
        """Return one telemetry variant."""

    def list(self) -> Any:
        """List the known telemetry variants, such as device or environment metrics.

        Variants are registered automatically as devices report them, so there is
        no way to create one here.
        """

    def measurements_get(self, telemetry_variant_id: str, link_id: str) -> Any:
        """Return one measurement channel."""

    def measurements_list(self, telemetry_variant_id: str) -> Any:
        """List the measurement types reported under this telemetry variant."""

    def update(self, telemetry_variant_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a telemetry variant. Its payload kind is fixed. Superusers only.

        The expected reading interval set here is used to judge whether devices
        reporting this variant are publishing as often as they should.
        """

class Terms:
    def get(self, *, locale: str | None = None) -> Any:
        """Return the account terms, which signing up accepts.

        They cover the account only (Terms of Use and Privacy Policy): signing up
        stores no mesh data. Creating a mesh on the default broker accepts the
        mesh terms instead. Every statement must be accepted. Send the returned
        `version` back as `terms_version` when signing up. They never lapse.
        Answers `404` on an instance that does not enforce terms.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

class AsyncAlgorithms:
    async def list(self) -> Any:
        """List the functions available to postprocessing steps.

        Each entry declares the inputs it needs, the outputs it produces and the
        parameters it accepts.
        """

class AsyncDataDeletions:
    async def list(self, *, mesh_id: str | None = None, status: str | None = None) -> Any:
        """List scheduled deletions of stored readings, newest first. Superusers only.

        A mesh's readings are scheduled for deletion when the mesh is deleted,
        moved off its source, or its source's terms lapse. They stay in place
        until `delete_after`, then are deleted from both the time-series store
        and the archive.

        Args:
            status: `pending`, the default, `cancelled`, `done`, or `all`.
            mesh_id: Restrict to one mesh.
        """

    async def run(self, deletion_id: str) -> Any:
        """Delete the readings of a scheduled deletion within a minute, without waiting for `delete_after`. Superusers only.

        Use it when a mesh's data has to go before its grace period ends, for
        example at its owner's request, after deleting the mesh. Only a pending
        deletion can be run. Its `delete_after` becomes now, and the instance's
        lifecycle worker deletes the readings from the time-series store and the
        archive within about a minute; follow its `status` in the deletion list.
        A deletion of readings older than the owner's plan keeps deletes only
        those the plan already drops today; the daily trim takes the rest as they
        age.
        If that fails, the deletion stays pending, with the error in
        `last_error`, and is tried again a minute later.

        Readings still on their way to storage when the deletion runs can arrive
        after it. Every done deletion is repeated once a day for a week, so these
        are removed within a day.

        The archive is deleted by hour, so for a mesh moved off its source, the
        readings of the hour the move happened in go too, including any stored
        after it.
        """

class AsyncDetectors:
    async def list(self) -> Any:
        """List the alarm detectors and what each one needs to trigger.

        - `scope`: whether an alarm of this kind watches one `measurement` channel or
        the whole `device`.
        - `requires` is the device config that must also be set before the
        detector can trigger in the first place.
        """

class AsyncDevices:
    async def alarm_rules_create(self, device_uuid: str, *, body: dict[str, Any]) -> Any:
        """Create an alarm on one of the device's channels, or on the whole device.

        A channel takes up to 10, so one can warn at 30 and another be critical
        at 40. Nothing is saved if the stream tier cannot be notified.

        Args:
            channel: Channel to watch. Required, except for `absence`, which watches the whole device.
            detector: What to check. See GET /detectors. Required.
            name: Name shown in the console and in emails.
            severity: `critical` alarms are emailed at once, `warning` ones may wait for a summary.
                Defaults to `warning`.
            is_enabled: False creates it paused.
            valid_min: Alarm below this value. `range` needs this, `valid_max` or both.
            valid_max: Alarm above this value.
            duration_seconds: How long the same value (`flat_value`) or the silence (`absence`) lasts
                before it alarms, from 60 seconds to 30 days. Required for both.
        """

    async def alarm_rules_delete(self, device_uuid: str, rule_id: str) -> Any:
        """Delete an alarm. Alarms it already raised stay in the history."""

    async def alarm_rules_list(self, device_uuid: str) -> Any:
        """List the alarm rules of a device, on its channels and on the device as a whole."""

    async def alarm_rules_update(self, device_uuid: str, rule_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Change an alarm, or pause it with `is_enabled`.

        Fields left out keep their value, and null clears a limit. Its channel
        and detector are fixed. Nothing is saved if the stream tier cannot be
        notified.
        """

    async def create(self, *, body: dict[str, Any]) -> Any:
        """Register a device on a mesh the caller owns.

        Registering a gateway authorizes its traffic to be decoded. A
        device can only move to another mesh once its current registration has
        been disallowed.
        """

    async def delete(self, device_uuid: str) -> Any:
        """Delete a device registration.

        The device is deregistered from the decoder first, and the record is
        kept if that fails.
        """

    async def get(self, device_uuid: str) -> Any:
        """Return one registered device.

        Rejected registrations are visible only to the mesh's owner.
        """

    async def list(self, *, archive_enabled: bool | None = None, has_postprocessing: bool | None = None, is_allowed: bool | None = None, is_gateway: bool | None = None, limit: int | None = None, mesh_id: str | None = None, mesh_id__in: str | list[str] | None = None, mesh_id__not_in: str | list[str] | None = None, offset: int | None = None, ordering: str | list[Literal['-created_at', '-last_seen', '-name', '-node_id', 'created_at', 'last_seen', 'name', 'node_id']] | None = None, search: str | None = None, telemetry_variant: str | list[str] | None = None, telemetry_variant__all: str | list[str] | None = None, telemetry_variant__none: str | list[str] | None = None) -> Any:
        """List the devices the caller may read, or every device for a superuser.

        Alongside devices on their own meshes, this includes those on public
        meshes. Rejected registrations are shown only to the mesh's owner.

        Without `limit` the response is the whole list. With it, the response is
        one page: `results`, the total `count` after the filters, and the `next`
        and `previous` page links. `limit` is capped at 500, and a `limit` that is
        not a positive integer is ignored, returning the whole list.
        """

    async def measurements_get(self, device_uuid: str, measurement_id: str) -> Any:
        """Return one of this device's measurement channels."""

    async def measurements_list(self, device_uuid: str) -> Any:
        """List the measurement channels this device produces, measured and computed alike.

        Entries appear on their own as telemetry arrives.
        """

    async def postprocessings_backfills_create(self, device_uuid: str, postprocessing_id: str, *, body: dict[str, Any]) -> Any:
        """Recompute a postprocessing's derived channels over stored history.

        Readings already stored between `start` and `stop` are run through the
        postprocessing with the calibration in force when each was taken, and
        the results replace any derived values stored for the same times.
        Backfilled values are stored and archived but never raise alarms. The
        request is queued and runs within about a minute; its progress is
        reported in `status`. The postprocessing must be runnable, although it
        does not need to be enabled.

        Args:
            start: Start of the range to recompute.
            stop: End of the range. Defaults to now. At most 90 days after `start`.
            include_dependants: Also recompute every enabled postprocessing that reads this one's outputs. Defaults
                to false.
        """

    async def postprocessings_backfills_list(self, device_uuid: str, postprocessing_id: str) -> Any:
        """List the backfills requested for a postprocessing and how they went, oldest first."""

    async def postprocessings_calibrations_create(self, device_uuid: str, postprocessing_id: str, *, body: dict[str, Any]) -> Any:
        """Record a calibration for one step, in force from `valid_from` onwards.

        History is kept: readings are processed with the calibration in force
        when they were taken, so recalibrating a sensor never rewrites the
        past. Every required calibration parameter of the step's algorithm
        must be given. Rolled back if the stream tier cannot be notified.

        Args:
            step_key: Step being calibrated.
            params: Calibration parameters of the step's algorithm.
            valid_from: Time at which this calibration takes effect. Defaults to now.
        """

    async def postprocessings_calibrations_delete(self, device_uuid: str, postprocessing_id: str, calibration_id: str) -> Any:
        """Delete a calibration recorded by mistake.

        Refused when it would leave an enabled postprocessing without a
        calibration it needs. To change a calibration from some point onwards,
        record a new one instead.
        """

    async def postprocessings_calibrations_list(self, device_uuid: str, postprocessing_id: str) -> Any:
        """List the calibration history of a postprocessing, per step and oldest first."""

    async def postprocessings_create(self, device_uuid: str, *, body: dict[str, Any] | None = None) -> Any:
        """Attach a blueprint to a device.

        Slots not given in `input_bindings` are bound to the device's channel
        named by their `default_channel` when it has one. The derived channels
        the blueprint produces are registered on the device straight away, so
        alarms can be created on them before any data arrives. A postprocessing
        starts disabled unless `is_enabled` is set, and can only be enabled
        once every slot is bound and every step that needs one has a
        calibration. Changes are rolled back if the stream tier cannot be
        notified.

        Args:
            blueprint_id: Blueprint to attach, the caller's own or a public one. Required.
            blueprint_version: Version number. Defaults to the latest.
            input_bindings: {slot: measurement id of this device}.
            output_prefix: Prepended to every derived field name, so a blueprint can run twice on one device.
            tolerance_seconds: Maximum distance between samples joined into one row. Defaults to half the device's
                reading interval.
            is_enabled: Start running straight away. Defaults to false.
        """

    async def postprocessings_delete(self, device_uuid: str, postprocessing_id: str) -> Any:
        """Detach a blueprint from a device.

        Its derived channels are removed from the device, while readings
        already stored remain queryable. Refused while another postprocessing
        on the device reads one of those channels.
        """

    async def postprocessings_get(self, device_uuid: str, postprocessing_id: str) -> Any:
        """Return one blueprint attachment on a device."""

    async def postprocessings_list(self, device_uuid: str) -> Any:
        """List the blueprints attached to a device, with their wiring, outputs and state.

        `problems` lists what keeps a postprocessing from being enabled, and is
        empty once it can run.
        """

    async def postprocessings_update(self, device_uuid: str, postprocessing_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Rewire, move to another version, or enable or disable a postprocessing.

        Moving to another version keeps bindings for slots it still declares
        and calibrations for steps with the same key and algorithm. Derived
        channels the new wiring no longer produces are removed from the device,
        which is refused while another postprocessing reads them. Changes are
        rolled back if the stream tier cannot be notified.

        Args:
            blueprint_version: Version number of the same blueprint.
            input_bindings: {slot: measurement id of this device}. Null unbinds a slot. Slots not given keep
                their binding.
            output_prefix: Prepended to every derived field name.
            tolerance_seconds: Maximum distance between samples joined into one row. Null uses half the device's
                reading interval.
            is_enabled: Run or stop the postprocessing.
        """

    async def telemetry_variants_list(self, device_uuid: str) -> Any:
        """List the telemetry types this device has been seen reporting.

        Entries appear on their own as telemetry arrives and cannot be edited here.
        """

    async def update(self, device_uuid: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a registered device.

        Position and identity fields are filled in from what the device reports
        until they are set here, after which the values given take precedence.
        Disallowing a gateway stops its traffic being decoded. Turning a node into
        a gateway registers it with the decoder, which refuses a node number that
        another allowed gateway on the instance already uses.

        `archive_enabled` stores the device's readings in the Parquet archive from
        then on. It is accepted only on a mesh owned by an operator and on
        instances that run the archive. Turning it off stops storing new readings
        and keeps those already stored.

        Nothing in the request is applied if the pipeline cannot be told about a
        change to `archive_enabled`, `is_allowed` or `is_gateway`.
        """

class AsyncHealth:
    async def get(self) -> Any:
        """Report whether the service and its database are reachable."""

class AsyncMeasurements:
    async def create(self, *, body: dict[str, Any]) -> Any:
        """Add a measurement type to the shared catalog. Superusers only."""

    async def delete(self, measurement_id: str) -> Any:
        """Remove a measurement type from the catalog. Superusers only."""

    async def get(self, measurement_id: str) -> Any:
        """Return one measurement type."""

    async def list(self, *, field_name: str | None = None, kind: Literal['computed', 'device', 'telemetry'] | None = None, payload_kind: str | None = None) -> Any:
        """List the shared catalog of measurement types and their units.

        Sensor fields are named `telemetry:<variant>`. Blueprint outputs from
        every postprocessing share `computed:derived`, and data quality metrics
        use `computed:quality`.

        Args:
            kind: Restrict to one namespace, one of `telemetry`, `device` or
                `computed`.
            payload_kind: Restrict to one exact payload kind, such as
                `telemetry:environment_metrics`.
            field_name: Restrict to one field name, such as `temperature`.
        """

    async def update(self, measurement_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a measurement type. Its payload kind and field name are fixed. Superusers only."""

class AsyncMeshes:
    async def alarm_rules_list(self, mesh_id: str) -> Any:
        """List the alarm rules of every device on a mesh.

        Rules on rejected registrations are shown only to the mesh's owner.
        """

    async def create(self, *, body: dict[str, Any]) -> Any:
        """Create a mesh owned by the caller.

        A mesh on the default broker needs its mesh terms accepted, which are
        recorded with it. A mesh on a source is covered by the source's terms.

        Args:
            source_id: Source the mesh's traffic is bridged from, which must be
                one the caller created, or any source for a superuser. Leave
                unset for traffic on this instance's own broker.
            discover_gateways: Register gateways automatically once one of their
                packets decodes with this mesh's channel and pre-shared key.
                Defaults to `false`. Only an operator may switch it on for a mesh
                with a default or blank key.
            protocol: Meshtastic protocol version the mesh's devices run, which
                its packets are decoded with. Defaults to `2.8`. A version past
                its sunset is refused. Readings are stored in the same units
                whatever the version.
            terms_version: The `version` of the mesh terms accepted. Required
                without a source, ignored with one, and ignored on an instance
                that does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def delete(self, mesh_id: str) -> Any:
        """Delete a mesh and every device registered on it.

        Its gateways are deregistered from the decoder and its broker login is
        revoked first, and nothing is removed if that fails. The mesh's stored readings are deleted after the
        grace period, so export them first if they are needed.
        """

    async def devices_list(self, mesh_id: str, *, telemetry_variant: str | list[str] | None = None, telemetry_variant__all: str | list[str] | None = None, telemetry_variant__none: str | list[str] | None = None) -> Any:
        """List every device registered on this mesh, gateways and nodes alike.

        A public mesh's devices are readable without credentials. Rejected
        registrations and admin keys are shown only to the mesh's owner. The
        list is always complete, for maps that need every device at once.
        """

    async def gateway_broker_create(self, mesh_id: str) -> Any:
        """Create this mesh's broker login, or replace its password.

        Every gateway of the mesh uses the same login, which may only publish
        that gateway's own Meshtastic traffic. Replacing the password disconnects
        the mesh's gateways until the new one is entered on each of them. The
        current password is kept if the broker cannot be told. Refused to an API
        key that expires, and with `409` while the mesh takes its traffic from a
        source.
        """

    async def gateway_broker_get(self, mesh_id: str) -> Any:
        """Return the MQTT broker and the login this mesh's gateways connect with.

        Only the mesh's owner and superusers can read it. Answers `404` until a
        login has been created, while the mesh takes its traffic from a source,
        and when this instance has no broker for gateways.
        """

    async def get(self, mesh_id: str) -> Any:
        """Return one mesh.

        A public mesh is readable without credentials. The pre-shared key, the
        source, the terms status and the count of archived devices are included
        only for the mesh's owner and superusers.
        """

    async def links_list(self, mesh_id: str, *, node_id: int | str | None = None, since: Literal['24h', '30d', '7d'] | None = None) -> Any:
        """List the radio links heard on this mesh, longest first.

        A link is one node heard by another, as one source reports it:
        `traceroute` hops, `neighborinfo` reports, or `direct` receptions by a
        gateway with no hop in between. Each is directional, since the SNR is
        measured by the receiving node, so a pair heard both ways has two links.
        Direct links are added once an hour. Links not heard for 30 days are
        deleted. Each end carries the registered device's name and position,
        so the links can be labelled and mapped without listing the mesh's
        devices. A public mesh's links are readable without credentials.

        Args:
            since: Maximum time since a link was last heard, one of `24h`, `7d`
                or `30d`. Defaults to `7d`.
            node_id: Only links to or from this node.
        """

    async def list(self, *, owned: bool | None = None, source_id: str | None = None) -> Any:
        """List the meshes the caller may read, or every mesh for a superuser.

        Alongside their own, this includes public meshes. Without credentials,
        only public meshes are listed. The pre-shared key, the source, the
        terms status and the count of archived devices are included only for
        meshes the caller owns, or every mesh for a superuser.

        Args:
            owned: Restrict to meshes the caller owns. Defaults to false.
            source_id: Restrict to meshes bridged from one source. Matches
                only meshes the caller owns, or any mesh for a superuser.
        """

    async def terms_acceptance_create(self, mesh_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current mesh terms again, renewing the mesh. Its owner only.

        With a retention period configured, an acceptance lapses after that
        period and the mesh is paused: its gateways are deregistered and its
        readings are scheduled for deletion. Renewing resumes it and cancels the
        deletion, as long as the grace period has not ended. A mesh on a source
        is covered by the source's terms and answers `409`. Answers `404` on an
        instance that does not enforce terms.

        Args:
            terms_version: The `version` of the mesh terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def terms_get(self, *, locale: str | None = None) -> Any:
        """Return the terms an owner accepts to create a mesh on the default broker.

        Every statement must be accepted. Send the returned `version` back as
        `terms_version` when creating the mesh, or when moving a mesh from a
        source onto the default broker. The footnote states how long the mesh's
        data is kept. Answers `404` on an instance that does not enforce terms.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

    async def traceroutes_list(self, mesh_id: str, *, before: str | datetime | date | None = None, limit: int | None = None, node_id: int | str | None = None) -> Any:
        """List the traceroutes heard on this mesh, newest first.

        A traceroute heard by several gateways is listed once, with the most
        complete route any of them saw. `towards` runs from the node that started
        the traceroute to its target and `back` returns; each SNR is the one
        measured on arriving at the next node. A reply carries both directions,
        a request only the hops taken so far. Traceroutes are kept 30 days. A
        public mesh's traceroutes are readable without credentials.

        Args:
            limit: Number of traceroutes to return, up to 500. Defaults to 50.
            before: Only traceroutes heard before this time, as an ISO 8601
                timestamp. Pass the `heard_at` of the last one received to read
                the next page.
            node_id: Only traceroutes from, to or through this node.
        """

    async def update(self, mesh_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a mesh.

        Changing the channel_id, the pre-shared key, the source or the protocol
        redistributes them to every allowed gateway on the mesh, and the whole
        update is rolled back if that fails. Once the source changes, the mesh's
        gateways are only accepted through the new one.

        Args:
            source_id: Source to bridge the mesh's traffic from, which must be one
                the caller created, or any source for a superuser, and not paused.
                Null moves it to the default broker. Moving a mesh off a source
                schedules the readings stored until then for deletion after the
                grace period; moving it back within that period cancels it.
            discover_gateways: Register gateways automatically once one of their
                packets decodes with this mesh's channel and pre-shared key. A
                gateway is skipped when another mesh shares the same source,
                channel and key, when it is registered elsewhere, or when it was
                rejected on this mesh. Switching it off keeps the gateways
                already found. Only an operator may switch it on for a mesh with
                a default or blank key.
            protocol: Meshtastic protocol version the mesh's devices run. Packets
                received after the change are decoded with it; readings already
                stored are left as they are. A version past its sunset is refused,
                unless the mesh is already on it.
            terms_version: The `version` of the mesh terms accepted. Required when
                moving the mesh onto the default broker unless it already holds a
                current acceptance, or the instance does not enforce terms;
                ignored otherwise.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

class AsyncMetrics:
    async def get(self) -> Any:
        """Return totals for registered owners, meshes, devices and active gateways."""

class AsyncOperatorRequests:
    async def get(self, request_id: str) -> Any:
        """Return one operator request. Superusers only."""

    async def list(self, *, status: str | None = None) -> Any:
        """List operator requests, newest first. Superusers only.

        Args:
            status: `pending`, the default, `approved`, `rejected`, or `all`.
        """

    async def update(self, request_id: str, *, body: dict[str, Any]) -> Any:
        """Approve or reject a pending operator request. Superusers only.

        Approving makes the requester an operator. The requester is emailed
        the decision, and the decision stands even if that email fails. Refused
        to an API key that expires.

        Args:
            decision: `approve` or `reject`. Required.
            note: Message to the requester, included in the email. Optional.
        """

class AsyncOwners:
    async def create(self, *, body: dict[str, Any]) -> Any:
        """Register an owner and sign it in with a session cookie.

        Signing up accepts the current account terms, which are recorded. A new
        owner stays inactive until its email address is verified, and until then
        can only reach its own account. Signing up does not return an API key:
        keys for scripts can be created once the address is verified.

        Args:
            terms_version: The `version` of the account terms accepted, as
                served by the terms endpoint. Required, and refused once the
                terms have changed, unless the instance does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
            next: Frontend page the verification link leads to once the email is
                verified. Optional, and limited to the pages the instance allows,
                such as `/start`.
        """

    async def csrf_cookie_get(self) -> Any:
        """Set the CSRF cookie a browser client needs before logging in."""

    async def delete(self, owner_id: str) -> Any:
        """Remove an owner, along with their meshes, devices, blueprints and sinks. Superusers only.

        Their gateways are deregistered from the decoder and the credentials of
        their sinks revoked first, and nothing is removed if that fails.
        Blueprints other owners' devices still use are kept without an owner,
        editable by superusers only.
        """

    async def get(self, owner_id: str) -> Any:
        """Return one owner.

        The full record comes back when the caller is the owner being requested, or
        a superuser. Everyone else gets the public fields only.
        """

    async def list(self) -> Any:
        """List registered owners.

        A superuser sees the full record for every owner. Everyone else,
        including an authenticated owner reading their own row, gets the public
        fields only, so that the rows are all the same shape. Use the profile
        route to read your own record in full.
        """

    async def login_create(self, *, body: dict[str, Any]) -> Any:
        """Sign in with email and password, returning the owner's record and a session cookie.

        An owner whose email is not verified yet is signed in too, with `is_active`
        false in the record, and can only reach its own account until it verifies.
        Attempts are limited per email and source address; once the limit is
        reached even the correct password is refused with `429` for about a minute.
        """

    async def logout_create(self) -> Any:
        """End the current session."""

    async def me_api_keys_create(self, *, body: dict[str, Any]) -> Any:
        """Create an API key and return it.

        The key is shown in this response only and cannot be retrieved again.
        Refused to an API key that expires, and with a 409 to an account that
        already has 20 keys. Expired keys do not count.

        Args:
            name: Name to tell the key apart by. Required, up to 100 characters.
            expires_in: How long the key works: `24h`, `7d`, `30d`, or `never`.
                Required. A key that never expires gives access to the account
                until it is revoked, so prefer one that does.
        """

    async def me_api_keys_delete(self, key_id: str) -> Any:
        """Revoke one of the authenticated owner's API keys. It stops working immediately.

        Refused to an API key that expires.
        """

    async def me_api_keys_list(self) -> Any:
        """List the authenticated owner's API keys, newest first.

        Expired keys are listed until they are revoked. The keys themselves are
        never included.
        """

    async def me_change_password_create(self, *, body: dict[str, Any]) -> Any:
        """Change the authenticated owner's password, confirming the current one first.

        The new password must differ from the current one. The session that made the change
        stays signed in. Other sessions of the owner are signed out. Refused to an API key that
        expires.
        """

    async def me_delete(self) -> Any:
        """Delete the authenticated owner, along with their meshes, devices, blueprints and sinks.

        Their gateways are deregistered from the decoder and the credentials of
        their sinks revoked first, and nothing is removed if that fails.
        Blueprints other owners' devices still use are kept without an owner,
        editable by superusers only.
        """

    async def me_devices_get(self, *, owned: bool | None = None) -> Any:
        """List the devices the authenticated owner may access, across all their meshes.

        Args:
            owned: Restrict to devices on meshes the caller owns. Defaults to false,
                which adds those on public meshes, or every device for a superuser.
        """

    async def me_gateway_broker_get(self) -> Any:
        """Return the MQTT broker and login a gateway uses to send its mesh's traffic here.

        Every gateway shares the same login, which may only publish Meshtastic
        traffic. A gateway's packets are stored once it is registered on a mesh,
        by its owner or by gateway discovery. Answers `404` when this instance has
        no broker for gateways, in which case its administrator provides one.
        """

    async def me_get(self) -> Any:
        """Return the authenticated owner's own record."""

    async def me_operator_request_create(self, *, body: dict[str, Any]) -> Any:
        """Ask for the operator role, which lets an owner create sources.

        Every superuser is emailed and one of them approves or rejects the
        request. Only one request can be pending at a time, and an owner who
        is already an operator cannot file one. Limited to 3 requests a day.

        Args:
            reason: Reason the role is needed. Shown to superusers. Required.
        """

    async def me_operator_request_get(self) -> Any:
        """Return the caller's most recent operator request and its status."""

    async def me_plan_get(self) -> Any:
        """Return the caller's plan, its limits, and how much of each the account uses.

        An account without a plan granted by a superuser is on Free. When
        `limits_enabled` is false the instance limits nobody, and superusers are
        never limited. `limit_hits` lists the limits of the current plan the
        account reached: the first time for each, its owner is emailed an offer
        of a higher plan.

        `usage` can be over `limits` after a plan ends. Nothing is removed for
        it: what the account holds keeps working, and only new meshes, devices,
        sources and sinks are refused until it is back under the limit.
        """

    async def me_plan_request_create(self, *, body: dict[str, Any]) -> Any:
        """Ask for a plan for some months, which a superuser approves or rejects.

        Every superuser is emailed. Billing, where the plan has a price, is
        arranged with the cooperative directly. Once approved, the caller starts
        the plan when they are ready, and its months count from then. Only one
        request can be open at a time, pending or approved and not started. The
        plan cannot be the one the caller is already on, unless that plan has an
        end: asking for it again renews it. Limited to 3 requests a day.

        Args:
            plan: Code of a plan from the plan list. Required.
            reason: What the plan is for. Shown to superusers. Required.
            months: How long the plan is wanted for, from 1 to 36 months. Required.
        """

    async def me_plan_request_get(self) -> Any:
        """Return the caller's most recent plan request and its status."""

    async def me_plan_request_start_create(self) -> Any:
        """Start the caller's approved plan request, and return the plan it puts them on.

        The account moves to the plan now, replacing any earlier one, and the
        approved months count from now: a started plan cannot be paused or
        started again. When they run out, the account returns to Free. Answers
        `409` when no approved request is waiting to start.
        """

    async def me_resend_verification_create(self, *, body: dict[str, Any] | None = None) -> Any:
        """Send a fresh verification email to the authenticated owner.

        Args:
            next: Frontend page the new link leads to once the email is verified.
                Optional, and limited to the pages the instance allows, such as
                `/start`.
        """

    async def me_terms_acceptance_create(self, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current account terms, when they have changed since signing up.

        Account terms never lapse, so this pauses and resumes nothing. Answers
        `404` on an instance that does not enforce terms.

        Args:
            terms_version: The `version` of the account terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def me_update(self, *, body: dict[str, Any] | None = None) -> Any:
        """Update the authenticated owner's name, email address, or email preferences.

        Changing the email address deactivates the account until the new one
        is verified, and sends a fresh verification email. An API key that
        expires cannot change it.

        Args:
            alarm_email_cooldown_seconds: Length of a device's alarm window,
                in seconds. The first alarm on a device is emailed straight
                away; any further alarms on that device during the window are
                sent as one summary when it ends. Accepts 0 (email on every
                alarm, no summaries) up to 2592000 (30 days). Leave unset or
                null to use the server default.
            status_alerts_enabled: Email me when a source I created stays
                disconnected or stops receiving messages, a sink I created
                with meshes or devices attached has nobody connected, or a
                device on a mesh I own runs a newer protocol than the mesh
                declares. Defaults to false. Superusers are always emailed
                about silent sources.
            source_rate_alerts_enabled: Email me when a source I created
                averages more messages per second over an hour than this
                instance allows. Defaults to false. Superusers are always
                emailed about busy sources.
        """

    async def plan_delete(self, owner_id: str) -> Any:
        """Revoke an owner's plan, which returns the account to Free. Superusers only.

        Nothing the account holds is removed; anything beyond the Free limits
        stays, and only new meshes, devices, sources and sinks are refused. While
        plans are enforced, readings older than Free keeps are scheduled for
        deletion after the grace period, as any deletion is, and the deletion is
        cancelled if the account is granted a plan that keeps them first. The
        owner is emailed the Free limits and the date of that deletion; an
        account already on Free is left as it is and not emailed.
        """

    async def plan_get(self, owner_id: str) -> Any:
        """Return an owner's plan, limits and usage. Superusers only."""

    async def plan_update(self, owner_id: str, *, body: dict[str, Any]) -> Any:
        """Put an owner on a plan from now, with limits of their own where agreed. Superusers only.

        Replaces any earlier grant, including its limits and end. The owner is emailed
        the plan, its limits and the note, and the date of any deletion the move
        schedules. Nothing the account already holds is removed if the new limits
        are lower; only new meshes, devices, sources and sinks are refused. A
        plan that keeps readings for less time schedules the older ones for
        deletion after the grace period, while plans are enforced. A plan that
        keeps every reading cancels any such deletion still pending. One that
        only keeps them longer leaves its date, and deletes only what that plan
        does not keep by then.

        Args:
            plan: Code of the plan. Required.
            max_meshes: Meshes for this account, in place of the plan's. Null
                keeps the plan's.
            max_active_devices: Active devices for this account. Null keeps the
                plan's.
            max_sources: Sources for this account. Null keeps the plan's.
            max_sinks: Sinks for this account. Null keeps the plan's.
            note: Why the plan was granted, for example the agreement it comes
                from. Shown to the owner.
            months: Months the plan lasts, from 1 to 36, after which the account
                returns to Free. Null, the default, keeps it until revoked.
        """

    async def request_password_reset_create(self, *, body: dict[str, Any]) -> Any:
        """Email a password reset link.

        The response is the same whether or not the address is registered, so it
        cannot be used to discover accounts.
        """

    async def reset_password_create(self, *, body: dict[str, Any]) -> Any:
        """Set a new password using the token from the password reset link.

        The token works once and expires after one hour by default. An invalid or
        expired token is refused with `400`; request a new link to try again.

        Args:
            token: The token from the password reset link. Required.
            new_password: The new password. Required.
        """

    async def update(self, owner_id: str, *, body: dict[str, Any]) -> Any:
        """Change an owner's role. Superusers only, and refused to an API key that expires.

        Args:
            role: `member`, the default, or `operator`, which may also manage
                sources and archive devices. Granting `operator` also approves any
                pending operator request from this owner, without emailing them.
                Taking it away stops archiving the owner's devices, and the role
                is kept if the pipeline cannot be told.
        """

    async def verify_email_get(self, *, token: str) -> Any:
        """Confirm an owner's email address using the token from the verification link."""

class AsyncPlanLimitHits:
    async def list(self, *, current: str | None = None, kind: str | None = None, plan: str | None = None) -> Any:
        """List the accounts held to a limit of their plan, most recent first. Superusers only.

        An account is listed once per plan and limit, with how often and when it
        was refused something, or had a heard device rejected, for lack of room,
        and when it was emailed an offer of a higher plan. The list stays empty
        while the instance does not limit accounts.

        Args:
            plan: Code of a plan. Defaults to every plan.
            kind: `meshes`, `active_devices`, `sources` or `sinks`. Defaults to every limit.
            current: `true`, the default, lists only limits of the plan each account is
                on now; `false` also lists those of plans it has since left.
        """

class AsyncPlanRequests:
    async def get(self, request_id: str) -> Any:
        """Return one plan request. Superusers only."""

    async def list(self, *, status: str | None = None) -> Any:
        """List plan requests, newest first. Superusers only.

        Args:
            status: `pending`, the default, `approved`, `rejected`, or `all`.
        """

    async def update(self, request_id: str, *, body: dict[str, Any]) -> Any:
        """Approve or reject a pending plan request. Superusers only.

        Approving does not change the requester's plan yet: they are emailed to
        start it from their plan page, and its months count from then. Until
        they do, rejecting the approved request withdraws it. The decision
        stands even if the email fails.

        Args:
            decision: `approve` or `reject`. Required.
            note: Message to the requester, included in the email and kept on
                the grant. Optional.
            months: Months to approve, from 1 to 36, in place of those asked
                for. Defaults to the requested months.
        """

class AsyncPlans:
    async def list(self) -> Any:
        """List the plans an account can be on, with their limits and prices, cheapest first.

        Prices are in euros, without VAT, and null where they are agreed with
        each account. Superusers also see the plans kept for grants only.
        """

    async def partial_update(self, plan_code: str, *, body: dict[str, Any] | None = None) -> Any:
        """Change a plan's name, description, limits or prices. Superusers only.

        The new limits apply to every account on the plan straight away, except
        where an account's grant sets its own. Nothing an account already holds
        is removed when a limit goes down; only new meshes, devices, sources and
        sinks are refused. A shorter `retention_days` schedules the readings it
        no longer keeps for deletion after the grace period, for every account
        on the plan.

        Args:
            name: Name shown to owners.
            description: Short description shown to owners.
            max_meshes: Meshes per account. Null is unlimited.
            max_active_devices: Active devices per account. Null is unlimited.
            max_sources: Sources per account. Null is unlimited.
            max_sinks: Sinks per account. Null is unlimited.
            retention_days: Days of readings kept, deleted daily past that while
                plans are enforced. Null keeps them for as long as the terms do.
            monthly_price: Euros per month, without VAT. Null is agreed with
                each account.
            yearly_price: Euros for a year paid at once, without VAT. Null is
                agreed with each account.
            operator_monthly_price: Euros per month, without VAT, that the
                operator role adds to the plan. Null where it is not offered at
                a set price.
            is_public: Whether owners see the plan and can ask for it.
            sort_order: Position in the list, lowest first.
        """

class AsyncPostprocessingBackfills:
    async def claim_create(self, backfill_id: str) -> Any:
        """Claim a pending backfill for processing and return everything needed to run it. Superusers only.

        Only one caller can claim a backfill. A backfill left running for over
        an hour is presumed abandoned and can be claimed again.
        """

    async def list(self, *, status: Literal['done', 'failed', 'pending', 'running'] | None = None) -> Any:
        """List backfills across every device, oldest first. Superusers only.

        Args:
            status: Restrict to one status, such as `pending`.
        """

    async def update(self, backfill_id: str, *, body: dict[str, Any]) -> Any:
        """Record how a claimed backfill finished. Superusers only.

        Args:
            status: `done` or `failed`.
            points_published: Derived values published.
            error: Reason for the failure.
        """

class AsyncPostprocessingBlueprints:
    async def create(self, *, body: dict[str, Any]) -> Any:
        """Create a postprocessing blueprint together with its first version.

        A version declares the input slots it reads and an ordered list of
        steps. Each step runs one algorithm, takes its inputs from a slot or
        from an earlier step's output, and names the derived channels its
        outputs are stored as. Calibration parameters are not set here: each
        device supplies its own when the blueprint is attached to it.

        Args:
            name: Unique among the caller's blueprints.
            description: Free text.
            is_public: Lets any owner attach the blueprint to their devices. Defaults to false.
            inputs: Input slots, each with an optional `default_channel`.
            steps: Steps, each with a `key` that stays the same across versions.
            notes: Free text describing this version.
        """

    async def delete(self, blueprint_id: str) -> Any:
        """Delete a blueprint and all of its versions.

        Refused while any device still uses one of its versions.
        """

    async def get(self, blueprint_id: str) -> Any:
        """Return one postprocessing blueprint and its latest version."""

    async def list(self, *, owned: bool | None = None) -> Any:
        """List the postprocessing blueprints the caller may use: their own and public ones.

        A superuser sees every blueprint.

        Args:
            owned: Restrict to the caller's own blueprints, excluding public ones.
        """

    async def update(self, blueprint_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Rename or describe a blueprint, or change whether it is public.

        Steps cannot be changed here: create a new version instead. Making a
        blueprint private does not detach it from devices already using it.
        """

    async def versions_create(self, blueprint_id: str, *, body: dict[str, Any]) -> Any:
        """Add a version of a blueprint.

        Versions are immutable, so this is how a blueprint's steps change.
        Devices keep running the version they use until they are moved to the
        new one. Keeping a step's `key` and algorithm lets a device keep its
        calibration when it moves.

        Args:
            inputs: Input slots, each with an optional `default_channel`.
            steps: Steps, each with a `key` that stays the same across versions.
            notes: Free text describing what changed.
        """

    async def versions_get(self, blueprint_id: str, number: int) -> Any:
        """Return one version of a blueprint and its steps."""

    async def versions_list(self, blueprint_id: str) -> Any:
        """List every version of a blueprint, oldest first."""

class AsyncProtocols:
    async def list(self) -> Any:
        """Return the Meshtastic protocol versions a mesh can be declared on, oldest first.

        Each version carries its status and sunset date. A deprecated version is still
        decoded, and owners of meshes on it are reminded to move. A version past its sunset
        can no longer be chosen for a mesh, but meshes already on it keep decoding.
        Readings are stored in the same units and channel names whatever the version.
        """

class AsyncReadings:
    async def archive_meshes_credentials_create(self, mesh_id: str) -> Any:
        """Issue temporary S3 credentials that can read this mesh's archive and nothing else.

        Use them with DuckDB, pandas or any S3 client to query the archive as a
        partitioned dataset. The secret is shown in this response only. The
        credentials cannot be revoked and stay valid until `expires_at`, even if
        the caller loses access to the mesh in the meantime. Requested with an API
        key that expires, they stop working no later than the key, and a key with
        less than 15 minutes left is refused. Available to the mesh's owner while
        they are an operator, and to superusers.
        """

    async def archive_meshes_get(self, mesh_id: str, *, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
        """List the hourly Parquet files archived for a mesh, oldest first.

        Only devices whose archive is switched on are stored, from the moment it
        was switched on, so the list stays empty until one of them reports.
        Available to the mesh's owner while they are an operator, and to
        superusers.

        Args:
            start: Earliest day to include, as `YYYY-MM-DD`. Defaults to the first archived day.
            stop: Latest day to include, as `YYYY-MM-DD`. Defaults to the last archived day.
        """

    async def archive_meshes_partitions_get(self, mesh_id: str, day: str, hour: int) -> Any:
        """Download one hour of a mesh's archive as a Parquet file.

        Answers with a redirect to a temporary link, valid for the same time as
        issued credentials and never longer than the API key used, that any HTTP
        client can follow. The file does not carry `mesh_id` as a column. Available
        to the mesh's owner while they are an operator, and to superusers.
        """

    async def devices_alarms_get(self, device_uuid: str, *, before: str | datetime | date | None = None, channel: str | None = None, detector: str | None = None, limit: int | None = None, repeats: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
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

    async def devices_get(self, device_uuid: str, *, agg: Literal['count', 'first', 'last', 'max', 'mean', 'min', 'sum'] | None = None, channel: str | None = None, payload_kind: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None, window: str | None = None) -> Any:
        """Readings over a time range, addressed by the device's registration ID.

        Each point's bookkeeping fields, `packet_id`, `timestamp_quality`, `rx_time` and
        `received_at`, are not readings and are left out unless one is asked for with
        `channel`.
        Downsampling covers numeric fields only, so text fields are also left out
        whenever `window` is set.
        """

    async def devices_latest_get(self, device_uuid: str, *, lookback: str | datetime | date | None = None, payload_kind: str | None = None) -> Any:
        """Most recent readings, addressed by the device's registration ID.

        A device on a public mesh is readable without credentials. Rejected
        registrations are not.
        """

    async def devices_quality_get(self, device_uuid: str, *, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
        """Data-quality figures for a device, addressed by its registration ID."""

    async def devices_traffic_get(self, device_uuid: str, *, range: Literal['1h', '24h', '30d', '7d'] | None = None) -> Any:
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

    async def exports_list(self) -> Any:
        """List the caller's exports of every mesh from the last 30 days, newest first.

        A ready export becomes `expired` 24 hours after it finished, when its file
        is deleted; request it again to rebuild it. Empty on an instance without
        object storage.
        """

    async def meshes_alarms_daily_get(self, mesh_id: str) -> Any:
        """Return how many alarms were raised on a mesh on each of the last 371 days.

        Days are UTC and only those with an alarm are listed. An alarm raised again
        while its condition held counts each time, as in the mesh's alarms. From
        `listed_since` on, a day left out had no alarms. Before it only daily
        counts are kept, so a day left out had none or was never counted.

        Results are computed at most once a minute per mesh. A public mesh is
        readable without credentials.
        """

    async def meshes_alarms_get(self, mesh_id: str, *, before: str | datetime | date | None = None, channel: str | None = None, detector: str | None = None, limit: int | None = None, repeats: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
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

    async def meshes_exports_create(self, mesh_id: str, *, body: dict[str, Any]) -> Any:
        """Request a download of a mesh's readings over a range of days, as one zip.

        The zip is built in the background: poll the export until its status is
        `ready`, then download it from `url`. The owner is also emailed when it is
        ready or has failed. A CSV export reads every stored reading, a file per
        measurement and day with a column per field, plus `channels.csv` with each
        channel's unit. A Parquet export holds the hourly archive files, only for
        devices whose archive is on. Each owner has one export queued or running at a
        time, and repeating that same request returns it. Available to the mesh's
        owner and to superusers; Parquet also needs the operator role.

        Args:
            format: `csv` or `parquet`. Required.
            start: First day, as `YYYY-MM-DD` in UTC. Required.
            stop: Last day, included, as `YYYY-MM-DD` in UTC. Required. At most a year after `start`.
            node_ids: Node numbers to limit a CSV export to. Defaults to every device of the mesh.
        """

    async def meshes_exports_get(self, mesh_id: str, export_id: str) -> Any:
        """Return one of the caller's exports: its status, progress in days and, once ready, a download link.

        The link is valid until `expires_at`, 24 hours after the export finished,
        and works for anyone who has it. The status then becomes `expired`. A link
        requested with an API key that expires sooner stops working with the key.
        """

    async def meshes_exports_list(self, mesh_id: str) -> Any:
        """List the caller's exports of a mesh from the last 30 days, newest first.

        A ready export becomes `expired` 24 hours after it finished, when its file
        is deleted. Available to the mesh's owner and to superusers.
        """

    async def meshes_nodes_get(self, mesh_id: str, node_id: int | str, *, agg: Literal['count', 'first', 'last', 'max', 'mean', 'min', 'sum'] | None = None, channel: str | None = None, payload_kind: str | None = None, start: str | datetime | date | None = None, stop: str | datetime | date | None = None, window: str | None = None) -> Any:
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

    async def meshes_nodes_latest_get(self, mesh_id: str, node_id: int | str, *, lookback: str | datetime | date | None = None, payload_kind: str | None = None) -> Any:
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

    async def meshes_nodes_quality_get(self, mesh_id: str, node_id: int | str, *, start: str | datetime | date | None = None, stop: str | datetime | date | None = None) -> Any:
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

    async def meshes_nodes_traffic_get(self, mesh_id: str, node_id: int | str, *, range: Literal['1h', '24h', '30d', '7d'] | None = None) -> Any:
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

    async def meshes_stats_get(self, mesh_id: str, *, range: Literal['1h', '24h', '30d', '7d'] | None = None) -> Any:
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

    async def meshes_uptime_get(self, mesh_id: str) -> Any:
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

class AsyncSinks:
    async def create(self, *, body: dict[str, Any] | None = None) -> Any:
        """Create a sink and return the credentials its consumer subscribes with. Operators only.

        The consumer connects to `broker` over TLS as `username` with the returned
        password and subscribes under `topic_filter`, where each message is one
        reading or alarm as JSON. The password is shown in this response only.
        Refused to an API key that expires.
        The caller must first accept the current sink terms. Nothing is kept if
        the broker or the pipeline cannot be set up, or if the broker does not
        yet keep sink topics private.

        Args:
            label: Name for the sink.
            streams: Readings to send: `decoded`, `derived` and `alarms`.
                Defaults to `decoded`. Derived readings are sent only by
                instances that run postprocessing, and alarms only by those that
                run quality checks.
            mesh_ids: Meshes whose every node is sent, including nodes that
                appear later. Each must be one the caller may edit, owned by an
                operator.
            device_ids: Registrations of single devices to send, under the same
                conditions.
            terms_version: The `version` of the sink terms the caller accepted.
                Required unless the instance does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def credentials_create(self, sink_id: str) -> Any:
        """Replace a sink's password and disconnect its consumers. Operators only, on the sinks they created.

        The new password is shown in this response only. The old one is kept if
        the broker cannot be told. Refused to an API key that expires.
        """

    async def delete(self, sink_id: str) -> Any:
        """Delete a sink, revoke its credentials and disconnect its consumers. Operators only.

        A sink with meshes or devices attached cannot be deleted. Nothing is
        removed if the broker cannot be told. Its terms acceptances are kept.
        """

    async def get(self, sink_id: str) -> Any:
        """Return one sink and how many consumers are connected to it. Operators only.

        An operator can read only the sinks they created; a superuser can read
        any. The password is never included.
        """

    async def list(self) -> Any:
        """List the sinks the caller created, or every sink for a superuser. Operators only.

        Each carries how many consumers are connected, null for all of them when
        the broker cannot be asked. Passwords are never included.
        """

    async def terms_acceptance_create(self, sink_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current sink terms again, renewing the sink. Only the operator who created it.

        With a retention period configured, an acceptance lapses after that
        period and the sink is paused: nothing is sent and its consumers are
        refused. Renewing a paused sink resumes it with the same credentials.
        Answers `404` on an instance that does not enforce terms.

        Args:
            terms_version: The `version` of the sink terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def terms_get(self, *, locale: str | None = None) -> Any:
        """Return the terms an operator must accept to create a sink. Operators only.

        Every statement must be accepted. Send the returned `version` back as
        `terms_version` when creating the sink. Answers `404` on an instance that
        does not enforce terms or has no sinks.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

    async def update(self, sink_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a sink. Operators only, on the sinks they created.

        Any subset of the create fields may be sent, except the terms. A list
        sent replaces the current one, so an empty `mesh_ids` detaches every
        mesh. Changes the pipeline cannot be told about are rolled back.
        """

class AsyncSources:
    async def create(self, *, body: dict[str, Any]) -> Any:
        """Create a source and start bridging its remote topic into this instance. Operators only.

        The caller must first accept the current source terms. The acceptance
        is recorded with the source. Nothing is kept if the bridge cannot be set
        up.

        Args:
            server: Remote broker as `host:port`. Cannot be this instance's own
                broker or one the server has blocked.
            ssl: Connect to the remote broker over TLS. Defaults to true.
            username: Remote broker username, if it requires one.
            password: Remote broker password. Accepted but never returned.
            topic: Remote topic filter, for example `msh/EU_868/2/e/MyChannel/#`.
                `$share`, `$SYS` and filters the server has blocked, such as `#`,
                are rejected.
            qos: 0 or 1. Defaults to 1.
            terms_version: The `version` of the source terms the caller accepted.
                Required, and refused once the terms have changed, unless the
                instance does not enforce terms.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def delete(self, source_id: str) -> Any:
        """Delete a source and stop bridging it. Operators only, on the sources they created.

        A source with meshes attached cannot be deleted. Nothing is removed if
        the bridge cannot be torn down. Its terms acceptances are kept.
        """

    async def get(self, source_id: str) -> Any:
        """Return one source and the live status of its bridge. Operators only.

        An operator can read only the sources they created; a superuser can read
        any. The status is `unknown` when the broker cannot be reached to check
        it, and `paused` once its terms have lapsed.
        """

    async def list(self) -> Any:
        """List the sources the caller created, or every source for a superuser. Operators only.

        Each carries its bridge's status, `unknown` for all of them when the
        broker cannot be asked. Remote passwords are never included.
        """

    async def restart_create(self, source_id: str) -> Any:
        """Restart a source's bridge and return the source with its new status. Operators only, on the sources they created.

        Reapplies the source's settings on the broker and subscribes to the
        remote topic again. Use it when a source shows `connected` but its
        meshes have stopped receiving data. A paused source answers `409`, and
        `502` means the broker could not restart it.
        """

    async def terms_acceptance_create(self, source_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Accept the current source terms again, renewing the source. Only the operator who created it.

        With a retention period configured, an acceptance lapses after that
        period and the source is paused. Renewing a paused source restarts its
        bridge and cancels the deletion of its meshes' data, as long as the
        grace period has not ended. Answers `404` on an instance that does not
        enforce terms.

        Args:
            terms_version: The `version` of the source terms accepted. Required.
            terms_locale: Locale the terms were shown in, `en` or `es`. Defaults
                to `en`.
        """

    async def terms_get(self, *, locale: str | None = None) -> Any:
        """Return the terms an operator must accept to add a source. Operators only.

        Every statement must be accepted. Send the returned `version` back as
        `terms_version` when creating the source. The footnote states how long
        the source's data is kept. Answers `404` on an instance that does not
        enforce terms.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

    async def update(self, source_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a source and reconfigure its bridge. Operators only, on the sources they created.

        Any subset of the create fields may be sent. The update is rolled back
        if the bridge cannot be reconfigured. A paused source is updated
        without touching the broker. Send an empty `password` to remove it.
        """

class AsyncStatus:
    async def email_get(self) -> Any:
        """Report whether the instance's emails are being accepted by its mail server. Superusers only.

        Covers every email registry sends: alarms and their summaries, sign up,
        password resets, terms and status notices. `ok` is false while the most
        recent one failed to send, and turns true again with the next success.
        It says nothing about delivery beyond the mail server, such as spam
        filtering. Counts cover the last 24 hours and start empty after Redis is
        cleared.
        """

class AsyncTelemetryVariants:
    async def delete(self, telemetry_variant_id: str) -> Any:
        """Delete a telemetry variant. Superusers only."""

    async def get(self, telemetry_variant_id: str) -> Any:
        """Return one telemetry variant."""

    async def list(self) -> Any:
        """List the known telemetry variants, such as device or environment metrics.

        Variants are registered automatically as devices report them, so there is
        no way to create one here.
        """

    async def measurements_get(self, telemetry_variant_id: str, link_id: str) -> Any:
        """Return one measurement channel."""

    async def measurements_list(self, telemetry_variant_id: str) -> Any:
        """List the measurement types reported under this telemetry variant."""

    async def update(self, telemetry_variant_id: str, *, body: dict[str, Any] | None = None) -> Any:
        """Update a telemetry variant. Its payload kind is fixed. Superusers only.

        The expected reading interval set here is used to judge whether devices
        reporting this variant are publishing as often as they should.
        """

class AsyncTerms:
    async def get(self, *, locale: str | None = None) -> Any:
        """Return the account terms, which signing up accepts.

        They cover the account only (Terms of Use and Privacy Policy): signing up
        stores no mesh data. Creating a mesh on the default broker accepts the
        mesh terms instead. Every statement must be accepted. Send the returned
        `version` back as `terms_version` when signing up. They never lapse.
        Answers `404` on an instance that does not enforce terms.

        Args:
            locale: `en` or `es`. Defaults to `en`, which is also used for any
                other value.
        """

class SyncNamespaces:
    algorithms: Algorithms
    data_deletions: DataDeletions
    detectors: Detectors
    devices: Devices
    health: Health
    measurements: Measurements
    meshes: Meshes
    metrics: Metrics
    operator_requests: OperatorRequests
    owners: Owners
    plan_limit_hits: PlanLimitHits
    plan_requests: PlanRequests
    plans: Plans
    postprocessing_backfills: PostprocessingBackfills
    postprocessing_blueprints: PostprocessingBlueprints
    protocols: Protocols
    readings: Readings
    sinks: Sinks
    sources: Sources
    status: Status
    telemetry_variants: TelemetryVariants
    terms: Terms

class AsyncNamespaces:
    algorithms: AsyncAlgorithms
    data_deletions: AsyncDataDeletions
    detectors: AsyncDetectors
    devices: AsyncDevices
    health: AsyncHealth
    measurements: AsyncMeasurements
    meshes: AsyncMeshes
    metrics: AsyncMetrics
    operator_requests: AsyncOperatorRequests
    owners: AsyncOwners
    plan_limit_hits: AsyncPlanLimitHits
    plan_requests: AsyncPlanRequests
    plans: AsyncPlans
    postprocessing_backfills: AsyncPostprocessingBackfills
    postprocessing_blueprints: AsyncPostprocessingBlueprints
    protocols: AsyncProtocols
    readings: AsyncReadings
    sinks: AsyncSinks
    sources: AsyncSources
    status: AsyncStatus
    telemetry_variants: AsyncTelemetryVariants
    terms: AsyncTerms
