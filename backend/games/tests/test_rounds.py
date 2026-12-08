from datetime import datetime, timedelta, timezone as datetime_timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.test import TransactionTestCase
from django.db import close_old_connections

from accounts.models import User
from games.initialization import initialize_game
from games.models import Game, GamePlayer, Round, RoundAnswer, RoundQuestion
from games.rounds import (
    RoundOperationError,
    advance_round,
    create_round,
    start_round,
    submit_answer,
)
from games.territory_capture import available_territories, choose_territory
from questions.models import Category, NumericQuestion


class CityCaptureRoundTests(TestCase):
    def setUp(self):
        self.users = [
            User.objects.create_user(
                username=f'round_player_{index}',
                email=f'round_player_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        self.game = Game.objects.create(created_by=self.users[0], status=Game.WAITING)
        self.players = [
            GamePlayer.objects.create(
                game=self.game,
                user=user,
                player_order=index + 1,
                color=color,
                score=0,
            )
            for index, (user, color) in enumerate(zip(
                self.users,
                (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
            ))
        ]
        initialize_game(self.game)
        self.category = Category.objects.create(name='Round tests')
        self.questions = []
        self.base_time = datetime(2026, 1, 1, 12, 0, tzinfo=datetime_timezone.utc)
        self.add_questions(5)

    def add_questions(self, count):
        for index in range(len(self.questions), len(self.questions) + count):
            self.questions.append(NumericQuestion.objects.create(
                category=self.category,
                text=f'Round question {index + 1}: estimate the distance.',
                correct_answer=0,
            ))

    def create_started_round(self):
        round_obj = create_round(self.game.pk)
        initial = round_obj.current_question
        self.assertEqual(round_obj.status, Round.PENDING)
        self.assertIsNone(round_obj.winner_id)
        self.assertIsNone(round_obj.completed_at)
        self.assertEqual(initial.status, RoundQuestion.PENDING)
        self.assertIsNone(initial.activated_at)
        self.assertIsNone(initial.deadline_at)
        with patch('games.rounds.timezone.now', return_value=self.base_time):
            start_round(round_obj.pk)
        round_obj.refresh_from_db()
        initial.refresh_from_db()
        self.assertEqual(round_obj.status, Round.ACTIVE)
        self.assertEqual(initial.status, RoundQuestion.ACTIVE)
        self.assertEqual(initial.activated_at, self.base_time)
        self.assertEqual(initial.deadline_at, self.base_time + timedelta(seconds=10))
        with patch('games.models.timezone.now', return_value=self.base_time + timedelta(seconds=5)):
            self.assertEqual(initial.remaining_time, timedelta(seconds=5))
        return round_obj, initial

    def answer(self, question, player, value, at):
        with patch('games.rounds.timezone.now', return_value=at):
            return submit_answer(question.pk, player.pk, value)

    def advance(self, round_obj, at, activation_at=None):
        times = [at]
        if activation_at is not None:
            times.append(activation_at)
        with patch('games.rounds.timezone.now', side_effect=times):
            return advance_round(round_obj.pk)

    def answer_all(self, question, values, at=None):
        at = at or self.base_time + timedelta(seconds=1)
        return [self.answer(question, player, value, at) for player, value in zip(self.players, values)]

    def test_create_start_and_finish_sets_number_winner_and_history(self):
        round_obj, question = self.create_started_round()
        self.assertEqual(round_obj.number, 1)
        self.assertEqual(set(question.participants.values_list('pk', flat=True)), {p.pk for p in self.players})
        answers = self.answer_all(question, [0, -4, 2])
        result = self.advance(round_obj, self.base_time + timedelta(seconds=2))

        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, answers[0].player_id)
        self.assertEqual(result.runner_up_id, answers[2].player_id)
        self.assertEqual(result.completed_at, self.base_time + timedelta(seconds=2))
        self.assertEqual(result.completion_reason, '')
        self.assertEqual(result.questions.count(), 1)
        self.assertEqual(result.current_question.status, RoundQuestion.COMPLETED)
        self.assertEqual(self.game.get_current_round().pk, result.pk)
        result.winner_id = answers[2].player_id
        with self.assertRaises(ValidationError):
            result.save(update_fields=('winner',))

    def test_absolutely_closest_answer_beats_faster_farther_answer(self):
        round_obj, question = self.create_started_round()
        self.answer(question, self.players[0], 4, self.base_time + timedelta(seconds=1))
        self.answer(question, self.players[1], 1, self.base_time + timedelta(seconds=2))
        self.answer(question, self.players[2], -3, self.base_time + timedelta(seconds=3))

        result = self.advance(round_obj, self.base_time + timedelta(seconds=4))
        result.refresh_from_db()
        self.assertEqual(result.winner_id, self.players[1].pk)
        self.assertEqual(result.runner_up_id, self.players[2].pk)

    def test_equal_distance_is_broken_by_exact_response_time(self):
        round_obj, question = self.create_started_round()
        self.answer(question, self.players[0], -1, self.base_time + timedelta(seconds=2, microseconds=1))
        self.answer(question, self.players[1], 1, self.base_time + timedelta(seconds=2))
        self.answer(question, self.players[2], 5, self.base_time + timedelta(seconds=3))

        result = self.advance(round_obj, self.base_time + timedelta(seconds=4))
        result.refresh_from_db()
        self.assertEqual(result.winner_id, self.players[1].pk)
        self.assertEqual(result.runner_up_id, self.players[0].pk)

    def test_single_accepted_answer_fills_only_first_place(self):
        round_obj, question = self.create_started_round()
        self.answer(question, self.players[1], 0, self.base_time + timedelta(seconds=1))

        result = self.advance(round_obj, question.deadline_at)
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.players[1].pk)
        self.assertIsNone(result.runner_up_id)
        self.assertEqual(result.completion_reason, Round.REASON_INSUFFICIENT_ANSWERS)

    def test_foreign_player_duplicate_and_invalid_values_are_refused(self):
        round_obj, question = self.create_started_round()
        outsider_user = User.objects.create_user(
            username='round_outsider', email='round_outsider@example.com', password='secret123',
        )
        other_game = Game.objects.create(created_by=outsider_user, status=Game.WAITING)
        outsider = GamePlayer.objects.create(
            game=other_game, user=outsider_user, player_order=1, color=GamePlayer.RED,
        )
        for invalid in (True, 1.25, '1.25', 'not an integer', 2 ** 31):
            with self.assertRaises(RoundOperationError) as caught:
                self.answer(question, self.players[0], invalid, self.base_time + timedelta(seconds=1))
            self.assertEqual(caught.exception.reason, 'invalid_input')
        with self.assertRaises(RoundOperationError) as caught:
            self.answer(question, outsider, 7, self.base_time + timedelta(seconds=1))
        self.assertEqual(caught.exception.reason, 'not_participant')
        self.assertEqual(RoundAnswer.objects.filter(round_question=question).count(), 0)

        self.answer(question, self.players[0], ' 7 ', self.base_time + timedelta(seconds=1))
        with self.assertRaises(RoundOperationError) as caught:
            self.answer(question, self.players[0], 9, self.base_time + timedelta(seconds=2))
        self.assertEqual(caught.exception.reason, 'already_answered')
        self.assertEqual(RoundAnswer.objects.filter(round_question=question, player=self.players[0]).count(), 1)
        self.assertEqual(RoundAnswer.objects.get(round_question=question, player=self.players[0]).numeric_value, 7)
        round_obj.refresh_from_db()
        self.assertEqual(round_obj.status, Round.ACTIVE)

    def test_answers_are_rejected_before_start_and_after_completion(self):
        round_obj = create_round(self.game.pk)
        question = round_obj.current_question
        with self.assertRaises(RoundOperationError) as caught:
            self.answer(question, self.players[0], 1, self.base_time)
        self.assertEqual(caught.exception.reason, 'invalid_state')

        with patch('games.rounds.timezone.now', return_value=self.base_time):
            start_round(round_obj)
        question.refresh_from_db()
        self.answer_all(question, [0, 1, 2])
        advance_round(round_obj.pk)
        with self.assertRaises(RoundOperationError) as caught:
            advance_round(round_obj.pk)
        self.assertEqual(caught.exception.reason, 'invalid_state')

    def test_deadline_is_open_before_and_closed_exactly_at_and_after_boundary(self):
        round_obj, question = self.create_started_round()
        self.answer(question, self.players[0], 0, question.deadline_at - timedelta(microseconds=1))
        for player, at in (
            (self.players[1], question.deadline_at),
            (self.players[2], question.deadline_at + timedelta(microseconds=1)),
        ):
            with self.assertRaises(RoundOperationError) as caught:
                self.answer(question, player, 0, at)
            self.assertEqual(caught.exception.reason, 'deadline_closed')
        self.assertEqual(RoundAnswer.objects.filter(round_question=question).count(), 1)

    def test_early_result_processing_is_refused_without_mutation(self):
        round_obj, question = self.create_started_round()
        self.answer(question, self.players[0], 0, self.base_time + timedelta(seconds=1))
        with self.assertRaises(RoundOperationError) as caught:
            self.advance(round_obj, self.base_time + timedelta(seconds=2))
        self.assertEqual(caught.exception.reason, 'round_not_ready')
        question.refresh_from_db()
        round_obj.refresh_from_db()
        self.assertEqual(question.status, RoundQuestion.ACTIVE)
        self.assertEqual(round_obj.status, Round.ACTIVE)

    def test_exact_tie_gets_new_question_only_for_tied_subgroup_and_new_deadline(self):
        round_obj, first_question = self.create_started_round()
        # Player 3 is fixed at first place; players 1 and 2 tie for second.
        self.answer(first_question, self.players[0], -1, self.base_time + timedelta(seconds=1))
        self.answer(first_question, self.players[1], 1, self.base_time + timedelta(seconds=1))
        self.answer(first_question, self.players[2], 0, self.base_time + timedelta(seconds=1))
        activation = self.base_time + timedelta(seconds=12, microseconds=325)
        self.advance(round_obj, self.base_time + timedelta(seconds=2), activation)

        round_obj.refresh_from_db()
        first_question.refresh_from_db()
        second_question = round_obj.current_question
        self.assertEqual(round_obj.status, Round.ACTIVE)
        self.assertIsNone(round_obj.winner_id)
        self.assertEqual(first_question.status, RoundQuestion.COMPLETED)
        self.assertEqual(second_question.sequence, 2)
        self.assertEqual(second_question.status, RoundQuestion.ACTIVE)
        self.assertEqual(second_question.target_place_start, 2)
        self.assertEqual(second_question.target_place_end, 2)
        self.assertEqual(set(second_question.participants.values_list('pk', flat=True)), {self.players[0].pk, self.players[1].pk})
        self.assertEqual(second_question.activated_at, activation)
        self.assertEqual(second_question.deadline_at, activation + timedelta(seconds=10))
        self.assertNotEqual(second_question.numeric_question_id, first_question.numeric_question_id)

        self.answer(second_question, self.players[0], 1, activation + timedelta(seconds=1))
        self.answer(second_question, self.players[1], 3, activation + timedelta(seconds=2))
        self.advance(round_obj, activation + timedelta(seconds=3))
        round_obj.refresh_from_db()
        self.assertEqual(round_obj.status, Round.COMPLETED)
        self.assertEqual(round_obj.winner_id, self.players[2].pk)
        self.assertEqual(round_obj.runner_up_id, self.players[0].pk)
        self.assertEqual(round_obj.questions.count(), 2)

    def test_tied_winner_question_does_not_promote_a_lower_nonparticipant(self):
        round_obj, first_question = self.create_started_round()
        self.answer(first_question, self.players[0], -1, self.base_time + timedelta(seconds=1))
        self.answer(first_question, self.players[1], 1, self.base_time + timedelta(seconds=1))
        self.answer(first_question, self.players[2], 8, self.base_time + timedelta(seconds=1))
        activation = self.base_time + timedelta(seconds=11)
        self.advance(round_obj, first_question.deadline_at, activation)
        tie_question = round_obj.current_question
        self.assertEqual(tie_question.target_place_start, 1)
        self.assertEqual(tie_question.target_place_end, 2)
        self.assertEqual(set(tie_question.participants.values_list('pk', flat=True)), {self.players[0].pk, self.players[1].pk})

        self.answer(tie_question, self.players[0], 0, activation + timedelta(seconds=1))
        result = self.advance(round_obj, activation + timedelta(seconds=10))
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.players[0].pk)
        self.assertIsNone(result.runner_up_id)
        self.assertNotEqual(result.winner_id, self.players[2].pk)
        self.assertEqual(result.completion_reason, Round.REASON_INSUFFICIENT_ANSWERS)

    def test_no_answers_activate_a_fresh_question_for_the_same_group(self):
        round_obj, first_question = self.create_started_round()
        activation = first_question.deadline_at + timedelta(microseconds=10)
        self.advance(round_obj, first_question.deadline_at, activation)
        round_obj.refresh_from_db()
        second_question = round_obj.current_question
        self.assertEqual(second_question.sequence, 2)
        self.assertEqual(second_question.target_place_start, 1)
        self.assertEqual(second_question.target_place_end, 2)
        self.assertEqual(set(second_question.participants.values_list('pk', flat=True)), {p.pk for p in self.players})
        self.assertEqual(second_question.deadline_at - second_question.activated_at, timedelta(seconds=10))

    def test_bank_exhaustion_preserves_resolved_winner_with_incomplete_second(self):
        self.questions = self.questions[:1]
        NumericQuestion.objects.exclude(pk=self.questions[0].pk).delete()
        round_obj, question = self.create_started_round()
        self.answer(question, self.players[0], 0, self.base_time + timedelta(seconds=1))
        self.answer(question, self.players[1], -1, self.base_time + timedelta(seconds=1))
        self.answer(question, self.players[2], 1, self.base_time + timedelta(seconds=1))
        result = self.advance(round_obj, self.base_time + timedelta(seconds=2))
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.players[0].pk)
        self.assertIsNone(result.runner_up_id)
        self.assertEqual(result.completion_reason, Round.REASON_BANK_EXHAUSTED)

    def test_source_edit_does_not_change_question_or_answer_snapshot(self):
        round_obj, question = self.create_started_round()
        source = question.numeric_question
        source.text = 'Edited after asking'
        source.correct_answer = 500
        source.save(update_fields=('text', 'correct_answer'))
        self.answer(question, self.players[0], 0, self.base_time + timedelta(seconds=1))
        self.answer(question, self.players[1], 5, self.base_time + timedelta(seconds=2))
        self.answer(question, self.players[2], 9, self.base_time + timedelta(seconds=3))
        self.advance(round_obj, self.base_time + timedelta(seconds=4))

        question.refresh_from_db()
        round_obj.refresh_from_db()
        self.assertNotEqual(question.question_text_snapshot, source.text)
        self.assertEqual(question.correct_answer_snapshot, 0)
        self.assertEqual(round_obj.winner_id, self.players[0].pk)
        stored_answer = RoundAnswer.objects.get(round_question=question, player=self.players[0])
        self.assertEqual(stored_answer.absolute_error, 0)

    def test_no_answer_retries_then_bank_exhaustion_finishes_without_winner(self):
        self.questions = self.questions[:1]
        NumericQuestion.objects.exclude(pk=self.questions[0].pk).delete()
        round_obj, question = self.create_started_round()
        self.advance(round_obj, question.deadline_at)

        round_obj.refresh_from_db()
        question.refresh_from_db()
        self.assertEqual(question.status, RoundQuestion.COMPLETED)
        self.assertEqual(round_obj.status, Round.COMPLETED)
        self.assertIsNone(round_obj.winner_id)
        self.assertEqual(round_obj.completion_reason, Round.REASON_NO_WINNER_BANK_EXHAUSTED)
        round_obj.completion_reason = ''
        with self.assertRaises(ValidationError):
            round_obj.full_clean()

    def test_question_limit_keeps_unresolved_tie_empty_and_third_question_can_win(self):
        self.questions = self.questions[:3]
        NumericQuestion.objects.exclude(pk__in=[q.pk for q in self.questions]).delete()
        round_obj, question = self.create_started_round()
        for sequence in (1, 2):
            self.answer_all(question, [1, -1, 1], at=question.activated_at + timedelta(seconds=1))
            next_start = self.base_time + timedelta(seconds=11 * sequence)
            self.advance(round_obj, question.deadline_at, next_start)
            round_obj.refresh_from_db()
            question = round_obj.current_question
        self.assertEqual(question.sequence, 3)
        self.answer_all(question, [0, 1, 2], at=question.activated_at + timedelta(seconds=1))
        result = self.advance(round_obj, question.activated_at + timedelta(seconds=2))
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.players[0].pk)
        self.assertEqual(result.runner_up_id, self.players[1].pk)
        self.assertEqual(result.completion_reason, '')
        self.assertEqual(result.questions.count(), 3)

    def test_unresolved_tie_at_question_limit_records_reason(self):
        self.questions = self.questions[:3]
        NumericQuestion.objects.exclude(pk__in=[q.pk for q in self.questions]).delete()
        round_obj, question = self.create_started_round()
        for sequence in (1, 2, 3):
            self.answer_all(question, [0, 0, 0], at=question.activated_at + timedelta(seconds=1))
            now = question.activated_at + timedelta(seconds=2)
            if sequence < 3:
                next_start = question.activated_at + timedelta(seconds=11)
                self.advance(round_obj, now, next_start)
                round_obj.refresh_from_db()
                question = round_obj.current_question
            else:
                self.advance(round_obj, now)

        round_obj.refresh_from_db()
        self.assertEqual(round_obj.status, Round.COMPLETED)
        self.assertIsNone(round_obj.winner_id)
        self.assertIsNone(round_obj.runner_up_id)
        self.assertEqual(round_obj.completion_reason, Round.REASON_NO_WINNER_QUESTION_LIMIT)
        self.assertIsNotNone(round_obj.completed_at)

    def test_no_initial_question_refuses_without_writes_and_numbers_do_not_fill_gaps(self):
        NumericQuestion.objects.all().delete()
        NumericQuestion.objects.create(category=self.category, text='   ', correct_answer=0)
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game.pk)
        self.assertEqual(caught.exception.reason, 'no_question_available')
        self.assertEqual(self.game.rounds.count(), 0)

        NumericQuestion.objects.all().delete()
        self.questions = []
        self.add_questions(3)
        first, question = self.create_started_round()
        self.answer_all(question, [0, 1, 2])
        self.advance(first, self.base_time + timedelta(seconds=2))
        while (right := first.capture_rights.filter(status='pending').order_by('sequence').first()):
            target = available_territories(self.game, right.player).first()
            choose_territory(self.game, right.player, target)
        legacy = Round.objects.create(
            game=self.game,
            number=8,
            status=Round.PENDING,
            question_type=Round.NUMERIC,
            numeric_question=self.questions[-1],
        )
        Round.objects.filter(pk=legacy.pk).update(status=Round.COMPLETED)
        second = create_round(self.game)
        self.assertEqual(second.number, 9)
        self.assertEqual(self.game.get_current_round().pk, second.pk)

    def test_lifecycle_and_current_round_errors_are_distinct(self):
        with self.assertRaises(RoundOperationError) as caught:
            create_round(999999)
        self.assertEqual(caught.exception.reason, 'game_not_found')
        with self.assertRaises(RoundOperationError) as caught:
            start_round(999999)
        self.assertEqual(caught.exception.reason, 'round_not_found')

        round_obj = create_round(self.game.pk)
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'unfinished_round_exists')

        Game.objects.filter(pk=self.game.pk).update(status=Game.WAITING)
        with self.assertRaises(RoundOperationError) as caught:
            start_round(round_obj.pk)
        self.assertEqual(caught.exception.reason, 'game_not_active')


