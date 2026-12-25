"""Filters, ordering and pages for list endpoints, in the form the console builds them.

A filter is `field=operator:value1|value2`. A bare value means the field's default
operator, so `is_gateway=true` is `is_gateway=is:true`. Each endpoint declares its
fields; an unknown operator or a malformed value is a 400 naming the field.
"""
import re
import uuid
from dataclasses import dataclass
from typing import Callable

from django.db.models import Q, QuerySet
from rest_framework.exceptions import ValidationError

# Fields holding one value per row.
VALUE_OPERATORS = ("is", "is_not", "is_any_of", "is_not_any_of")
TEXT_OPERATORS = (*VALUE_OPERATORS, "contains", "not_contains", "starts_with", "ends_with")
SET_OPERATORS = ("has_any_of", "has_all_of", "has_none_of")
_OPERATOR = re.compile(r"^([a-z_]+):(.*)$", re.S)
_TRUE, _FALSE = ("true", "1"), ("false", "0")

PAGE_MAX = 500


def as_uuid(value: str) -> uuid.UUID:
    return uuid.UUID(value)


def as_bool(value: str) -> bool:
    lowered = value.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ValueError(value)


@dataclass(frozen=True)
class ValueField:
    """A field with one value per row: `match(value)` is the Q of rows holding it."""

    parse: Callable[[str], object]
    match: Callable[[object], Q]
    operators: tuple = VALUE_OPERATORS
    default: str = "is"


@dataclass(frozen=True)
class TextField:
    """Free text matched against several columns: `match(operator, value)` is the Q of rows matching it."""

    match: Callable[[str, str], Q]
    operators: tuple = TEXT_OPERATORS
    default: str = "contains"


@dataclass(frozen=True)
class SetField:
    """A set per row: `holding(values)` is the Q of rows whose set holds any of the values."""

    parse: Callable[[str], object]
    holding: Callable[[list], Q]
    operators: tuple = SET_OPERATORS
    default: str = "has_any_of"


def _split(name: str, raw: str, field) -> tuple[str, list[str]]:
    match = _OPERATOR.match(raw)
    if match:
        operator, rest = match.groups()
        if operator not in field.operators:
            raise ValidationError({name: f"Operator must be one of: {', '.join(field.operators)}."})
    else:
        operator, rest = field.default, raw
    values = rest.split("|")
    if not all(values):
        raise ValidationError({name: "Give at least one value, separated by |."})
    if operator in ("is", "is_not", "contains", "not_contains", "starts_with", "ends_with") and len(values) > 1:
        raise ValidationError({name: f"{operator} takes one value; use is_any_of or is_not_any_of for several."})
    return operator, values


def _parsed(name: str, values: list[str], parse) -> list:
    try:
        return [parse(value) for value in values]
    except (ValueError, TypeError):
        raise ValidationError({name: f"Not a valid value: {'|'.join(values)}."})


def apply_filters(qs: QuerySet, params, fields: dict) -> QuerySet:
    """Narrow `qs` by every field of `fields` present in the query `params`."""
    for name, field in fields.items():
        raw = params.get(name)
        if raw in (None, ""):
            continue
        operator, values = _split(name, raw, field)
        if isinstance(field, TextField):
            # Each negation excludes what its positive form matches.
            positive = {"is_not": "is", "not_contains": "contains", "is_any_of": "is", "is_not_any_of": "is"}.get(operator, operator)
            any_q = Q()
            for value in values:
                any_q |= field.match(positive, value)
            qs = qs.exclude(any_q) if operator in ("is_not", "not_contains", "is_not_any_of") else qs.filter(any_q)
        elif isinstance(field, SetField):
            parsed = _parsed(name, values, field.parse)
            if operator == "has_any_of":
                qs = qs.filter(field.holding(parsed))
            elif operator == "has_none_of":
                qs = qs.exclude(field.holding(parsed))
            else:
                for value in parsed:
                    qs = qs.filter(field.holding([value]))
        else:
            parsed = _parsed(name, values, field.parse)
            any_q = Q()
            for value in parsed:
                any_q |= field.match(value)
            qs = qs.exclude(any_q) if operator in ("is_not", "is_not_any_of") else qs.filter(any_q)
    return qs


def apply_ordering(qs: QuerySet, raw: str | None, orderings: dict, default: str, tie_breaker: str = "pk") -> QuerySet:
    """Order by `raw` (one of `orderings`, `-` for descending), always ending on `tie_breaker`.

    Each ordering maps to the expressions it sorts by, empty values last whichever the direction.
    """
    key = raw or default
    name = key.removeprefix("-")
    if name not in orderings:
        raise ValidationError({"ordering": f"Must be one of: {', '.join(orderings)}, with - for descending."})
    descending = key.startswith("-")
    expressions = [
        expression.desc(nulls_last=True) if descending else expression.asc(nulls_last=True)
        for expression in orderings[name]
    ]
    return qs.order_by(*expressions, f"-{tie_breaker}" if descending else tie_breaker)


def page(params) -> tuple[int, int] | None:
    """(limit, offset) when the caller asked for a page, or None for the whole list."""
    raw_limit, raw_offset = params.get("limit"), params.get("offset")
    if raw_limit in (None, ""):
        if raw_offset not in (None, ""):
            raise ValidationError({"offset": "Give limit too."})
        return None
    try:
        limit, offset = int(raw_limit), int(raw_offset or 0)
    except ValueError:
        raise ValidationError({"limit": "limit and offset must be whole numbers."})
    if not 1 <= limit <= PAGE_MAX:
        raise ValidationError({"limit": f"Must be between 1 and {PAGE_MAX}."})
    if offset < 0:
        raise ValidationError({"offset": "Must be 0 or more."})
    return limit, offset
