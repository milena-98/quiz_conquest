"""Transactional operations for the city-capture round lifecycle."""

import random
import re

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F, Max
from django.utils import timezone

from questions.models import AnswerOption, ChoiceQuestion, NumericQuestion

from .models import (
    Game,
    GamePlayer,
    GameStage,
    GameStageTurn,
    RoundQuestionOption,
    Round,
    RoundAnswer,
    RoundQuestion,
    RoundQuestionParticipant,
    Territory,
    TerritoryCaptureRight,
)
from .finalization import GameFinalizationError, complete_bonus_round
from .territory_capture import (
    VICTORY_BONUS,
    create_capture_rights_for_completed_round,
)


class RoundOperationError(Exception):
    """An expected failure from a round operation, with a stable reason code."""

    def __init__(self, reason, message):
        self.reason = reason
        super().__init__(message)


_INTEGER_TEXT = re.compile(r'^[+-]?\d+$')
_INT32_MIN = -(2 ** 31)
_INT32_MAX = (2 ** 31) - 1


def _pk(value):
    return getattr(value, 'pk', value)


def _operation_error(reason, message):
    return RoundOperationError(reason, message)


def _active_game_or_error(game):
    if game is None:
        raise _operation_error('game_not_found', 'The game does not exist.')
    if game.status != Game.ACTIVE:
        raise _operation_error('game_not_active', 'The game must be active for round operations.')
    return game


def _lock_round(round_id):
    """Lock game first so all round mutations use a consistent lock order."""
    Round.objects.filter(pk=round_id).update(number=F('number'))
    game_id = Round.objects.filter(pk=round_id).values_list('game_id', flat=True).first()
    if game_id is None:
        raise _operation_error('round_not_found', 'The round does not exist.')
    game = Game.objects.select_for_update().filter(pk=game_id).first()
    _active_game_or_error(game)
    round_obj = Round.objects.select_for_update().filter(pk=round_id, game_id=game_id).first()
    if round_obj is None:
        raise _operation_error('round_not_found', 'The round does not exist.')
    return game, round_obj


def _available_questions(game_id):
    used_ids = RoundQuestion.objects.filter(game_id=game_id).exclude(
        numeric_question_id__isnull=True,
    ).values_list('numeric_question_id', flat=True)
    return [question for question in NumericQuestion.objects.exclude(pk__in=used_ids) if question.text.strip()]


def _choose_question(game_id):
    questions = _available_questions(game_id)
    return random.SystemRandom().choice(questions) if questions else None


def _available_choice_questions(game_id):
    used_ids = RoundQuestion.objects.filter(game_id=game_id).exclude(
        choice_question_id__isnull=True,
    ).values_list('choice_question_id', flat=True)
    candidates = []
    for question in ChoiceQuestion.objects.exclude(pk__in=used_ids).prefetch_related('answeroption_set'):
        options = list(question.answeroption_set.all().order_by('pk'))
        if (
            question.text.strip()
            and len(options) == 4
            and all(option.text.strip() for option in options)
            and sum(option.is_correct for option in options) == 1
        ):
            candidates.append((question, options))
    return candidates


def _choose_choice_question(game_id):
    candidates = _available_choice_questions(game_id)
    return random.SystemRandom().choice(candidates) if candidates else None


def _accepted_answer_exists(question_id, player_id):
    try:
        return RoundAnswer.objects.filter(round_question_id=question_id, player_id=player_id).exists()
    except OperationalError:
        return False


def _create_round_question(round_obj, question, sequence, player_ids, place_start, place_end):
    q = RoundQuestion.objects.create(
        round=round_obj,
        game_id=round_obj.game_id,
        sequence=sequence,
        numeric_question=question,
        question_text_snapshot=question.text,
        correct_answer_snapshot=question.correct_answer,
        target_place_start=place_start,
        target_place_end=place_end,
        status=RoundQuestion.PENDING,
    )
    RoundQuestionParticipant.objects.bulk_create([
        RoundQuestionParticipant(round_question=q, player_id=player_id)
        for player_id in sorted(set(player_ids))
    ])
    return q


