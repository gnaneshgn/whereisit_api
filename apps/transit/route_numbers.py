"""
Public bus numbers riders know (6A, 38K) for APSRTC schedule codes (B011, JN01).

The GTFS only carries schedule codes. The same code is reused by other depots
(B011 is also Motu – Vijayawada, Kotturu – Palakonda, ...), so a number is only
applied to City services; intercity routes keep their code.

Add entries to ``settings.LOCAL_ROUTE_NUMBERS`` as {"CODE": "NUMBER"}.
A code that only one route uses but that the feed does not tag City (AM10, the
airport bus, is "Intercity · Aero Express") goes in
``settings.LOCAL_ROUTE_NUMBERS_ANY_SERVICE`` instead: applied to every service type.
"""
from __future__ import annotations

from django.conf import settings
from django.db.models import Q

CITY = "city"


def _clean(mapping) -> dict:
    return {k.strip().upper(): v.strip() for k, v in (mapping or {}).items()}


def _city_mapping() -> dict:
    return _clean(getattr(settings, "LOCAL_ROUTE_NUMBERS", {}))


def _any_mapping() -> dict:
    return _clean(getattr(settings, "LOCAL_ROUTE_NUMBERS_ANY_SERVICE", {}))


def _mapping() -> dict:
    return {**_city_mapping(), **_any_mapping()}


def display_number(code, service_type=None):
    """Rider-facing number for a route code, or the code itself."""
    if not code:
        return None
    key = code.strip().upper()
    any_service = _any_mapping()
    if key in any_service:
        return any_service[key]
    if service_type == CITY:
        return _city_mapping().get(key, code)
    return code


def display_for(route):
    return display_number(route.short_name, route.service_type)


def codes_for(text: str) -> list[str]:
    """Schedule codes whose public number matches ``text`` ("6a" -> ["B011"])."""
    wanted = (text or "").strip().lower()
    return [code for code, number in _mapping().items() if number.lower() == wanted]


def numbers_for(text: str) -> list[str]:
    """Public numbers for a schedule code ("b011" -> ["6A"])."""
    number = _mapping().get((text or "").strip().upper())
    return [number] if number else []


def route_query(text: str) -> Q:
    """Extra Route filter so searching a public number finds its routes."""
    wanted = (text or "").strip().lower()
    city = [code for code, number in _city_mapping().items() if number.lower() == wanted]
    anywhere = [code for code, number in _any_mapping().items() if number.lower() == wanted]
    query = Q(pk__in=[])
    if city:
        query |= Q(short_name__in=city, service_type=CITY)
    if anywhere:
        query |= Q(short_name__in=anywhere)
    return query
