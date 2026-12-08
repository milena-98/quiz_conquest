from datetime import datetime, timedelta, timezone as datetime_timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase

from accounts.models import User
from games.battles import BattleOperationError, create_battle
from games.initialization import initialize_game
from games.models import Capital, Game, GamePlayer, Round, RoundQuestion, Territory
from games.rounds import (
    RoundOperationError,
    advance_round,
    create_round,
    start_round,
    submit_answer,
    submit_choice_answer,
)
from games.stages import create_next_stage
from questions.models import AnswerOption, Category, ChoiceQuestion, NumericQuestion


class BattleTests(TestCase):
    def setUp(self):
        self.users = [
            User.objects.create_user(
                username=f'battle_player_{index}',
                email=f'battle_player_{index}@example.com',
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
        self.category = Category.objects.create(name='Battle questions')
        self.now = datetime(2026, 3, 1, 12, 0, tzinfo=datetime_timezone.utc)
        self.capitals = {
            capital.player_id: capital
            for capital in Capital.objects.filter(territory__game=self.game).select_related('territory')
        }
        self.attacker = self.players[0]
        self.defender = self.players[1]
        self.other = self.players[2]
        attacker_capital = self.capitals[self.attacker.pk].territory
        self.target = attacker_capital.neighbors.exclude(
            pk__in=Capital.objects.filter(territory__game=self.game).values_list('territory_id', flat=True)
        ).first()
        self.assertIsNotNone(self.target)
        Territory.objects.filter(game=self.game, owner__isnull=True).exclude(pk=self.target.pk).update(owner_id=self.attacker.pk)
        Territory.objects.filter(pk=self.target.pk).update(owner_id=self.defender.pk)
        self.target.refresh_from_db()
        self.assertFalse(Territory.objects.filter(game=self.game, owner__isnull=True).exists())

    def add_choice_questions(self, count=1):
        result = []
        for index in range(count):
            question = ChoiceQuestion.objects.create(
                category=self.category,
                text=f'Choice question {index + 1}?',
            )
            options = [
                AnswerOption.objects.create(
                    question=question,
                    text=f'Option {index + 1}.{position + 1}',
                    is_correct=(position == 0),
                )
                for position in range(4)
            ]
            result.append((question, options))
        return result

    def add_numeric_questions(self, count=1, correct_answer=42):
        return [
            NumericQuestion.objects.create(
                category=self.category,
                text=f'Numeric question {index + 1}?',
                correct_answer=correct_answer,
            )
            for index in range(count)
        ]

    def create_started_battle(self, target=None):
        self.ensure_stage()
        round_obj = create_battle(self.game, self.attacker, target or self.target)
        with patch('games.rounds.timezone.now', return_value=self.now):
            question = start_round(round_obj)
        round_obj.refresh_from_db()
        question.refresh_from_db()
        return round_obj, question

    def ensure_stage(self):
        if self.game.stages.exists():
            return self.game.stages.get(number=1)

        class KeepPlayerOrder:
            @staticmethod
            def shuffle(players):
                return None

        with patch('games.stages.random.SystemRandom', return_value=KeepPlayerOrder()):
            return create_next_stage(self.game)

    def answer_choice(self, question, player, correct, at=None):
        option = question.options.filter(is_correct_snapshot=correct).first()
        with patch('games.rounds.timezone.now', return_value=at or self.now + timedelta(seconds=1)):
            return submit_choice_answer(question, player, option.source_option_id)

    def answer_numeric(self, question, player, value, at=None):
        with patch('games.rounds.timezone.now', return_value=at or self.now + timedelta(seconds=1)):
            return submit_answer(question, player, value)

    def advance(self, round_obj, at=None, activation_at=None):
        at = at or self.now + timedelta(seconds=3)
        values = [at]
        if activation_at is not None:
            values.append(activation_at)
        with patch('games.rounds.timezone.now', side_effect=values):
            return advance_round(round_obj)

    def test_create_battle_fixes_target_derives_defender_and_excludes_third_player(self):
        choice, _options = self.add_choice_questions()[0]
        self.ensure_stage()
        round_obj = create_battle(self.game, self.attacker, self.target)
        question = round_obj.current_question
        self.assertEqual(round_obj.round_type, Round.BATTLE)
        self.assertEqual(round_obj.attacker_id, self.attacker.pk)
        self.assertEqual(round_obj.defender_id, self.defender.pk)
        self.assertEqual(round_obj.target_territory_id, self.target.pk)
        self.assertEqual(round_obj.choice_question_id, choice.pk)
        self.assertEqual(set(question.participants.values_list('pk', flat=True)), {self.attacker.pk, self.defender.pk})
        self.assertNotIn(self.other.pk, question.participants.values_list('pk', flat=True))
        self.assertEqual(question.options.count(), 4)

    def test_target_validation_rejects_own_free_foreign_nonadjacent_and_wrong_defender(self):
        self.add_choice_questions(6)
        self.ensure_stage()
        own = Territory.objects.filter(game=self.game, owner=self.attacker).exclude(pk=self.capitals[self.attacker.pk].territory_id).first()
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, own)
        self.assertEqual(caught.exception.reason, 'own_territory')
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, self.target, self.other)
        self.assertEqual(caught.exception.reason, 'defender_mismatch')

        Territory.objects.filter(pk=self.target.pk).update(owner=None)
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, self.target)
        self.assertEqual(caught.exception.reason, 'map_not_full')
        Territory.objects.filter(pk=self.target.pk).update(owner_id=self.defender.pk)

        outsider_users = [
            User.objects.create_user(
                username=f'battle_foreign_{index}',
                email=f'battle_foreign_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        foreign_game = Game.objects.create(created_by=outsider_users[0], status=Game.WAITING)
        for index, (user, color) in enumerate(zip(outsider_users, (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN))):
            GamePlayer.objects.create(game=foreign_game, user=user, player_order=index + 1, color=color)
        initialize_game(foreign_game)
        foreign = foreign_game.territories.first()
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, foreign)
        self.assertEqual(caught.exception.reason, 'foreign_territory')

        Territory.objects.exclude(pk=self.capitals[self.attacker.pk].territory_id).update(owner_id=self.defender.pk)
        nonadjacent = Territory.objects.filter(game=self.game, owner=self.defender).exclude(
            neighbors__owner=self.attacker,
        ).first()
        self.assertIsNotNone(nonadjacent)
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, nonadjacent)
        self.assertEqual(caught.exception.reason, 'not_adjacent')
        self.assertEqual(self.game.rounds.count(), 0)

    def test_choice_answer_rejects_foreign_question_option_and_third_player_without_consuming_answer(self):
        self.add_choice_questions(2)
        round_obj, question = self.create_started_battle()
        foreign_option = ChoiceQuestion.objects.exclude(pk=question.choice_question_id).first().answeroption_set.first()
        with self.assertRaises(RoundOperationError) as caught:
            self.answer_choice(question, self.other, True)
        self.assertEqual(caught.exception.reason, 'not_participant')
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=1)):
            with self.assertRaises(RoundOperationError) as caught:
                submit_choice_answer(question, self.attacker, foreign_option.pk)
        self.assertEqual(caught.exception.reason, 'invalid_input')
        self.assertEqual(round_obj.answers.count(), 0)
        self.answer_choice(question, self.attacker, True)
        with self.assertRaises(RoundOperationError) as caught:
            self.answer_choice(question, self.attacker, False)
        self.assertEqual(caught.exception.reason, 'already_answered')

    def test_one_correct_choice_answer_wins_and_successful_attack_scores_capture_atomically(self):
        self.add_choice_questions()
        round_obj, question = self.create_started_battle()
        self.answer_choice(question, self.attacker, True)
        self.answer_choice(question, self.defender, False, self.now + timedelta(seconds=2))
        result = self.advance(round_obj)
        result.refresh_from_db()
        self.target.refresh_from_db()
        self.attacker.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.attacker.pk)
        self.assertEqual(self.target.owner_id, self.attacker.pk)
        self.assertEqual(self.target.score, 1)
        self.assertEqual(result.victory_points_awarded, 5)
        self.assertEqual(result.capture_points_awarded, 1)
        self.assertEqual((result.target_score_before, result.target_score_after), (0, 1))
        self.assertEqual(self.attacker.score, 6)
        with self.assertRaises(RoundOperationError) as caught:
            advance_round(result)
        self.assertEqual(caught.exception.reason, 'invalid_state')
        self.attacker.refresh_from_db()
        self.assertEqual(self.attacker.score, 6)

    def test_defender_win_rewards_defender_without_changing_territory(self):
        self.add_choice_questions()
        Territory.objects.filter(pk=self.target.pk).update(score=4)
        round_obj, question = self.create_started_battle()
        self.answer_choice(question, self.attacker, False)
        self.answer_choice(question, self.defender, True)
        result = self.advance(round_obj)
        result.refresh_from_db()
        self.target.refresh_from_db()
        self.defender.refresh_from_db()
        self.assertEqual(result.winner_id, self.defender.pk)
        self.assertEqual((self.target.owner_id, self.target.score), (self.defender.pk, 4))
        self.assertEqual(self.defender.score, 5)
        self.assertEqual(result.capture_points_awarded, 0)
        self.assertIsNone(result.target_score_before)

    def test_two_correct_answers_start_a_numeric_step_with_a_fresh_deadline_and_typed_ids(self):
        self.add_choice_questions()
        numeric = self.add_numeric_questions()[0]
        round_obj, choice_step = self.create_started_battle()
        self.assertEqual(choice_step.choice_question_id, numeric.pk)
        self.answer_choice(choice_step, self.attacker, True)
        self.answer_choice(choice_step, self.defender, True, self.now + timedelta(seconds=2))
        activation = self.now + timedelta(seconds=11, microseconds=125)
        self.advance(round_obj, self.now + timedelta(seconds=3), activation)
        numeric_step = round_obj.current_question
        self.assertEqual(numeric_step.sequence, 2)
        self.assertEqual(numeric_step.question_type, Round.NUMERIC)
        self.assertEqual(numeric_step.numeric_question_id, numeric.pk)
        self.assertEqual(numeric_step.choice_question_id, None)
        self.assertEqual(numeric_step.activated_at, activation)
        self.assertEqual(numeric_step.deadline_at, activation + timedelta(seconds=10))
        self.assertEqual(set(numeric_step.participants.values_list('pk', flat=True)), {self.attacker.pk, self.defender.pk})
        self.assertEqual(choice_step.answers.count(), 2)
        self.assertEqual(round_obj.questions.count(), 2)

    def test_zero_correct_answers_including_missing_response_starts_another_choice_for_both(self):
        self.add_choice_questions(2)
        round_obj, first = self.create_started_battle()
        self.answer_choice(first, self.attacker, False)
        activation = first.deadline_at + timedelta(microseconds=5)
        self.advance(round_obj, first.deadline_at, activation)
        second = round_obj.current_question
        self.assertEqual(second.question_type, Round.CHOICE)
        self.assertEqual(second.sequence, 2)
        self.assertEqual(set(second.participants.values_list('pk', flat=True)), {self.attacker.pk, self.defender.pk})
        self.assertNotEqual(second.choice_question_id, first.choice_question_id)
        self.assertEqual(second.deadline_at - second.activated_at, timedelta(seconds=10))

    def test_numeric_tie_retries_only_tied_group_and_a_winner_on_third_step_finishes(self):
        self.add_choice_questions()
        self.add_numeric_questions(2, correct_answer=42)
        round_obj, choice_step = self.create_started_battle()
        for player in (self.attacker, self.defender):
            self.answer_choice(choice_step, player, True)
        self.advance(round_obj, self.now + timedelta(seconds=3), self.now + timedelta(seconds=11))
        numeric_step = round_obj.current_question
        tied_at = numeric_step.activated_at + timedelta(seconds=1)
        self.answer_numeric(numeric_step, self.attacker, 41, tied_at)
        self.answer_numeric(numeric_step, self.defender, 43, tied_at)
        self.advance(round_obj, tied_at + timedelta(seconds=1), tied_at + timedelta(seconds=11))
        final_step = round_obj.current_question
        self.assertEqual(final_step.sequence, 3)
        self.assertEqual(final_step.question_type, Round.NUMERIC)
        self.assertEqual(set(final_step.participants.values_list('pk', flat=True)), {self.attacker.pk, self.defender.pk})
        self.answer_numeric(final_step, self.defender, 42, final_step.activated_at + timedelta(seconds=1))
        result = self.advance(round_obj, final_step.activated_at + timedelta(seconds=10))
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.defender.pk)
        self.assertEqual(result.completion_reason, '')
        self.assertEqual(result.questions.count(), 3)

    def test_numeric_step_with_no_answers_stays_numeric_for_the_same_group(self):
        self.add_choice_questions()
        self.add_numeric_questions(2)
        round_obj, choice_step = self.create_started_battle()
        for player in (self.attacker, self.defender):
            self.answer_choice(choice_step, player, True)
        self.advance(round_obj, self.now + timedelta(seconds=3), self.now + timedelta(seconds=11))
        numeric_step = round_obj.current_question
        self.advance(round_obj, numeric_step.deadline_at, numeric_step.deadline_at + timedelta(microseconds=10))
        next_step = round_obj.current_question
        self.assertEqual(next_step.sequence, 3)
        self.assertEqual(next_step.question_type, Round.NUMERIC)
        self.assertEqual(set(next_step.participants.values_list('pk', flat=True)), {self.attacker.pk, self.defender.pk})

    def test_tied_numeric_result_finishes_without_winner_when_numeric_bank_is_empty(self):
        self.add_choice_questions()
        self.add_numeric_questions()
        round_obj, choice_step = self.create_started_battle()
        for player in (self.attacker, self.defender):
            self.answer_choice(choice_step, player, True)
        self.advance(round_obj, self.now + timedelta(seconds=3), self.now + timedelta(seconds=11))
        numeric_step = round_obj.current_question
        tied_at = numeric_step.activated_at + timedelta(seconds=1)
        self.answer_numeric(numeric_step, self.attacker, 41, tied_at)
        self.answer_numeric(numeric_step, self.defender, 43, tied_at)
        result = self.advance(round_obj, tied_at + timedelta(seconds=1))
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertIsNone(result.winner_id)
        self.assertEqual(result.completion_reason, Round.REASON_NO_WINNER_BANK_EXHAUSTED)
        self.assertEqual(result.questions.count(), 2)

    def test_choice_and_numeric_sources_are_snapshotted_after_source_edits(self):
        self.add_choice_questions()
        self.add_numeric_questions(1, correct_answer=42)
        round_obj, choice_step = self.create_started_battle()
        correct_option = choice_step.options.get(is_correct_snapshot=True)
        ChoiceQuestion.objects.filter(pk=choice_step.choice_question_id).update(text='Changed question text')
        AnswerOption.objects.filter(pk=correct_option.source_option_id).update(text='Changed option text', is_correct=False)
        self.answer_choice(choice_step, self.attacker, True)
        self.answer_choice(choice_step, self.defender, True)
        self.advance(round_obj, self.now + timedelta(seconds=3), self.now + timedelta(seconds=11))
        numeric_step = round_obj.current_question
        NumericQuestion.objects.filter(pk=numeric_step.numeric_question_id).update(text='Changed numeric text', correct_answer=999)
        self.answer_numeric(numeric_step, self.attacker, 42)
        self.answer_numeric(numeric_step, self.defender, 44, self.now + timedelta(seconds=2))
        self.advance(round_obj, self.now + timedelta(seconds=3))
        stored_choice = round_obj.questions.get(sequence=1)
        stored_numeric = round_obj.questions.get(sequence=2)
        self.assertEqual(stored_choice.question_text_snapshot, 'Choice question 1?')
        self.assertEqual(correct_option.text_snapshot, 'Option 1.1')
        self.assertTrue(round_obj.answers.get(round_question=stored_choice, player=self.attacker).is_correct)
        self.assertEqual(stored_numeric.question_text_snapshot, 'Numeric question 1?')
        self.assertEqual(stored_numeric.correct_answer_snapshot, 42)
        self.assertEqual(round_obj.answers.get(round_question=stored_numeric, player=self.attacker).absolute_error, 0)

    def test_target_owner_change_rolls_back_final_result_but_keeps_accepted_answers(self):
        self.add_choice_questions()
        round_obj, question = self.create_started_battle()
        self.answer_choice(question, self.attacker, True)
        self.answer_choice(question, self.defender, False)
        Territory.objects.filter(pk=self.target.pk).update(owner_id=self.other.pk)
        with self.assertRaises(RoundOperationError) as caught:
            self.advance(round_obj)
        self.assertEqual(caught.exception.reason, 'battle_target_changed')
        round_obj.refresh_from_db()
        question.refresh_from_db()
        self.attacker.refresh_from_db()
        self.assertEqual(round_obj.status, Round.ACTIVE)
        self.assertEqual(question.status, RoundQuestion.ACTIVE)
        self.assertEqual(round_obj.answers.count(), 2)
        self.assertEqual(self.attacker.score, 0)
        self.assertEqual(round_obj.winner_id, None)

    def test_capital_attack_awards_winner_without_mutating_capital_or_territory(self):
        self.add_choice_questions()
        capital = self.capitals[self.defender.pk]
        territory = capital.territory
        before = (territory.owner_id, territory.score, capital.player_id, capital.health)
        round_obj, question = self.create_started_battle(target=territory)
        self.assertEqual(round_obj.round_type, Round.CAPITAL_ATTACK)
        self.answer_choice(question, self.attacker, True)
        self.answer_choice(question, self.defender, False)
        result = self.advance(round_obj)
        result.refresh_from_db()
        territory.refresh_from_db()
        capital.refresh_from_db()
        self.attacker.refresh_from_db()
        self.assertEqual(result.winner_id, self.attacker.pk)
        self.assertEqual((territory.owner_id, territory.score, capital.player_id, capital.health), before)
        self.assertEqual(self.attacker.score, 5)

    def test_no_winner_reasons_distinguish_bank_exhaustion_and_question_limit(self):
        self.add_choice_questions()
        round_obj, first = self.create_started_battle()
        self.answer_choice(first, self.attacker, False)
        result = self.advance(round_obj, first.deadline_at)
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertIsNone(result.winner_id)
        self.assertEqual(result.completion_reason, Round.REASON_NO_WINNER_BANK_EXHAUSTED)
        self.assertEqual(self.target.owner_id, self.defender.pk)
        self.assertEqual(self.target.score, 0)

    def test_question_limit_takes_precedence_over_empty_choice_bank(self):
        self.add_choice_questions(3)
        limited_round, question = self.create_started_battle()
        for sequence in (1, 2, 3):
            for player in (self.attacker, self.defender):
                self.answer_choice(question, player, False)
            at = question.deadline_at if sequence == 3 else self.now + timedelta(seconds=3 + sequence)
            if sequence < 3:
                next_start = self.now + timedelta(seconds=10 + sequence)
                self.advance(limited_round, at, next_start)
                question = limited_round.current_question
            else:
                self.advance(limited_round, at)
        limited_round.refresh_from_db()
        self.assertEqual(limited_round.completion_reason, Round.REASON_NO_WINNER_QUESTION_LIMIT)
        self.assertEqual(limited_round.questions.count(), 3)

    def test_battle_refuses_while_another_round_or_capture_right_is_pending(self):
        self.add_choice_questions(2)
        numeric = self.add_numeric_questions(1)[0]
        Territory.objects.filter(pk=self.target.pk).update(owner=None)
        city_round = create_round(self.game)
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, self.target)
        self.assertEqual(caught.exception.reason, 'unfinished_round_exists')

        with patch('games.rounds.timezone.now', return_value=self.now):
            question = start_round(city_round)
        for player, value in zip(self.players, (0, 1, 2)):
            with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=1)):
                submit_answer(question, player, value)
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=2)):
            advance_round(city_round)
        self.assertTrue(city_round.capture_rights.filter(status='pending').exists())
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, self.target)
        self.assertEqual(caught.exception.reason, 'capture_rights_pending')

    def test_missing_or_invalid_initial_question_refuses_without_creating_round(self):
        invalid = ChoiceQuestion.objects.create(category=self.category, text='Not enough options?')
        for index in range(3):
            AnswerOption.objects.create(question=invalid, text=f'Invalid option {index + 1}', is_correct=index == 0)
        self.ensure_stage()
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.attacker, self.target)
        self.assertEqual(caught.exception.reason, 'no_question_available')
        self.assertEqual(self.game.rounds.count(), 0)


