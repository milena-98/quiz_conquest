"""One-time territory rights, legal targets, and score updates."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F
from django.utils import timezone

from .models import (
    Capital,
    Game,
    GamePlayer,
    Round,
    Territory,
    TerritoryCaptureRight,
)


VICTORY_BONUS = 5
TERRITORY_SCORE_INCREMENT = 1


class TerritoryCaptureError(Exception):
    """An expected refusal from the territory-capture service."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def _pk(value):
    return getattr(value, 'pk', value)


def _error(reason, message):
    return TerritoryCaptureError(reason, message)


def _active_game(game_id):
    game = Game.objects.filter(pk=game_id).first()
    if game is None:
        raise _error('game_not_found', 'The game does not exist.')
    if game.status != Game.ACTIVE:
        raise _error('game_not_active', 'The game must be active to capture a territory.')
    return game


def _player_in_game(game, player_id, lock=False):
    players = GamePlayer.objects.filter(pk=player_id, game_id=game.pk)
    if lock:
        players = players.select_for_update()
    player = players.first()
    if player is not None:
        return player
    if not GamePlayer.objects.filter(pk=player_id).exists():
        raise _error('player_not_found', 'The player record does not exist.')
    raise _error('not_participant', 'The player does not belong to this game.')


def _owned_territory_ids(game, player):
    owned_ids = set(
        Territory.objects.filter(game=game, owner=player).values_list('pk', flat=True)
    )
    capital_id = Capital.objects.filter(
        player=player,
        territory__game=game,
    ).values_list('territory_id', flat=True).first()
    if capital_id is not None:
        owned_ids.add(capital_id)
    return owned_ids


def _eligible_free_territories(game, player):
    free = Territory.objects.filter(game=game, owner__isnull=True)
    owned_ids = _owned_territory_ids(game, player)
    adjacent_free = free.filter(neighbors__in=owned_ids).distinct()
    if adjacent_free.exists():
        return adjacent_free.order_by('slug')
    return free.order_by('slug')


def available_territories(game_or_id, player_or_id):
    """Return current legal free targets, recalculated from the live map."""
    game_id = _pk(game_or_id)
    player_id = _pk(player_or_id)
    game = _active_game(game_id)
    player = _player_in_game(game, player_id)
    latest_round = Round.objects.filter(
        game=game,
        round_type=Round.CITY_CAPTURE,
        status=Round.COMPLETED,
    ).order_by('-number').first()
    if latest_round is None:
        raise _error('no_completed_round', 'There is no completed city-capture round.')
    next_right = TerritoryCaptureRight.objects.filter(
        round=latest_round,
        status=TerritoryCaptureRight.PENDING,
    ).order_by('sequence').first()
    if next_right is None:
        raise _error('no_capture_right', 'No unused territory-choice right remains.')
    if next_right.player_id != player.pk:
        raise _error('not_your_turn', 'Another ranked player owns the next territory-choice right.')
    return _eligible_free_territories(game, player)


def create_capture_rights_for_completed_round(round_obj):
    """Create the round's fixed selection rights after its result is persisted."""
    if round_obj.round_type != Round.CITY_CAPTURE or round_obj.winner_id is None:
        return []
    free_count = round_obj.free_territories_at_start
    if free_count is None or free_count < 1:
        raise ValidationError('The round is missing its start-of-round territory snapshot.')
    if round_obj.capture_rights.exists():
        raise ValidationError('Capture rights already exist for this round.')

    winner_rights = min(2, free_count)
    rights = []
    for sequence in range(1, winner_rights + 1):
        rights.append(TerritoryCaptureRight.objects.create(
            round=round_obj,
            game_id=round_obj.game_id,
            player_id=round_obj.winner_id,
            sequence=sequence,
            place=1,
        ))
    if free_count >= 3 and round_obj.runner_up_id is not None:
        rights.append(TerritoryCaptureRight.objects.create(
            round=round_obj,
            game_id=round_obj.game_id,
            player_id=round_obj.runner_up_id,
            sequence=winner_rights + 1,
            place=2,
        ))
    return rights


def choose_territory(game_or_id, player_or_id, territory_or_id):
    """Use the next ranked player's right to claim one currently legal territory."""
    game_id = _pk(game_or_id)
    player_id = _pk(player_or_id)
    territory_id = _pk(territory_or_id)
    try:
        with transaction.atomic():
            # SQLite has no row locks. Begin with a no-op write so concurrent
            # selections for this game are serialized before checking rights.
            Game.objects.filter(pk=game_id).update(status=F('status'))
            game = Game.objects.select_for_update().filter(pk=game_id).first()
            if game is None:
                raise _error('game_not_found', 'The game does not exist.')
            if game.status != Game.ACTIVE:
                raise _error('game_not_active', 'The game must be active to capture a territory.')

            player = _player_in_game(game, player_id, lock=True)
            latest_round = Round.objects.select_for_update().filter(
                game=game,
                round_type=Round.CITY_CAPTURE,
                status=Round.COMPLETED,
            ).order_by('-number').first()
            if latest_round is None:
                raise _error('no_completed_round', 'There is no completed city-capture round.')
            right = TerritoryCaptureRight.objects.select_for_update().filter(
                round=latest_round,
                status=TerritoryCaptureRight.PENDING,
            ).order_by('sequence').first()
            if right is None:
                raise _error('no_capture_right', 'No unused territory-choice right remains.')
            if right.player_id != player.pk:
                raise _error('not_your_turn', 'Another ranked player owns the next territory-choice right.')

            territory = Territory.objects.select_for_update().filter(pk=territory_id).first()
            if territory is None:
                raise _error('territory_not_found', 'The territory does not exist.')
            if territory.game_id != game.pk:
                raise _error('foreign_territory', 'The territory belongs to another game.')
            if territory.owner_id is not None:
                raise _error('territory_not_free', 'The territory has already been captured.')

            eligible = _eligible_free_territories(game, player)
            if not eligible.filter(pk=territory.pk).exists():
                raise _error('not_adjacent', 'Choose a free territory adjacent to one of your holdings.')

            territory_score_before = territory.score
            territory_score_after = territory_score_before + TERRITORY_SCORE_INCREMENT
            points_awarded = territory_score_after
            player_score_before = player.score
            player_score_after = player_score_before + points_awarded

            territory.owner = player
            territory.score = territory_score_after
            territory.save(update_fields=('owner', 'score'))

            player.score = player_score_after
            player.save(update_fields=('score',))

            right.status = TerritoryCaptureRight.USED
            right.territory = territory
            right.used_at = timezone.now()
            right.territory_score_before = territory_score_before
            right.territory_score_after = territory_score_after
            right.player_score_before = player_score_before
            right.player_score_after = player_score_after
            right.points_awarded = points_awarded
            right.save(update_fields=(
                'status', 'territory', 'used_at', 'territory_score_before',
                'territory_score_after', 'player_score_before', 'player_score_after', 'points_awarded',
            ))
            return right
    except TerritoryCaptureError:
        raise
    except IntegrityError as exc:
        raise _error('concurrent_access', 'A concurrent territory choice changed this game; retry.') from exc
    except OperationalError as exc:
        raise _error('concurrent_access', 'The database is busy; retry this territory choice.') from exc
    except ValidationError as exc:
        raise _error('invalid_game_state', str(exc)) from exc

