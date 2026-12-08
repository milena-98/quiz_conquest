"""Atomic game finalization and persistent final-result presentation."""

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Max
from django.utils import timezone

from .models import (
    Game,
    GameFinalization,
    GameFinalLeader,
    GameFinalStanding,
    GamePlayer,
    Round,
    Territory,
    TerritoryCaptureRight,
)
from .stages import GameStageOperationError, get_game_progress
from .territories import validate_game_map
from .territory_capture import VICTORY_BONUS


class GameFinalizationError(Exception):
    """An expected refusal from game-finalization operations."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


def _pk(value):
    return getattr(value, 'pk', value)


def _ranked_rows(players):
    ordered = sorted(players, key=lambda player: -player.score)
    rows = []
    place = 0
    previous_score = None
    for index, player in enumerate(ordered, start=1):
        if player.score != previous_score:
            place = index
            previous_score = player.score
        rows.append({
            'player_id': player.pk,
            'username': player.user.get_username(),
            'score': player.score,
            'place': place,
        })
    return rows


def _save_standings(finalization, players):
    for row in _ranked_rows(players):
        GameFinalStanding.objects.create(
            finalization=finalization,
            player_id=row['player_id'],
            score=row['score'],
            place=row['place'],
        )


def _serialize_finalization(finalization):
    if finalization.is_completed:
        standings = [
            {
                'player_id': standing.player_id,
                'username': standing.player.user.get_username(),
                'score': standing.score,
                'place': standing.place,
            }
            for standing in finalization.standings.select_related('player__user').all()
        ]
    else:
        standings = _ranked_rows(list(finalization.game.players.select_related('user').order_by('player_order')))
    leaders = [
        {'player_id': leader.player_id, 'score_at_start': leader.score_at_start}
        for leader in finalization.leaders.all()
    ]
    bonus_round = getattr(finalization, 'bonus_round', None)
    state = finalization.status
    return {
        'game_id': finalization.game_id,
        'game_status': finalization.game.status,
        'state': state,
        'winner_id': finalization.winner_id,
        'reason': finalization.reason,
        'leaders': leaders,
        'standings': standings,
        'bonus_round_id': bonus_round.pk if bonus_round else None,
    }


def get_final_result(game_or_id):
    """Return a stable view of readiness, the open bonus, or the stored result.

    Equal scores share a place using competition ranking (1, 1, 3). Before a
    finalization, standings are a live snapshot; once finalization begins, its
    leaders and terminal standings are persisted records.
    """
    game_id = _pk(game_or_id)
    game = Game.objects.filter(pk=game_id).first()
    if game is None:
        raise GameFinalizationError('game_not_found', 'The game does not exist.')
    finalization = GameFinalization.objects.filter(game_id=game_id).first()
    if finalization is not None:
        return _serialize_finalization(
            GameFinalization.objects.select_related('game', 'winner').get(pk=finalization.pk),
        )
    players = list(game.players.select_related('user').order_by('player_order'))
    state = 'in_progress'
    if game.status == Game.ACTIVE:
        try:
            if get_game_progress(game).phase == 'expected_final':
                state = 'expected_final'
        except GameStageOperationError:
            state = 'in_progress'
    elif game.status == Game.FINISHED:
        state = 'legacy_completed'
    return {
        'game_id': game.pk,
        'game_status': game.status,
        'state': state,
        'winner_id': None,
        'reason': '',
        'leaders': [],
        'standings': _ranked_rows(players),
        'bonus_round_id': None,
    }


def _assert_ready(game):
    if game.status != Game.ACTIVE:
        raise GameFinalizationError('game_not_active', 'Only an active game can be finalized.')
    try:
        progress = get_game_progress(game)
    except GameStageOperationError as exc:
        raise GameFinalizationError('invalid_plan', str(exc)) from exc
    if progress.phase != 'expected_final':
        raise GameFinalizationError('not_ready', 'All six planned stages and eighteen attacks must be complete first.')
    try:
        validate_game_map(game)
    except ValidationError as exc:
        raise GameFinalizationError('invalid_map', 'The initialized game map must remain valid through finalization.') from exc
    if Territory.objects.filter(game=game, owner__isnull=True).exists():
        raise GameFinalizationError('territories_remain', 'Every territory must have an owner before finalization.')
    if TerritoryCaptureRight.objects.filter(game=game, status=TerritoryCaptureRight.PENDING).exists():
        raise GameFinalizationError('capture_rights_pending', 'Every territory choice must be used before finalization.')
    if Round.objects.filter(game=game, status__in=(Round.PENDING, Round.ACTIVE)).exists():
        raise GameFinalizationError('unfinished_round_exists', 'Finish every round before finalization.')
    if game.stages.count() != 6 or sum(stage.turns.filter(status='completed').count() for stage in game.stages.all()) != 18:
        raise GameFinalizationError('invalid_plan', 'The final result requires all eighteen planned positions to be complete.')


def finalize_game(game_or_id):
    """Finalize a ready game, or create its one fixed-participant bonus round.

    The operation is idempotent. A repeated call returns the persisted state
    and cannot replace a bonus question or its participants.
    """
    game_id = _pk(game_or_id)
    try:
        with transaction.atomic():
            # SQLite has no row locks; this no-op update serializes finalizers.
            Game.objects.filter(pk=game_id).update(status=F('status'))
            game = Game.objects.select_for_update().filter(pk=game_id).first()
            if game is None:
                raise GameFinalizationError('game_not_found', 'The game does not exist.')
            existing = GameFinalization.objects.filter(game=game).first()
            if existing is not None:
                return get_final_result(game.pk)
            _assert_ready(game)
            players = list(game.players.select_for_update().select_related('user').order_by('player_order'))
            if len(players) != 3:
                raise GameFinalizationError('invalid_players', 'A finalized game must have exactly three players.')
            highest = max(player.score for player in players)
            leaders = [player for player in players if player.score == highest]
            now = timezone.now()

            if len(leaders) > 1:
                # Import lazily so finalization and round operations can share
                # the snapshot helpers without a module import cycle.
                from .rounds import _choose_question, _create_round_question

                source = _choose_question(game.pk)
                if source is None:
                    raise GameFinalizationError('no_question_available', 'No unused valid numeric question is available for the bonus.')
                finalization = GameFinalization.objects.create(
                    game=game,
                    status=GameFinalization.BONUS_PENDING,
                    reason='',
                )
                for player in leaders:
                    GameFinalLeader.objects.create(
                        finalization=finalization,
                        player=player,
                        score_at_start=player.score,
                    )
                highest_round = Round.objects.filter(game=game).aggregate(value=Max('number'))['value'] or 0
                bonus_round = Round.objects.create(
                    game=game,
                    number=highest_round + 1,
                    status=Round.PENDING,
                    round_type=Round.BONUS,
                    question_type=Round.NUMERIC,
                    numeric_question=source,
                    ranking_places_required=1,
                    finalization=finalization,
                )
                _create_round_question(
                    bonus_round,
                    source,
                    sequence=1,
                    player_ids=[player.pk for player in leaders],
                    place_start=1,
                    place_end=1,
                )
                return get_final_result(game.pk)

            winner = leaders[0]
            finalization = GameFinalization.objects.create(
                game=game,
                status=GameFinalization.COMPLETED_WINNER,
                winner=winner,
                reason=GameFinalization.REASON_UNIQUE_LEADER,
                completed_at=now,
            )
            for player in leaders:
                GameFinalLeader.objects.create(
                    finalization=finalization,
                    player=player,
                    score_at_start=player.score,
                )
            _save_standings(finalization, players)
            updated = Game.objects.filter(pk=game.pk, status=Game.ACTIVE).update(
                status=Game.COMPLETED,
                finished_at=now,
            )
            if updated != 1:
                raise GameFinalizationError('game_not_active', 'The game changed before its result could be saved.')
            return get_final_result(game.pk)
    except GameFinalizationError:
        raise
    except (IntegrityError, OperationalError) as exc:
        raise GameFinalizationError('concurrent_access', 'Another finalization operation changed this game; retry.') from exc


def complete_bonus_round(round_obj, now, winner_id=None, reason=''):
    """Settle a bonus, final standings, and terminal game status atomically."""
    finalization = GameFinalization.objects.select_for_update().get(pk=round_obj.finalization_id)
    if finalization.status != GameFinalization.BONUS_PENDING:
        raise GameFinalizationError('already_finalized', 'This bonus has already been settled.')
    if winner_id is not None and not finalization.leaders.filter(player_id=winner_id).exists():
        raise GameFinalizationError('invalid_winner', 'Only a fixed bonus leader can win the bonus.')

    round_obj.resolved_first_id = winner_id
    round_obj.resolved_second_id = None
    round_obj.winner_id = winner_id
    round_obj.runner_up_id = None
    round_obj.status = Round.COMPLETED
    round_obj.completed_at = now
    round_obj.finished_at = now
    round_obj.completion_reason = reason
    round_obj.victory_points_awarded = 0
    round_obj.winner_score_before = None
    round_obj.winner_score_after = None
    if winner_id is not None:
        winner = GamePlayer.objects.select_for_update().get(pk=winner_id, game_id=round_obj.game_id)
        round_obj.winner_score_before = winner.score
        round_obj.victory_points_awarded = VICTORY_BONUS
        round_obj.winner_score_after = winner.score + VICTORY_BONUS
        GamePlayer.objects.filter(pk=winner.pk).update(score=round_obj.winner_score_after)
        winner.score = round_obj.winner_score_after
        finalization.status = GameFinalization.COMPLETED_WINNER
        finalization.winner = winner
        finalization.reason = GameFinalization.REASON_BONUS_WINNER
    else:
        finalization.status = GameFinalization.COMPLETED_TIE
        finalization.winner = None
        finalization.reason = (
            GameFinalization.REASON_BONUS_QUESTION_LIMIT
            if reason == Round.REASON_NO_WINNER_QUESTION_LIMIT
            else GameFinalization.REASON_BONUS_BANK_EXHAUSTED
        )
    finalization.completed_at = now
    round_obj.save(update_fields=(
        'resolved_first', 'resolved_second', 'winner', 'runner_up', 'status',
        'completed_at', 'finished_at', 'completion_reason', 'victory_points_awarded',
        'winner_score_before', 'winner_score_after',
    ))
    finalization.save(update_fields=('status', 'winner', 'reason', 'completed_at'))
    players = list(GamePlayer.objects.select_for_update().filter(game_id=round_obj.game_id).select_related('user').order_by('player_order'))
    _save_standings(finalization, players)
    updated = Game.objects.filter(pk=round_obj.game_id, status=Game.ACTIVE).update(
        status=Game.COMPLETED,
        finished_at=now,
    )
    if updated != 1:
        raise GameFinalizationError('game_not_active', 'The game changed before the final result could be saved.')
    return round_obj