def _create_choice_round_question(round_obj, source, sequence, player_ids):
    question, options = source
    q = RoundQuestion.objects.create(
        round=round_obj,
        game_id=round_obj.game_id,
        sequence=sequence,
        question_type=Round.CHOICE,
        choice_question=question,
        question_text_snapshot=question.text,
        target_place_start=1,
        target_place_end=1,
        status=RoundQuestion.PENDING,
    )
    RoundQuestionOption.objects.bulk_create([
        RoundQuestionOption(
            round_question=q,
            source_option=option,
            position=position,
            text_snapshot=option.text,
            is_correct_snapshot=option.is_correct,
        )
        for position, option in enumerate(options, start=1)
    ])
    RoundQuestionParticipant.objects.bulk_create([
        RoundQuestionParticipant(round_question=q, player_id=player_id)
        for player_id in sorted(set(player_ids))
    ])
    return q


def _activate_question(question, activated_at):
    question.status = RoundQuestion.ACTIVE
    question.activated_at = activated_at
    question.deadline_at = activated_at + RoundQuestion.ANSWER_WINDOW
    question.save(update_fields=('status', 'activated_at', 'deadline_at'))
    return question


def create_round(game_or_id):
    """Create the next pending city-capture round, its snapshot and participants."""
    game_id = _pk(game_or_id)
    try:
        with transaction.atomic():
            Game.objects.filter(pk=game_id).update(status=F('status'))
            game = Game.objects.select_for_update().filter(pk=game_id).first()
            _active_game_or_error(game)
            players = list(game.players.select_for_update().select_related('user').order_by('player_order'))
            if len(players) != 3 or len({player.user_id for player in players}) != 3:
                raise _operation_error('invalid_players', 'An active game needs exactly three distinct player records.')
            if GameStage.objects.filter(game=game).exists():
                raise _operation_error('attacks_started', 'City-capture rounds cannot be created after attack stages begin.')
            if Round.objects.filter(game=game, status__in=(Round.PENDING, Round.ACTIVE)).exists():
                raise _operation_error('unfinished_round_exists', 'The game already has an unfinished round.')
            if TerritoryCaptureRight.objects.filter(game=game, status=TerritoryCaptureRight.PENDING).exists():
                raise _operation_error('capture_rights_pending', 'All territory choices from the previous round must be used first.')
            free_territory_count = Territory.objects.filter(game=game, owner__isnull=True).count()
            if free_territory_count == 0:
                raise _operation_error('territories_exhausted', 'All territories in this game have been captured.')
            question = _choose_question(game.pk)
            if question is None:
                raise _operation_error('no_question_available', 'No unused valid numeric question is available.')
            highest_number = Round.objects.filter(game=game).aggregate(max_number=Max('number'))['max_number'] or 0
            round_obj = Round.objects.create(
                game=game,
                number=highest_number + 1,
                status=Round.PENDING,
                round_type=Round.CITY_CAPTURE,
                question_type=Round.NUMERIC,
                numeric_question=question,
                free_territories_at_start=free_territory_count,
                ranking_places_required=2 if free_territory_count >= 3 else 1,
            )
            _create_round_question(
                round_obj,
                question,
                sequence=1,
                player_ids=[player.pk for player in players],
                place_start=1,
                place_end=round_obj.ranking_places_required,
            )
            return round_obj
    except RoundOperationError:
        raise
    except IntegrityError as exc:
        raise _operation_error('concurrent_access', 'Another round operation changed this game; retry.') from exc
    except OperationalError as exc:
        raise _operation_error('concurrent_access', 'The database is busy; retry this round operation.') from exc


