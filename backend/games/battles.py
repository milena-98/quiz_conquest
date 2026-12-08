"""Create fixed-target battles between neighboring players on a full map."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Max

from .models import (
    Capital,
    Game,
    GamePlayer,
    Round,
    Territory,
    TerritoryCaptureRight,
)
from .rounds import _create_choice_round_question, _choose_choice_question
from .territories import validate_game_map


class BattleOperationError(Exception):
    """An expected refusal from battle creation, with a stable reason code."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def _pk(value):
    return getattr(value, 'pk', value)


def _error(reason, message):
    return BattleOperationError(reason, message)


def create_battle(game_or_id, attacker_or_id, target_territory_or_id, defender_or_id=None):
    """Create a pending battle against an adjacent holding of another player.

    The target owner is authoritative. ``defender_or_id`` is optional and, when
    passed, must match that owner. The first valid unused choice question and
    its four options are snapshotted before the operation returns.
    """
    game_id = _pk(game_or_id)
    attacker_id = _pk(attacker_or_id)
    target_id = _pk(target_territory_or_id)
    supplied_defender_id = _pk(defender_or_id) if defender_or_id is not None else None
    try:
        with transaction.atomic():
            # Serialize game writes on SQLite before inspecting the board.
            Game.objects.filter(pk=game_id).update(status=F('status'))
            game = Game.objects.select_for_update().filter(pk=game_id).first()
            if game is None:
                raise _error('game_not_found', 'The game does not exist.')
            if game.status != Game.ACTIVE:
                raise _error('game_not_active', 'The game must be active to start a battle.')

            players = list(game.players.select_for_update().select_related('user').order_by('player_order'))
            if len(players) != 3 or len({player.user_id for player in players}) != 3:
                raise _error('invalid_players', 'A battle requires the three distinct players of an initialized game.')
            attacker = next((player for player in players if player.pk == attacker_id), None)
            if attacker is None:
                if GamePlayer.objects.filter(pk=attacker_id).exists():
                    raise _error('not_participant', 'The attacker does not belong to this game.')
                raise _error('player_not_found', 'The attacker record does not exist.')

            if Round.objects.filter(game=game, status__in=(Round.PENDING, Round.ACTIVE)).exists():
                raise _error('unfinished_round_exists', 'The game already has an unfinished round.')
            if TerritoryCaptureRight.objects.filter(game=game, status=TerritoryCaptureRight.PENDING).exists():
                raise _error('capture_rights_pending', 'All territory choices from the previous round must be used first.')
            try:
                validate_game_map(game)
            except ValidationError as exc:
                raise _error('map_not_ready', 'The game map is incomplete or invalid.') from exc
            if Territory.objects.filter(game=game, owner__isnull=True).exists():
                raise _error('map_not_full', 'A battle can start only after every territory has an owner.')

            target = Territory.objects.select_for_update().filter(pk=target_id).first()
            if target is None:
                raise _error('territory_not_found', 'The target territory does not exist.')
            if target.game_id != game.pk:
                raise _error('foreign_territory', 'The target territory belongs to another game.')
            if target.owner_id is None:
                raise _error('territory_not_owned', 'A battle target must have an owner.')
            if target.owner_id == attacker.pk:
                raise _error('own_territory', 'An attacker cannot target their own territory.')
            defender = next((player for player in players if player.pk == target.owner_id), None)
            if defender is None:
                raise _error('invalid_target_owner', 'The target owner must belong to this game.')
            if supplied_defender_id is not None and supplied_defender_id != defender.pk:
                raise _error('defender_mismatch', 'The supplied defender must own the target territory.')

            attacker_holdings = Territory.objects.filter(game=game, owner=attacker).values_list('pk', flat=True)
            if not target.neighbors.filter(pk__in=attacker_holdings).exists():
                raise _error('not_adjacent', 'The target must neighbor at least one territory owned by the attacker.')

            capital = Capital.objects.select_for_update().filter(territory=target).first()
            if capital is not None and capital.player_id != defender.pk:
                raise _error('invalid_target_owner', 'The target capital must belong to its territory owner.')
            source = _choose_choice_question(game.pk)
            if source is None:
                raise _error('no_question_available', 'No unused valid choice question is available.')
            choice_question, _options = source

            highest_number = Round.objects.filter(game=game).aggregate(max_number=Max('number'))['max_number'] or 0
            round_type = Round.CAPITAL_ATTACK if capital is not None else Round.BATTLE
            round_obj = Round.objects.create(
                game=game,
                number=highest_number + 1,
                status=Round.PENDING,
                round_type=round_type,
                question_type=Round.CHOICE,
                choice_question=choice_question,
                attacker=attacker,
                defender=defender,
                target_territory=target,
                target_capital=capital,
            )
            _create_choice_round_question(
                round_obj,
                source,
                sequence=1,
                player_ids=(attacker.pk, defender.pk),
            )
            return round_obj
    except BattleOperationError:
        raise
    except (IntegrityError, OperationalError) as exc:
        raise _error('concurrent_access', 'Another game operation changed this battle; retry.') from exc
    except ValidationError as exc:
        raise _error('invalid_game_state', str(exc)) from exc

