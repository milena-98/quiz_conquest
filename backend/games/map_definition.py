"""The single, fixed project map used by every game."""

from collections import defaultdict, deque
from itertools import combinations

from django.core.exceptions import ValidationError

from .territory_rules import (
    normalize_territory_name,
    normalize_territory_slug,
    territory_name_key,
    valid_territory_slug,
)


# Names and slugs form the node list. Edges are undirected and listed once.
MAP_TERRITORIES = (
    ('skali', 'Скали'),
    ('dunavia', 'Дунавия'),
    ('zhitno-pole', 'Житно поле'),
    ('leventa', 'Левента'),
    ('balkania', 'Балкания'),
    ('tsarevo', 'Царево'),
    ('madara', 'Мадара'),
    ('pelikaniya', 'Пеликания'),
    ('kaliakra', 'Калиакра'),
    ('sredets', 'Средец'),
    ('ezera', 'Езера'),
    ('pirina', 'Пирина'),
)

MAP_EDGES = (
    ('skali', 'dunavia'),
    ('dunavia', 'zhitno-pole'),
    ('zhitno-pole', 'leventa'),
    ('leventa', 'balkania'),
    ('balkania', 'tsarevo'),
    ('tsarevo', 'madara'),
    ('madara', 'pelikaniya'),
    ('pelikaniya', 'kaliakra'),
    ('kaliakra', 'sredets'),
    ('sredets', 'ezera'),
    ('ezera', 'pirina'),
    ('pirina', 'skali'),
    ('skali', 'leventa'),
    ('leventa', 'madara'),
    ('madara', 'sredets'),
    ('sredets', 'skali'),
)

# These three distinct territories have no edges between them.
CAPITAL_TRIPLE = ('dunavia', 'balkania', 'pelikaniya')


def _edge_key(edge):
    left, right = edge
    return tuple(sorted((left, right)))


def validate_map_definition(territories=MAP_TERRITORIES, edges=MAP_EDGES):
    """Validate a node/edge definition without changing it."""
    territories = tuple(territories)
    edges = tuple(tuple(edge) for edge in edges)
    errors = []
    count = len(territories)
    if count not in (9, 12, 15, 18, 21):
        errors.append('A map must contain 9, 12, 15, 18, or 21 territories.')

    slugs = [item[0] for item in territories]
    names = [item[1] for item in territories]
    if len(set(slugs)) != len(slugs):
        errors.append('Territory slugs must be unique.')
    if len({territory_name_key(name) for name in names}) != len(names):
        errors.append('Territory names must be unique after normalization and case folding.')
    for slug, name in territories:
        if not isinstance(name, str) or not normalize_territory_name(name):
            errors.append('Territory names must be nonempty.')
        elif name != normalize_territory_name(name):
            errors.append(f'Territory name {name!r} is not normalized.')
        if not isinstance(slug, str) or not slug or slug != normalize_territory_slug(slug) or not valid_territory_slug(slug):
            errors.append(f'Territory slug {slug!r} is empty or not in lowercase slug format.')

    known_slugs = set(slugs)
    seen_edges = set()
    adjacency = defaultdict(set)
    for edge in edges:
        if len(edge) != 2:
            errors.append(f'Invalid edge {edge!r}; each edge must have two endpoints.')
            continue
        left, right = edge
        if left not in known_slugs or right not in known_slugs:
            errors.append(f'Edge {edge!r} references an unknown territory.')
            continue
        if left == right:
            errors.append(f'Territory {left!r} cannot neighbor itself.')
            continue
        key = _edge_key(edge)
        if key in seen_edges:
            errors.append(f'Logical edge {key!r} is repeated.')
            continue
        seen_edges.add(key)
        adjacency[left].add(right)
        adjacency[right].add(left)

    if known_slugs:
        isolated = [slug for slug in slugs if len(adjacency[slug]) < 2]
        if isolated:
            errors.append(f'Every territory needs at least two neighbors; invalid: {", ".join(isolated)}.')
        reached = set()
        pending = deque([slugs[0]])
        while pending:
            current = pending.popleft()
            if current in reached:
                continue
            reached.add(current)
            pending.extend(adjacency[current] - reached)
        if reached != known_slugs:
            errors.append('The territory graph must be connected.')
        if not any(all(right not in adjacency[left] for left, right in combinations(group, 2))
                   for group in combinations(slugs, 3)):
            errors.append('The map must contain three pairwise nonadjacent territories.')

    if errors:
        raise ValidationError(errors)
    return True


validate_map_definition()