def start_round(round_or_id):
    """Activate a pending round and start the initial ten-second answer window."""
    round_id = _pk(round_or_id)
    try:
        with transaction.atomic():
            _game, round_obj = _lock_round(round_id)
            if round_obj.status != Round.PENDING:
                raise _operation_error('invalid_state', 'Only a pending round can be started.')
            question = RoundQuestion.objects.select_for_update().filter(round=round_obj, sequence=1).first()
            if question is None or question.status != RoundQuestion.PENDING:
                raise _operation_error('invalid_state', 'The pending round has no initial pending question.')
            if round_obj.round_type == Round.CITY_CAPTURE:
                if question.participants.count() != 3 or question.question_type != Round.NUMERIC:
                    raise _operation_error('invalid_state', 'A city-capture question must include all three players and be numeric.')
            elif round_obj.round_type in (Round.BATTLE, Round.CAPITAL_ATTACK):
                participant_ids = set(question.participants.values_list('pk', flat=True))
                expected_ids = {round_obj.attacker_id, round_obj.defender_id}
                if participant_ids != expected_ids or question.question_type != Round.CHOICE:
                    raise _operation_error('invalid_state', 'A battle must begin with a choice question for its two participants.')
                if question.options.count() != 4 or question.options.filter(is_correct_snapshot=True).count() != 1:
                    raise _operation_error('invalid_state', 'The initial choice question must have four options and one correct answer.')
            elif round_obj.round_type == Round.BONUS:
                finalization = round_obj.finalization
                expected_ids = set(finalization.leaders.values_list('player_id', flat=True))
                participant_ids = set(question.participants.values_list('pk', flat=True))
                if (
                    finalization.status != finalization.BONUS_PENDING
                    or question.question_type != Round.NUMERIC
                    or participant_ids != expected_ids
                    or len(expected_ids) not in (2, 3)
                ):
                    raise _operation_error('invalid_state', 'A bonus must start with its fixed tied leaders and a numeric question.')
            else:
                raise _operation_error('invalid_state', 'This round type cannot be started through the round service.')
            if round_obj.round_type == Round.CITY_CAPTURE and round_obj.free_territories_at_start is None:
                free_count = Territory.objects.filter(game_id=round_obj.game_id, owner__isnull=True).count()
                if free_count == 0:
                    raise _operation_error('territories_exhausted', 'All territories in this game have been captured.')
                round_obj.free_territories_at_start = free_count
                round_obj.ranking_places_required = 2 if free_count >= 3 else 1
                round_obj.save(update_fields=('free_territories_at_start', 'ranking_places_required'))
                question.target_place_end = round_obj.ranking_places_required
                question.save(update_fields=('target_place_end',))
            now = timezone.now()
            _activate_question(question, now)
            round_obj.status = Round.ACTIVE
            round_obj.started_at = now
            round_obj.save(update_fields=('status', 'started_at'))
            if round_obj.stage_turn_id:
                turn = round_obj.stage_turn
                if turn.status != turn.PLANNED:
                    raise _operation_error('invalid_state', 'The planned attack position is not available to start.')
                turn.status = turn.ACTIVE
                turn.save(update_fields=('status',))
            return question
    except RoundOperationError:
        raise
    except (IntegrityError, OperationalError) as exc:
        raise _operation_error('concurrent_access', 'Another round operation changed this round; retry.') from exc


def _parse_answer(value):
    if type(value) is int:
        parsed = value
    elif isinstance(value, str) and _INTEGER_TEXT.fullmatch(value.strip()):
        parsed = int(value.strip())
    else:
        raise _operation_error('invalid_input', 'Answer must be a whole integer.')
    if parsed < _INT32_MIN or parsed > _INT32_MAX:
        raise _operation_error('invalid_input', 'Answer must fit the supported signed 32-bit integer range.')
    return parsed


