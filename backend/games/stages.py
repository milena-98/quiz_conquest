"""Persisted attack-stage plans and recoverable game progress."""

import random
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F

from .models import (
    Game,
    GamePlayer,
    GameStage,
    GameStageTurn,
    Round,
    Territory,
    TerritoryCaptureRight,
)
from .territories import validate_game_map


class GameStageOperationError(Exception):
    """An expected refusal from game-stage operations."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class GameProgress:
    phase: str
    stage_number: int | None = None
    position: int | None = None
    next_attacker: GamePlayer | None = None
    stage: GameStage | None = None
    turn: GameStageTurn | None = None
    round: Round | None = None
    waiting_for: str | None = None


def _pk(value):
    return getattr(value, 'pk', value)


def _error(reason, message):
    return GameStageOperationError(reason, message)


def _lock_game(game_id):
    # SQLite ignores select_for_update; this no-op write serializes app writes.
    Game.objects.filter(pk=game_id).update(status=F('status'))
    game = Game.objects.select_for_update().filter(pk=game_id).first()
    if game is None:
        raise _error('game_not_found', 'The game does not exist.')
    if game.status != Game.ACTIVE:
        raise _error('game_not_active', 'Stages require an active game.')
    return game


def _player_ids(game):
    players = list(game.players.select_related('user').order_by('player_order'))
    ids = {player.pk for player in players}
    if len(players) != 3 or len(ids) != 3 or len({player.user_id for player in players}) != 3:
        raise _error('invalid_players', 'Stages require exactly three distinct game players.')
    return players, ids


def _linked_round(turn):
    return Round.objects.filter(stage_turn=turn).first()


def _validate_stage_data(game):
    """Reject gaps, duplicate attackers, skipped slots, and mismatched rounds."""
    players, player_ids = _player_ids(game)
    stages = list(game.stages.order_by('number'))
    numbers = [stage.number for stage in stages]
    if len(stages) > GameStage.MAX_STAGES or numbers != list(range(1, len(stages) + 1)):
        raise _error('inconsistent_state', 'Saved stages must be a contiguous sequence from one to six.')

    for stage_index, stage in enumerate(stages):
        turns = list(stage.turns.select_related('attacker').order_by('position'))
        if [turn.position for turn in turns] != [1, 2, 3]:
            raise _error('inconsistent_state', f'Stage {stage.number} must contain exactly three planned positions.')
        if {turn.attacker_id for turn in turns} != player_ids:
            raise _error('inconsistent_state', f'Stage {stage.number} must plan each game player exactly once.')
        if stage_index < len(stages) - 1 and stage.status != GameStage.COMPLETED:
            raise _error('inconsistent_state', 'A later stage exists before the previous stage completed.')
        if stage_index == len(stages) - 1 and stage.status not in (GameStage.ACTIVE, GameStage.COMPLETED):
            raise _error('inconsistent_state', 'The latest stage has an invalid status.')

        encountered_open_position = False
        all_complete = True
        for turn in turns:
            round_obj = _linked_round(turn)
            if turn.status == GameStageTurn.COMPLETED:
                if encountered_open_position:
                    raise _error('inconsistent_state', 'A later attack position completed before an earlier one.')
                if round_obj is None or round_obj.status != Round.COMPLETED or turn.completed_at is None:
                    raise _error('inconsistent_state', 'A completed position must have one completed linked round.')
            else:
                all_complete = False
                if turn.completed_at is not None:
                    raise _error('inconsistent_state', 'An unfinished attack position cannot have a completion time.')
                if encountered_open_position:
                    if turn.status != GameStageTurn.PLANNED or round_obj is not None:
                        raise _error('inconsistent_state', 'A later attack position started before an earlier one completed.')
                else:
                    encountered_open_position = True
                if turn.status == GameStageTurn.PLANNED:
                    if round_obj is not None and round_obj.status != Round.PENDING:
                        raise _error('inconsistent_state', 'A planned position can only have a pending round.')
                elif turn.status == GameStageTurn.ACTIVE:
                    if round_obj is None or round_obj.status != Round.ACTIVE:
                        raise _error('inconsistent_state', 'An active position must have one active round.')
                else:
                    raise _error('inconsistent_state', 'An attack position has an invalid status.')

            if round_obj is not None and (
                round_obj.game_id != game.pk
                or round_obj.attacker_id != turn.attacker_id
                or round_obj.round_type not in (Round.BATTLE, Round.CAPITAL_ATTACK)
            ):
                raise _error('inconsistent_state', 'A planned position and its linked round disagree.')

        if stage.status == GameStage.COMPLETED and not all_complete:
            raise _error('inconsistent_state', 'A completed stage must have three completed positions.')
        if stage.status == GameStage.ACTIVE and all_complete:
            raise _error('inconsistent_state', 'A stage with three completed positions must be marked complete.')
        if stage.status == GameStage.COMPLETED and stage.completed_at is None:
            raise _error('inconsistent_state', 'A completed stage is missing its completion time.')
        if stage.status == GameStage.ACTIVE and stage.completed_at is not None:
            raise _error('inconsistent_state', 'An active stage cannot have a completion time.')

    if stages and Round.objects.filter(
        game=game,
        status__in=(Round.PENDING, Round.ACTIVE),
        round_type=Round.CITY_CAPTURE,
    ).exists():
        raise _error('inconsistent_state', 'A city-capture round cannot remain unfinished after attack stages begin.')
    if Round.objects.filter(game=game, status__in=(Round.PENDING, Round.ACTIVE)).exclude(
        round_type__in=(Round.CITY_CAPTURE, Round.BONUS),
    ).exclude(stage_turn__isnull=False).exists():
        raise _error('inconsistent_state', 'An unfinished attack round is missing its planned position.')
    return players, stages


def _phase_prerequisites(game, stages):
    player_ids = set(game.players.values_list('pk', flat=True))
    if Territory.objects.filter(game=game, owner__isnull=False).exclude(owner_id__in=player_ids).exists():
        raise _error('map_not_ready', 'Every owned territory must belong to a player in this game.')
    if stages and Territory.objects.filter(game=game, owner__isnull=True).exists():
        raise _error('inconsistent_state', 'The map became incomplete after attack stages began.')
    if stages and TerritoryCaptureRight.objects.filter(game=game, status=TerritoryCaptureRight.PENDING).exists():
        raise _error('inconsistent_state', 'Unresolved capture rights cannot remain after attack stages begin.')
    if not stages:
        try:
            validate_game_map(game)
        except ValidationError as exc:
            raise _error('map_not_ready', 'The game map must be initialized and valid.') from exc
        return not Territory.objects.filter(game=game, owner__isnull=True).exists()
    return True


def get_game_progress(game_or_id):
    """Recover phase, stage, position, and next attacker from persisted rows."""
    game_id = _pk(game_or_id)
    game = Game.objects.filter(pk=game_id).first()
    if game is None:
        raise _error('game_not_found', 'The game does not exist.')
    if game.status != Game.ACTIVE:
        raise _error('game_not_active', 'Progress is available only for an active game.')
    _players, stages = _validate_stage_data(game)
    if not stages and Round.objects.filter(game=game, status__in=(Round.PENDING, Round.ACTIVE)).exists():
        return GameProgress(phase='conquest', waiting_for='unfinished_round')
    has_full_map = _phase_prerequisites(game, stages)
    if not has_full_map:
        return GameProgress(phase='conquest', waiting_for='free_territories')
    if not stages and TerritoryCaptureRight.objects.filter(game=game, status=TerritoryCaptureRight.PENDING).exists():
        return GameProgress(phase='conquest', waiting_for='capture_rights')
    if not stages:
        return GameProgress(phase='attacks', stage_number=1, position=1)

    latest = stages[-1]
    if latest.status == GameStage.COMPLETED:
        if latest.number == GameStage.MAX_STAGES:
            return GameProgress(phase='expected_final', stage_number=latest.number)
        return GameProgress(phase='attacks', stage_number=latest.number + 1, position=1)

    turn = latest.turns.select_related('attacker').filter(status__in=(GameStageTurn.PLANNED, GameStageTurn.ACTIVE)).order_by('position').first()
    if turn is None:
        raise _error('inconsistent_state', 'An active stage has no remaining position.')
    return GameProgress(
        phase='attacks',
        stage_number=latest.number,
        position=turn.position,
        next_attacker=turn.attacker,
        stage=latest,
        turn=turn,
        round=_linked_round(turn),
    )


def create_next_stage(game_or_id):
    """Persist the next random permutation, or return an existing active plan."""
    game_id = _pk(game_or_id)
    try:
        with transaction.atomic():
            game = _lock_game(game_id)
            _players, stages = _validate_stage_data(game)
            if not _phase_prerequisites(game, stages):
                raise _error('territories_remain', 'Attack stages start only after every territory is owned.')
            try:
                validate_game_map(game)
            except ValidationError as exc:
                raise _error('map_not_ready', 'The full project map must be valid before attacks begin.') from exc
            if TerritoryCaptureRight.objects.filter(game=game, status=TerritoryCaptureRight.PENDING).exists():
                raise _error('capture_rights_pending', 'All territory choices must be used before attacks begin.')

            if stages and stages[-1].status == GameStage.ACTIVE:
                return stages[-1]
            if stages and stages[-1].number == GameStage.MAX_STAGES:
                raise _error('stages_complete', 'All six attack stages are already complete.')
            if Round.objects.filter(game=game, status__in=(Round.PENDING, Round.ACTIVE)).exists():
                raise _error('unfinished_round_exists', 'Finish the current round before creating an attack stage.')
            previous_number = stages[-1].number if stages else 0
            players, _ids = _player_ids(game)
            random.SystemRandom().shuffle(players)
            stage = GameStage.objects.create(game=game, number=previous_number + 1, status=GameStage.ACTIVE)
            GameStageTurn.objects.bulk_create([
                GameStageTurn(stage=stage, position=position, attacker=player)
                for position, player in enumerate(players, start=1)
            ])
            return stage
    except GameStageOperationError:
        raise
    except IntegrityError as exc:
        raise _error('concurrent_access', 'Another stage operation changed this game; retry.') from exc
    except OperationalError as exc:
        raise _error('concurrent_access', 'The database is busy; retry this stage operation.') from exc
    except ValidationError as exc:
        raise _error('invalid_game_state', str(exc)) from exc