class ConcurrentBattleAdvanceTests(TransactionTestCase):
    reset_sequences = True

    def test_simultaneous_advances_create_only_one_next_question(self):
        now = datetime(2026, 3, 1, 12, 0, tzinfo=datetime_timezone.utc)
        users = [
            User.objects.create_user(
                username=f'concurrent_battle_{index}',
                email=f'concurrent_battle_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        game = Game.objects.create(created_by=users[0], status=Game.WAITING)
        players = [
            GamePlayer.objects.create(game=game, user=user, player_order=index + 1, color=color)
            for index, (user, color) in enumerate(zip(users, (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN)))
        ]
        initialize_game(game)
        capitals = {capital.player_id: capital for capital in Capital.objects.filter(territory__game=game)}
        attacker = players[0]
        defender = players[1]
        target = capitals[attacker.pk].territory.neighbors.exclude(
            pk__in=Capital.objects.filter(territory__game=game).values_list('territory_id', flat=True)
        ).first()
        Territory.objects.filter(game=game, owner__isnull=True).exclude(pk=target.pk).update(owner_id=attacker.pk)
        Territory.objects.filter(pk=target.pk).update(owner_id=defender.pk)
        category = Category.objects.create(name='Concurrent battles')
        choice = ChoiceQuestion.objects.create(category=category, text='Concurrent choice?')
        NumericQuestion.objects.create(category=category, text='Concurrent numeric?', correct_answer=0)
        for index in range(4):
            AnswerOption.objects.create(question=choice, text=f'Concurrent option {index + 1}', is_correct=index == 0)
        class KeepPlayerOrder:
            @staticmethod
            def shuffle(ordered_players):
                return None

        with patch('games.stages.random.SystemRandom', return_value=KeepPlayerOrder()):
            create_next_stage(game)
        round_obj = create_battle(game, attacker, target)
        with patch('games.rounds.timezone.now', return_value=now):
            question = start_round(round_obj)
        correct_option = question.options.get(is_correct_snapshot=True).source_option_id
        for player in (attacker, defender):
            with patch('games.rounds.timezone.now', return_value=now + timedelta(seconds=1)):
                submit_choice_answer(question, player, correct_option)

        barrier = Barrier(2)

        def advance_once():
            close_old_connections()
            barrier.wait()
            try:
                with patch('games.rounds.timezone.now', return_value=now + timedelta(seconds=3)):
                    advance_round(round_obj.pk)
                return 'advanced'
            except RoundOperationError as exc:
                return exc.reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: advance_once(), range(2)))

        round_obj.refresh_from_db()
        self.assertIn('advanced', results)
        self.assertEqual(round_obj.questions.count(), 2)
        self.assertEqual(round_obj.questions.filter(sequence=2, status=RoundQuestion.ACTIVE).count(), 1)