def submit_answer(round_question_or_id, player_or_id, value):
    """Record one participant's integer answer using a trusted application timestamp."""
    question_id = _pk(round_question_or_id)
    player_id = _pk(player_or_id)
    parsed = _parse_answer(value)
    try:
        with transaction.atomic():
            # Start with a conditional no-op write. SQLite has no row locks;
            # making this the transaction's first statement prevents two
            # readers from both trying to upgrade stale read transactions.
            RoundQuestion.objects.filter(pk=question_id, status=RoundQuestion.ACTIVE).update(
                sequence=F('sequence'),
            )
            question_ref = RoundQuestion.objects.filter(pk=question_id).values('round_id', 'game_id').first()
            if question_ref is None:
                raise _operation_error('question_not_found', 'The round question does not exist.')
            game = Game.objects.select_for_update().filter(pk=question_ref['game_id']).first()
            _active_game_or_error(game)
            round_obj = Round.objects.select_for_update().filter(pk=question_ref['round_id']).first()
            question = RoundQuestion.objects.select_for_update().filter(pk=question_id).first()
            if round_obj is None or question is None:
                raise _operation_error('question_not_found', 'The round question does not exist.')
            if round_obj.status != Round.ACTIVE or question.status != RoundQuestion.ACTIVE:
                raise _operation_error('invalid_state', 'Answers are accepted only for the current active question.')
            if question.question_type != Round.NUMERIC:
                raise _operation_error('invalid_state', 'Use the choice-answer operation for a choice question.')
            player = GamePlayer.objects.filter(pk=player_id, game_id=game.pk).first()
            if player is None:
                if not GamePlayer.objects.filter(pk=player_id).exists():
                    raise _operation_error('player_not_found', 'The player record does not exist.')
                raise _operation_error('not_participant', 'The player does not belong to this game.')
            if not question.participants.filter(pk=player.pk).exists():
                raise _operation_error('not_participant', 'The player is not part of this question.')

            # Capture once before the deadline check; use this same value for ranking speed.
            now = timezone.now()
            if question.deadline_at is None:
                raise _operation_error('invalid_state', 'The active question has no deadline.')
            if now >= question.deadline_at:
                raise _operation_error('deadline_closed', 'The ten-second answer window has closed.')
            if RoundAnswer.objects.filter(round_question=question, player=player).exists():
                raise _operation_error('already_answered', 'This player already has an accepted answer.')
            answer = RoundAnswer(
                round=round_obj,
                round_question=question,
                player=player,
                numeric_value=parsed,
                absolute_error=abs(parsed - question.correct_answer_snapshot),
                is_correct=(parsed == question.correct_answer_snapshot),
                points_awarded=0,
                submitted_at=now,
            )
            answer.save(force_insert=True)
            return answer
    except RoundOperationError:
        raise
    except IntegrityError as exc:
        if _accepted_answer_exists(question_id, player_id):
            raise _operation_error('already_answered', 'This player already has an accepted answer.') from exc
        raise _operation_error('concurrent_access', 'Another round operation changed this question; retry.') from exc
    except OperationalError as exc:
        if _accepted_answer_exists(question_id, player_id):
            raise _operation_error('already_answered', 'This player already has an accepted answer.') from exc
        raise _operation_error('concurrent_access', 'The database is busy; retry this answer.') from exc
    except ValidationError as exc:
        if _accepted_answer_exists(question_id, player_id):
            raise _operation_error('already_answered', 'This player already has an accepted answer.') from exc
        raise _operation_error('invalid_input', str(exc)) from exc


