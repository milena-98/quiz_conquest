"""Validated read and write entry points for the fixed game territory map."""

from django.core.exceptions import ValidationError
from django.db import transaction

from .map_definition import MAP_EDGES, MAP_TERRITORIES, validate_map_definition
from .models import Territory, territories_for_game
from .territory_rules import allow_neighbor_updates


def _expected_roster():
    return {slug: name for slug, name in MAP_TERRITORIES}


def validate_game_roster(game):
    """Require the game's territories to match the project's nodes exactly."""
    actual = list(territories_for_game(game).values_list('slug', 'name'))
    expected = _expected_roster()
    actual_by_slug = dict(actual)
    if len(actual) != len(expected) or len(actual_by_slug) != len(actual) or actual_by_slug != expected:
        raise ValidationError('The game territory names and slugs must match the project map exactly.')
    return True


def _logical_edges(game):
    territories = {territory.slug: territory for territory in territories_for_game(game)}
    adjacency = {}
    for slug, territory in territories.items():
        neighbors = territory.neighbors.values_list('slug', 'game_id')
        adjacency[slug] = set()
        for neighbor_slug, neighbor_game_id in neighbors:
            if neighbor_game_id != game.pk or neighbor_slug not in territories:
                raise ValidationError('Every neighbor must belong to the same game and project roster.')
            adjacency[slug].add(neighbor_slug)

    edges = set()
    for slug, neighbor_slugs in adjacency.items():
        if slug in neighbor_slugs:
            raise ValidationError('A territory cannot neighbor itself.')
        for neighbor_slug in neighbor_slugs:
            if slug not in adjacency[neighbor_slug]:
                raise ValidationError('Every neighbor relationship must be symmetric.')
            edges.add(tuple(sorted((slug, neighbor_slug))))
    return edges


def validate_game_map(game):
    """Validate a complete game map, including exact project nodes and edges."""
    validate_map_definition()
    validate_game_roster(game)
    expected_edges = {tuple(sorted(edge)) for edge in MAP_EDGES}
    if _logical_edges(game) != expected_edges:
        raise ValidationError('The game neighbors must match the project map exactly.')
    return True


@transaction.atomic
def apply_project_map_neighbors(game):
    """Apply the fixed edge list after M05 has created this game's territories."""
    validate_game_roster(game)
    validate_map_definition()
    expected_edges = {tuple(sorted(edge)) for edge in MAP_EDGES}
    territories = {territory.slug: territory for territory in territories_for_game(game)}
    with allow_neighbor_updates():
        for territory in territories.values():
            territory.neighbors.clear()
        for left, right in expected_edges:
            territories[left].neighbors.add(territories[right])
    validate_game_map(game)
    return game.territories.all()
