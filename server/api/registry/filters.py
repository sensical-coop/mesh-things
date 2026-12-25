"""Filters for the list endpoints, on django-filter, so their query parameters follow its conventions.

A value per parameter, lists comma-separated for the `__in` lookups, and `ordering` as
django-filter's `OrderingFilter` takes it: names separated by commas, `-` for descending.
"""
import django_filters as filters
from django.db.models import Q
from rest_framework.pagination import LimitOffsetPagination

from mesh_things import node_ids

from .models import Device, DevicePostprocessing, DeviceTelemetryVariant

PAGE_MAX = 500


class UUIDInFilter(filters.BaseInFilter, filters.UUIDFilter):
    """Comma-separated ids."""


def _reporting(variant_ids):
    return DeviceTelemetryVariant.objects.filter(telemetry_variant_id__in=variant_ids).values("device_id")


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
    archive_enabled = filters.BooleanFilter(widget=filters.widgets.BooleanWidget, label="`true` for archived devices.")
    has_postprocessing = filters.BooleanFilter(
        method="_has_postprocessing",
        widget=filters.widgets.BooleanWidget,
        label="`true` for devices with a postprocessing attached, `false` for those without.",
    )
    search = filters.CharFilter(
        method="_search",
        label="Text in the name, label or short name, or the node number as decimal or `!hex`.",
    )
    ordering = filters.OrderingFilter(
        fields=(("display_name", "name"), ("seen_at", "last_seen"), ("device_id", "node_id"), ("created_at", "created_at")),
        label=(
            "`name` (the name, else the label, ignoring case), `last_seen` (else when it was discovered), "
            "`node_id` or `created_at`, comma-separated, `-` for descending. Defaults to `name`."
        ),
    )

    def _has_postprocessing(self, queryset, name, value):
        attached = DevicePostprocessing.objects.values("device_id")
        return queryset.filter(id__in=attached) if value else queryset.exclude(id__in=attached)

    def _search(self, queryset, name, value):
        q = Q(name__icontains=value) | Q(label__icontains=value) | Q(short_name__icontains=value)
        number = node_ids.to_num(value) if value.startswith("!") else (int(value) if value.isdigit() else None)
        if number is not None:
            q |= Q(device_id=number)
        return queryset.filter(q)


class OptInLimitOffsetPagination(LimitOffsetPagination):
    """Pages only when `limit` is given; otherwise the whole list, as before paging existed."""

    default_limit = None
    max_limit = PAGE_MAX