def submit_choice_answer(round_question_or_id, player_or_id, option_or_id):
    """Record one choice by its source option, matched against this question's snapshot."""
    question_id = _pk(round_question_or_id)
    player_id = _pk(player_or_id)
    option_id = _pk(option_or_id)
    try:
        with transaction.atomic():
            RoundQuestion.objects.filter(pk=question_id, status=RoundQuestion.ACTIVE).update(
                sequence=F('sequence'),
            )
            question_ref = RoundQuestion.objects.filter(pk=question_id).values('round_id', 'game_id').first()
            if question_ref is None:
                raise _operation_error('question_not_found', 'The round question does not exist.')
            game = Game.objects.select_for_update().filter(pk=question_ref['game_id']).first()
            _active_game_or_error(game)
            round_obj = Round.objects.select_for_update().filter(pk=question_ref['round_id']).first()
            question = RoundQuestion.objects.select_for_update().filter(pk=question_id).first()
            if round_obj is None or question is None:
                raise _operation_error('question_not_found', 'The round question does not exist.')
            if round_obj.round_type not in (Round.BATTLE, Round.CAPITAL_ATTACK) or question.question_type != Round.CHOICE:
                raise _operation_error('invalid_state', 'Choice answers are accepted only for an active battle choice question.')
            if round_obj.status != Round.ACTIVE or question.status != RoundQuestion.ACTIVE:
                raise _operation_error('invalid_state', 'Answers are accepted only for the current active question.')
            player = GamePlayer.objects.filter(pk=player_id, game_id=game.pk).first()
            if player is None:
                if not GamePlayer.objects.filter(pk=player_id).exists():
                    raise _operation_error('player_not_found', 'The player record does not exist.')
                raise _operation_error('not_participant', 'The player does not belong to this game.')
            if not question.participants.filter(pk=player.pk).exists():
                raise _operation_error('not_participant', 'The player is not part of this question.')
            now = timezone.now()
            if question.deadline_at is None:
                raise _operation_error('invalid_state', 'The active question has no deadline.')
            if now >= question.deadline_at:
                raise _operation_error('deadline_closed', 'The ten-second answer window has closed.')
            if RoundAnswer.objects.filter(round_question=question, player=player).exists():
                raise _operation_error('already_answered', 'This player already has an accepted answer.')
            if not AnswerOption.objects.filter(pk=option_id).exists():
                raise _operation_error('invalid_input', 'The selected option does not exist.')
            snapshot_option = RoundQuestionOption.objects.filter(
                round_question=question,
                source_option_id=option_id,
            ).first()
            if snapshot_option is None:
                raise _operation_error('invalid_input', 'The selected option does not belong to this question snapshot.')
            answer = RoundAnswer(
                round=round_obj,
                round_question=question,
                player=player,
                selected_option_id=option_id,
                selected_round_question_option=snapshot_option,
                is_correct=snapshot_option.is_correct_snapshot,
                points_awarded=0,
                submitted_at=now,
            )
            answer.save(force_insert=True)
            return answer
    except RoundOperationError:
        raise
    except IntegrityError as exc:
        if _accepted_answer_exists(question_id, player_id):
            raise _operation_error('already_answered', 'This player already has an accepted answer.') from exc
        raise _operation_error('concurrent_access', 'Another round operation changed this question; retry.') from exc
    except OperationalError as exc:
        if _accepted_answer_exists(question_id, player_id):
            raise _operation_error('already_answered', 'This player already has an accepted answer.') from exc
        raise _operation_error('concurrent_access', 'The database is busy; retry this answer.') from exc
    except ValidationError as exc:
        if _accepted_answer_exists(question_id, player_id):
            raise _operation_error('already_answered', 'This player already has an accepted answer.') from exc
        raise _operation_error('invalid_input', str(exc)) from exc


def _answers_for(question):
    return list(
        RoundAnswer.objects.filter(round_question=question)
        .select_related('player')
        .order_by('absolute_error', 'submitted_at', 'pk')
    )


def _answer_groups(answers):
    groups = []
    for answer in answers:
        key = (answer.absolute_error, answer.submitted_at)
        if not groups or groups[-1][0] != key:
            groups.append((key, [answer]))
        else:
            groups[-1][1].append(answer)
    return groups


def _resolve_question(question, round_obj):
    """Return (new first, new second, tied participants, target start/end, incomplete)."""
    first_id = round_obj.resolved_first_id
    second_id = round_obj.resolved_second_id
    answers = _answers_for(question)
    if not answers:
        ids = list(question.participants.values_list('pk', flat=True))
        return first_id, second_id, ids, question.target_place_start, question.target_place_end, None

    cursor = question.target_place_start
    tie_ids = None
    tie_start = tie_end = None
    groups = _answer_groups(answers)
    for _key, group in groups:
        if cursor > question.target_place_end:
            break
        if len(group) > 1:
            tie_ids = [answer.player_id for answer in group]
            tie_start = cursor
            tie_end = min(question.target_place_end, cursor + len(group) - 1)
            break
        if cursor == 1:
            first_id = group[0].player_id
        elif cursor == 2:
            second_id = group[0].player_id
        cursor += 1

    if tie_ids:
        return first_id, second_id, tie_ids, tie_start, tie_end, None

    # A sole accepted answer earns the highest targeted place; absent players
    # do not enter the ranking as zero-valued answers.
    accepted_count = len(answers)
    if accepted_count == 1:
        only_id = answers[0].player_id
        if question.target_place_start == 1:
            first_id = only_id
            if question.target_place_end == 2:
                second_id = None
        else:
            second_id = only_id

    if question.target_place_start == 1 and first_id is None:
        return first_id, second_id, None, None, None, 'insufficient_answers'
    if question.target_place_end == 2 and second_id is None:
        return first_id, second_id, None, None, None, 'insufficient_answers'
    return first_id, second_id, None, None, None, None


