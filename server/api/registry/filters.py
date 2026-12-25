"""Filters for the list endpoints, on django-filter, so their query parameters follow its conventions.

A value per parameter, lists comma-separated for the `__in` lookups, and `ordering` as
django-filter's `OrderingFilter` takes it: names separated by commas, `-` for descending.
"""
import django_filters as filters
from django.db.models import F, Q
from rest_framework.pagination import LimitOffsetPagination

from mesh_things import node_ids

from .models import Device, DevicePostprocessing, DeviceTelemetryVariant

PAGE_MAX = 500
NODE_NUM_MAX = 2**32 - 1


class UUIDInFilter(filters.BaseInFilter, filters.UUIDFilter):
    """Comma-separated ids."""


def _reporting(variant_ids):
    return DeviceTelemetryVariant.objects.filter(telemetry_variant_id__in=variant_ids).values("device_id")


class EmptyLastOrderingFilter(filters.OrderingFilter):
    """`OrderingFilter`, with devices that have no value for the sort key last in either direction."""

    def get_ordering_value(self, param):
        key = super().get_ordering_value(param)
        return F(key[1:]).desc(nulls_last=True) if key.startswith("-") else F(key).asc(nulls_last=True)


class TelemetryVariantFilterSet(filters.FilterSet):
    telemetry_variant = UUIDInFilter(
        method="_reports_any",
        label="Devices that reported at least one of these telemetry variants, by id, comma-separated.",
    )
    telemetry_variant__all = UUIDInFilter(
        method="_reports_all", label="Devices that reported every one of these telemetry variants."
    )
    telemetry_variant__none = UUIDInFilter(
        method="_reports_none", label="Devices that reported none of these telemetry variants."
    )

    class Meta:
        model = Device
        fields = []

    def _reports_any(self, queryset, name, value):
        return queryset.filter(id__in=_reporting(value))

    def _reports_all(self, queryset, name, value):
        for variant_id in value:
            queryset = queryset.filter(id__in=_reporting([variant_id]))
        return queryset

    def _reports_none(self, queryset, name, value):
        return queryset.exclude(id__in=_reporting(value))


class DeviceFilterSet(TelemetryVariantFilterSet):
    mesh_id = filters.UUIDFilter(label="Devices on this mesh.")
    mesh_id__in = UUIDInFilter(field_name="mesh_id", lookup_expr="in", label="Devices on any of these meshes, comma-separated.")
    mesh_id__not_in = UUIDInFilter(
        field_name="mesh_id", lookup_expr="in", exclude=True, label="Devices on none of these meshes, comma-separated."
    )
    is_gateway = filters.BooleanFilter(widget=filters.widgets.BooleanWidget, label="`true` for gateways, `false` for plain nodes.")
    is_allowed = filters.BooleanFilter(
        widget=filters.widgets.BooleanWidget, label="`true` for allowed registrations, `false` for rejected ones."
    )
    archive_enabled = filters.BooleanFilter(
        method="_archive_enabled",
        widget=filters.widgets.BooleanWidget,
        label="`true` for archived devices. Matches only devices on the caller's own meshes, unless the caller is a superuser.",
    )
    has_postprocessing = filters.BooleanFilter(
        method="_has_postprocessing",
        widget=filters.widgets.BooleanWidget,
        label="`true` for devices with a postprocessing attached, `false` for those without.",
    )
    search = filters.CharFilter(
        method="_search",
        label="Text in the name, label or short name, or the node number as decimal or `!hex`.",
    )
    ordering = EmptyLastOrderingFilter(
        fields=(("display_name", "name"), ("seen_at", "last_seen"), ("device_id", "node_id"), ("created_at", "created_at")),
        label=(
            "`name` (the name, else the label, ignoring case), `last_seen` (else when it was discovered), "
            "`node_id` or `created_at`, comma-separated, `-` for descending. Devices without a value come "
            "last either way. Defaults to `name`."
        ),
    )

    def _archive_enabled(self, queryset, name, value):
        # Whether a device is archived is its owner's business, so it does not filter anyone else's.
        user = self.request.user
        if not user.is_superuser:
            queryset = queryset.filter(mesh__owner_id=user.id)
        return queryset.filter(archive_enabled=value)

    def _has_postprocessing(self, queryset, name, value):
        attached = DevicePostprocessing.objects.values("device_id")
        return queryset.filter(id__in=attached) if value else queryset.exclude(id__in=attached)

    def _search(self, queryset, name, value):
        q = Q(name__icontains=value) | Q(label__icontains=value) | Q(short_name__icontains=value)
        number = node_ids.to_num(value) if value.startswith("!") and value.isascii() else _decimal(value)
        if number is not None and 0 <= number <= NODE_NUM_MAX:
            q |= Q(device_id=number)
        return queryset.filter(q)


def _decimal(value):
    # Ten digits hold any 32-bit node number; longer strings never reach int(), which refuses very long ones.
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else None


class OptInLimitOffsetPagination(LimitOffsetPagination):
    """Pages only when `limit` is given; otherwise the whole list, as before paging existed."""

    default_limit = None
    max_limit = PAGE_MAX

    def get_paginated_response_schema(self, schema):
        return {"oneOf": [schema, super().get_paginated_response_schema(schema)]}
