"""Atomic initialization of a waiting game from the fixed project map."""

import random
from itertools import combinations

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Q

from .map_definition import MAP_EDGES, MAP_TERRITORIES, validate_map_definition
from .models import Capital, Game, GamePlayer, Territory
from .territories import apply_project_map_neighbors, validate_game_map


class GameInitializationError(Exception):
    """A refused initialization with a stable machine-readable reason."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def _game_id(game_or_id):
    return getattr(game_or_id, 'pk', game_or_id)


def _eligible_capital_triples():
    slugs = [slug for slug, _name in MAP_TERRITORIES]
    edges = {frozenset(edge) for edge in MAP_EDGES}
    return [
        triple
        for triple in combinations(slugs, 3)
        if all(frozenset(pair) not in edges for pair in combinations(triple, 2))
    ]


def _validate_players(players):
    if len(players) != 3:
        raise GameInitializationError('invalid_players', 'The game must have exactly three players.')
    if len({player.user_id for player in players}) != 3:
        raise GameInitializationError('invalid_players', 'Players must belong to three different users.')
    allowed_colors = set(dict(GamePlayer.COLOR_CHOICES))
    colors = [player.color for player in players]
    if any(color not in allowed_colors for color in colors) or len(set(colors)) != 3:
        raise GameInitializationError('invalid_players', 'Players must have three distinct allowed colors.')
    if any(player.score < 0 or player.player_order <= 0 or not player.is_active for player in players):
        raise GameInitializationError('invalid_players', 'Players must have valid orders, nonnegative scores, and be active.')


@transaction.atomic
def _initialize_game_atomic(game_id):
    # This conditional write is the compare-and-swap claim. It is the first DB
    # operation in the transaction, so SQLite serializes competing writers too.
    claimed = Game.objects.filter(pk=game_id, status=Game.WAITING).update(status=Game.ACTIVE)
    if not claimed:
        if not Game.objects.filter(pk=game_id).exists():
            raise GameInitializationError('game_not_found', 'The game does not exist.')
        raise GameInitializationError('game_not_waiting', 'Only a waiting game can be initialized.')

    game = Game.objects.select_for_update().get(pk=game_id)
    players = list(
        GamePlayer.objects.select_for_update()
        .filter(game_id=game_id)
        .select_related('user')
        .order_by('player_order', 'pk')
    )
    _validate_players(players)

    if Territory.objects.filter(game_id=game_id).exists():
        raise GameInitializationError('territories_already_exist', 'The game already has territory data.')
    if Capital.objects.filter(
        Q(territory__game_id=game_id) | Q(player__game_id=game_id)
    ).exists():
        raise GameInitializationError('capitals_already_exist', 'A capital is already linked to this game or its players.')

    try:
        validate_map_definition()
    except ValidationError as error:
        raise GameInitializationError('invalid_project_map', str(error)) from error

    eligible_triples = _eligible_capital_triples()
    if not eligible_triples:
        raise GameInitializationError('no_capital_triple', 'The project map has no pairwise nonadjacent capital triple.')

    random_source = random.SystemRandom()
    selected_triple = random_source.choice(eligible_triples)
    selected_players = random_source.sample(players, len(players))
    selected_territories = random_source.sample(selected_triple, len(selected_triple))

    territories = {
        slug: Territory.objects.create(game=game, slug=slug, name=name, score=0)
        for slug, name in MAP_TERRITORIES
    }
    try:
        apply_project_map_neighbors(game)
    except ValidationError as error:
        raise GameInitializationError('map_validation_failed', str(error)) from error

    for player, slug in zip(selected_players, selected_territories):
        territory = territories[slug]
        territory.owner = player
        territory.save(update_fields={'owner'})
        Capital.objects.create(territory=territory, player=player, health=3)

    try:
        validate_game_map(game)
    except ValidationError as error:
        raise GameInitializationError('map_validation_failed', str(error)) from error

    game.status = Game.ACTIVE
    return game


def initialize_game(game_or_id):
    """Initialize a waiting game, returning it or raising a reason-coded error.

    Expected refusal reasons are ``game_not_found``, ``game_not_waiting``,
    ``invalid_players``, ``territories_already_exist``, ``capitals_already_exist``,
    ``invalid_project_map``, ``no_capital_triple``, ``map_validation_failed``,
    ``invalid_game_state``, ``database_constraint``, and ``concurrent_access``.
    The transaction rolls back every write on any failure.
    """
    try:
        return _initialize_game_atomic(_game_id(game_or_id))
    except ValidationError as error:
        raise GameInitializationError('invalid_game_state', str(error)) from error
    except IntegrityError as error:
        raise GameInitializationError('database_constraint', str(error)) from error
    except OperationalError as error:
        message = str(error).lower()
        if any(marker in message for marker in ('locked', 'busy', 'deadlock', 'lock timeout')):
            raise GameInitializationError(
                'concurrent_access',
                'Another game or participant operation is in progress; retry initialization.',
            ) from error
        raise