def _available_reason(first_id, reason):
    if first_id:
        return reason
    if reason == Round.REASON_QUESTION_LIMIT:
        return Round.REASON_NO_WINNER_QUESTION_LIMIT
    if reason == Round.REASON_BANK_EXHAUSTED:
        return Round.REASON_NO_WINNER_BANK_EXHAUSTED
    return reason


def _complete_round(round_obj, now, first_id, second_id, reason=''):
    round_obj.resolved_first_id = first_id
    round_obj.resolved_second_id = second_id
    round_obj.winner_id = first_id
    round_obj.runner_up_id = second_id
    round_obj.status = Round.COMPLETED
    round_obj.completed_at = now
    round_obj.finished_at = now
    round_obj.completion_reason = reason
    round_obj.victory_points_awarded = 0
    round_obj.winner_score_before = None
    round_obj.winner_score_after = None
    if round_obj.round_type == Round.CITY_CAPTURE and first_id is not None:
        winner = GamePlayer.objects.select_for_update().get(pk=first_id)
        round_obj.winner_score_before = winner.score
        round_obj.victory_points_awarded = VICTORY_BONUS
        round_obj.winner_score_after = winner.score + VICTORY_BONUS
        winner.score = round_obj.winner_score_after
        winner.save(update_fields=('score',))
    round_obj.save(update_fields=(
        'resolved_first', 'resolved_second', 'winner', 'runner_up', 'status',
        'completed_at', 'finished_at', 'completion_reason', 'victory_points_awarded',
        'winner_score_before', 'winner_score_after',
    ))
    if round_obj.round_type == Round.CITY_CAPTURE:
        create_capture_rights_for_completed_round(round_obj)


def _complete_battle(round_obj, now, winner_id=None, reason=''):
    """Settle a battle and its score/territory changes in the caller's transaction."""
    territory = Territory.objects.select_for_update().filter(pk=round_obj.target_territory_id).first()
    if territory is None or territory.game_id != round_obj.game_id or territory.owner_id != round_obj.defender_id:
        raise _operation_error('battle_target_changed', 'The battle target is no longer owned by its recorded defender.')
    if round_obj.round_type == Round.CAPITAL_ATTACK:
        capital = round_obj.target_capital
        if capital is None or capital.territory_id != territory.pk or capital.player_id != round_obj.defender_id:
            raise _operation_error('battle_target_changed', 'The recorded capital no longer matches the battle target.')

    round_obj.resolved_first_id = winner_id
    round_obj.resolved_second_id = None
    round_obj.winner_id = winner_id
    round_obj.runner_up_id = None
    round_obj.status = Round.COMPLETED
    round_obj.completed_at = now
    round_obj.finished_at = now
    round_obj.completion_reason = reason
    round_obj.victory_points_awarded = 0
    round_obj.capture_points_awarded = 0
    round_obj.winner_score_before = None
    round_obj.winner_score_after = None
    round_obj.target_score_before = None
    round_obj.target_score_after = None

    if winner_id is not None:
        winner = GamePlayer.objects.select_for_update().get(pk=winner_id, game_id=round_obj.game_id)
        round_obj.winner_score_before = winner.score
        round_obj.victory_points_awarded = VICTORY_BONUS
        award = VICTORY_BONUS
        if round_obj.round_type == Round.BATTLE and winner_id == round_obj.attacker_id:
            round_obj.target_score_before = territory.score
            round_obj.target_score_after = territory.score + 1
            round_obj.capture_points_awarded = round_obj.target_score_after
            award += round_obj.capture_points_awarded
            territory.owner_id = round_obj.attacker_id
            territory.score = round_obj.target_score_after
            territory.save(update_fields=('owner', 'score'))
        round_obj.winner_score_after = winner.score + award
        winner.score = round_obj.winner_score_after
        winner.save(update_fields=('score',))

    round_obj.save(update_fields=(
        'resolved_first', 'resolved_second', 'winner', 'runner_up', 'status',
        'completed_at', 'finished_at', 'completion_reason', 'victory_points_awarded',
        'capture_points_awarded', 'winner_score_before', 'winner_score_after',
        'target_score_before', 'target_score_after',
    ))
    if round_obj.stage_turn_id:
        turn = GameStageTurn.objects.select_for_update().get(pk=round_obj.stage_turn_id)
        if turn.status != turn.ACTIVE:
            raise _operation_error('inconsistent_state', 'The completed attack is not the active planned position.')
        turn.status = turn.COMPLETED
        turn.completed_at = now
        turn.save(update_fields=('status', 'completed_at'))
        if turn.position == 3:
            stage = GameStage.objects.select_for_update().get(pk=turn.stage_id)
            stage.status = stage.COMPLETED
            stage.completed_at = now
            stage.save(update_fields=('status', 'completed_at'))