class ConcurrentRoundAnswerTests(TransactionTestCase):
    reset_sequences = True

    def test_two_simultaneous_answers_from_one_player_accept_only_one(self):
        users = [
            User.objects.create_user(
                username=f'concurrent_round_{index}',
                email=f'concurrent_round_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        game = Game.objects.create(created_by=users[0], status=Game.WAITING)
        players = [
            GamePlayer.objects.create(
                game=game,
                user=user,
                player_order=index + 1,
                color=color,
            )
            for index, (user, color) in enumerate(zip(
                users,
                (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
            ))
        ]
        initialize_game(game)
        category = Category.objects.create(name='Concurrent round test')
        NumericQuestion.objects.create(category=category, text='Concurrent estimate?', correct_answer=10)
        round_obj = create_round(game.pk)
        question = start_round(round_obj.pk)
        barrier = Barrier(2)

        def attempt(value):
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                submit_answer(question.pk, players[0].pk, value)
                return 'accepted'
            except RoundOperationError as exc:
                return exc.reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, (10, 11)))

        self.assertEqual(outcomes.count('accepted'), 1, msg=f'Concurrent outcomes: {outcomes!r}')
        self.assertEqual(RoundAnswer.objects.filter(round_question_id=question.pk, player_id=players[0].pk).count(), 1)
        self.assertTrue(set(outcomes) - {'accepted'} <= {'already_answered', 'concurrent_access'})

