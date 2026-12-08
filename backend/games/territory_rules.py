"""Normalization rules shared by territory models and map validation."""

import re
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar


_NEIGHBOR_WRITES_ALLOWED = ContextVar('neighbor_writes_allowed', default=False)
_SLUG_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')


def normalize_territory_name(value):
    if not isinstance(value, str):
        return ''
    return ' '.join(unicodedata.normalize('NFC', value).split())


def territory_name_key(value):
    return normalize_territory_name(value).casefold()


def normalize_territory_slug(value):
    if not isinstance(value, str):
        return ''
    return value.strip().lower()


def valid_territory_slug(value):
    return bool(_SLUG_RE.fullmatch(value))


@contextmanager
def allow_neighbor_updates():
    token = _NEIGHBOR_WRITES_ALLOWED.set(True)
    try:
        yield
    finally:
        _NEIGHBOR_WRITES_ALLOWED.reset(token)


def neighbor_updates_allowed():
    return _NEIGHBOR_WRITES_ALLOWED.get()