def _advance_battle(round_obj, question, now):
    if question.question_type == Round.CHOICE:
        correct_count = RoundAnswer.objects.filter(round_question=question, is_correct=True).count()
        if correct_count == 1:
            winner_id = RoundAnswer.objects.get(round_question=question, is_correct=True).player_id
            _complete_battle(round_obj, now, winner_id=winner_id)
            return round_obj
        next_type = Round.NUMERIC if correct_count == 2 else Round.CHOICE
        if question.sequence >= RoundQuestion.MAX_QUESTIONS:
            _complete_battle(round_obj, now, reason=Round.REASON_NO_WINNER_QUESTION_LIMIT)
            return round_obj
        if next_type == Round.NUMERIC:
            source = _choose_question(round_obj.game_id)
        else:
            source = _choose_choice_question(round_obj.game_id)
        if source is None:
            _complete_battle(round_obj, now, reason=Round.REASON_NO_WINNER_BANK_EXHAUSTED)
            return round_obj
        participants = list(question.participants.values_list('pk', flat=True))
        if next_type == Round.NUMERIC:
            next_question = _create_round_question(
                round_obj,
                source,
                sequence=question.sequence + 1,
                player_ids=participants,
                place_start=1,
                place_end=1,
            )
        else:
            next_question = _create_choice_round_question(
                round_obj,
                source,
                sequence=question.sequence + 1,
                player_ids=participants,
            )
    elif question.question_type == Round.NUMERIC:
        first_id, _second_id, tie_ids, _tie_start, _tie_end, _incomplete = _resolve_question(question, round_obj)
        if first_id is not None:
            _complete_battle(round_obj, now, winner_id=first_id)
            return round_obj
        if question.sequence >= RoundQuestion.MAX_QUESTIONS:
            _complete_battle(round_obj, now, reason=Round.REASON_NO_WINNER_QUESTION_LIMIT)
            return round_obj
        source = _choose_question(round_obj.game_id)
        if source is None:
            _complete_battle(round_obj, now, reason=Round.REASON_NO_WINNER_BANK_EXHAUSTED)
            return round_obj
        if tie_ids is None:
            tie_ids = list(question.participants.values_list('pk', flat=True))
        next_question = _create_round_question(
            round_obj,
            source,
            sequence=question.sequence + 1,
            player_ids=tie_ids,
            place_start=1,
            place_end=1,
        )
    else:
        raise _operation_error('invalid_state', 'The active battle question has an invalid type.')

    _activate_question(next_question, timezone.now())
    return round_obj


def _advance_bonus(round_obj, question, now):
    first_id, _second_id, tie_ids, _tie_start, _tie_end, _incomplete = _resolve_question(question, round_obj)
    if first_id is not None:
        try:
            return complete_bonus_round(round_obj, now, winner_id=first_id)
        except GameFinalizationError as exc:
            raise _operation_error(exc.reason, str(exc)) from exc

    if question.sequence >= RoundQuestion.MAX_QUESTIONS:
        reason = Round.REASON_NO_WINNER_QUESTION_LIMIT
    else:
        source = _choose_question(round_obj.game_id)
        if source is None:
            reason = Round.REASON_NO_WINNER_BANK_EXHAUSTED
        else:
            if tie_ids is None:
                tie_ids = list(question.participants.values_list('pk', flat=True))
            next_question = _create_round_question(
                round_obj,
                source,
                sequence=question.sequence + 1,
                player_ids=tie_ids,
                place_start=1,
                place_end=1,
            )
            _activate_question(next_question, timezone.now())
            return round_obj
    try:
        return complete_bonus_round(round_obj, now, reason=reason)
    except GameFinalizationError as exc:
        raise _operation_error(exc.reason, str(exc)) from exc


def advance_round(round_or_id):
    """Explicitly process a ready question and either activate a tie-break or finish."""
    round_id = _pk(round_or_id)
    try:
        with transaction.atomic():
            _game, round_obj = _lock_round(round_id)
            if round_obj.status != Round.ACTIVE:
                raise _operation_error('invalid_state', 'Only an active round can be processed.')
            question = RoundQuestion.objects.select_for_update().filter(
                round=round_obj,
                status=RoundQuestion.ACTIVE,
            ).first()
            if question is None:
                raise _operation_error('invalid_state', 'The active round has no active question.')
            participant_count = question.participants.count()
            if participant_count == 0:
                raise _operation_error('invalid_state', 'The active question has no participants.')
            answer_count = RoundAnswer.objects.filter(round_question=question).count()
            now = timezone.now()
            if question.deadline_at is None:
                raise _operation_error('invalid_state', 'The active question has no deadline.')
            if answer_count < participant_count and now < question.deadline_at:
                raise _operation_error('round_not_ready', 'Wait for every participant or the answer deadline.')

            question.status = RoundQuestion.COMPLETED
            question.completed_at = now
            question.save(update_fields=('status', 'completed_at'))

            if round_obj.round_type in (Round.BATTLE, Round.CAPITAL_ATTACK):
                return _advance_battle(round_obj, question, now)
            if round_obj.round_type == Round.BONUS:
                return _advance_bonus(round_obj, question, now)

            first_id, second_id, tie_ids, tie_start, tie_end, incomplete = _resolve_question(question, round_obj)
            round_obj.resolved_first_id = first_id
            round_obj.resolved_second_id = second_id
            round_obj.save(update_fields=('resolved_first', 'resolved_second'))

            required_places = round_obj.ranking_places_required or 2
            ranking_complete = first_id is not None and (required_places == 1 or second_id is not None)
            if tie_ids is None and incomplete is None and ranking_complete:
                _complete_round(round_obj, now, first_id, second_id)
                return round_obj
            if tie_ids is None and incomplete:
                _complete_round(round_obj, now, first_id, second_id, Round.REASON_INSUFFICIENT_ANSWERS)
                return round_obj

            if question.sequence >= RoundQuestion.MAX_QUESTIONS:
                reason = _available_reason(first_id, Round.REASON_QUESTION_LIMIT)
                _complete_round(round_obj, now, first_id, second_id, reason)
                return round_obj

            next_source = _choose_question(round_obj.game_id)
            if next_source is None:
                reason = _available_reason(first_id, Round.REASON_BANK_EXHAUSTED)
                _complete_round(round_obj, now, first_id, second_id, reason)
                return round_obj

            if tie_ids is None:
                # This is the no-answer case: everyone in the unresolved group
                # receives a fresh question with the same target places.
                tie_ids = list(question.participants.values_list('pk', flat=True))
                tie_start, tie_end = question.target_place_start, question.target_place_end
            next_question = _create_round_question(
                round_obj,
                next_source,
                sequence=question.sequence + 1,
                player_ids=tie_ids,
                place_start=tie_start,
                place_end=tie_end,
            )
            activated_at = timezone.now()
            next_question.status = RoundQuestion.ACTIVE
            next_question.activated_at = activated_at
            next_question.deadline_at = activated_at + RoundQuestion.ANSWER_WINDOW
            next_question.save(update_fields=('status', 'activated_at', 'deadline_at'))
            return round_obj
    except RoundOperationError:
        raise
    except IntegrityError as exc:
        raise _operation_error('concurrent_access', 'Another round operation changed this round; retry.') from exc
    except OperationalError as exc:
        raise _operation_error('concurrent_access', 'The database is busy; retry this round operation.') from exc

