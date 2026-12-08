from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as datetime_timezone
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase

from accounts.models import User
from games.battles import BattleOperationError, create_battle
from games.initialization import initialize_game
from games.models import (
    Capital,
    Game,
    GamePlayer,
    GameStage,
    GameStageTurn,
    Round,
    RoundQuestion,
    Territory,
)
from games.rounds import RoundOperationError, advance_round, create_round, start_round, submit_answer, submit_choice_answer
from games.stages import GameStageOperationError, create_next_stage, get_game_progress
from games.territory_capture import choose_territory
from questions.models import AnswerOption, Category, ChoiceQuestion, NumericQuestion


class GameStageTests(TestCase):
    def setUp(self):
        self.users = [
            User.objects.create_user(
                username=f'stage_player_{index}',
                email=f'stage_player_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        self.game = Game.objects.create(created_by=self.users[0], status=Game.WAITING)
        self.players = [
            GamePlayer.objects.create(game=self.game, user=user, player_order=index + 1, color=color)
            for index, (user, color) in enumerate(zip(self.users, (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN)))
        ]
        initialize_game(self.game)
        self.category = Category.objects.create(name='Stage questions')
        self.now = datetime(2026, 4, 1, 10, 0, tzinfo=datetime_timezone.utc)
        self.capitals = {
            capital.player_id: capital
            for capital in Capital.objects.filter(territory__game=self.game).select_related('territory')
        }

    def add_choice_questions(self, count):
        questions = []
        for index in range(count):
            question = ChoiceQuestion.objects.create(category=self.category, text=f'Stage choice {index + 1}?')
            options = [
                AnswerOption.objects.create(
                    question=question,
                    text=f'Stage option {index + 1}.{position + 1}',
                    is_correct=(position == 0),
                )
                for position in range(4)
            ]
            questions.append((question, options))
        return questions

    def add_numeric_question(self):
        return NumericQuestion.objects.create(category=self.category, text='Last territory estimate?', correct_answer=0)

    def fill_board(self, target_left_free=None):
        free = list(Territory.objects.filter(game=self.game, owner__isnull=True).order_by('slug'))
        if target_left_free is not None:
            self.assertIn(target_left_free.pk, {territory.pk for territory in free})
        for index, territory in enumerate(free):
            if target_left_free is not None and territory.pk == target_left_free.pk:
                continue
            Territory.objects.filter(pk=territory.pk).update(owner_id=self.players[index % 3].pk)

    def fill_full_board(self):
        self.fill_board()
        self.assertFalse(Territory.objects.filter(game=self.game, owner__isnull=True).exists())

    def keep_roster_order(self):
        class KeepPlayerOrder:
            @staticmethod
            def shuffle(players):
                return None

        return patch('games.stages.random.SystemRandom', return_value=KeepPlayerOrder())

    def target_for(self, attacker):
        enemy_ids = [player.pk for player in self.players if player.pk != attacker.pk]
        return Territory.objects.filter(game=self.game, owner_id__in=enemy_ids).filter(
            neighbors__owner_id=attacker.pk,
        ).distinct().order_by('slug').first()

    def test_last_capture_opens_attacks_and_city_rounds_are_then_refused(self):
        attacker = self.players[0]
        capital_territory = self.capitals[attacker.pk].territory
        final_free = capital_territory.neighbors.exclude(
            pk__in=Capital.objects.filter(territory__game=self.game).values_list('territory_id', flat=True)
        ).first()
        self.assertIsNotNone(final_free)
        self.fill_board(target_left_free=final_free)
        self.add_choice_questions(2)
        city_numeric = self.add_numeric_question()
        self.add_numeric_question()

        progress = get_game_progress(self.game)
        self.assertEqual(progress.phase, 'conquest')
        self.assertEqual(progress.waiting_for, 'free_territories')
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, attacker, final_free)
        self.assertEqual(caught.exception.reason, 'map_not_full')
        with self.assertRaises(GameStageOperationError) as caught:
            create_next_stage(self.game)
        self.assertEqual(caught.exception.reason, 'territories_remain')

        with patch('games.rounds._choose_question', return_value=city_numeric):
            city_round = create_round(self.game)
        self.assertEqual(city_round.number, 1)
        with patch('games.rounds.timezone.now', return_value=self.now):
            question = start_round(city_round)
        for player, value in zip(self.players, (0, 3, 5)):
            with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=1)):
                submit_answer(question, player, value)
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=2)):
            advance_round(city_round)
        self.assertEqual(city_round.capture_rights.filter(status='pending').count(), 1)
        with self.assertRaises(GameStageOperationError) as caught:
            create_next_stage(self.game)
        self.assertEqual(caught.exception.reason, 'territories_remain')

        choose_territory(self.game, attacker, final_free)
        self.assertFalse(Territory.objects.filter(game=self.game, owner__isnull=True).exists())
        progress = get_game_progress(self.game)
        self.assertEqual((progress.phase, progress.stage_number, progress.position), ('attacks', 1, 1))
        self.assertIsNone(progress.next_attacker)
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'territories_exhausted')

        with self.keep_roster_order():
            stage = create_next_stage(self.game)
        self.assertEqual(stage.number, 1)
        progress = get_game_progress(self.game)
        self.assertEqual(progress.next_attacker.pk, attacker.pk)
        self.assertEqual(progress.turn.position, 1)

        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'attacks_started')
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, attacker, Territory.objects.filter(game=self.game, owner=attacker).first())
        self.assertEqual(caught.exception.reason, 'own_territory')
        progress_after_refusal = get_game_progress(self.game)
        self.assertEqual((progress_after_refusal.stage_number, progress_after_refusal.position), (1, 1))
        self.assertEqual(progress_after_refusal.next_attacker.pk, attacker.pk)

        enemy_capital = self.capitals[self.players[1].pk].territory
        adjacent_non_capital = enemy_capital.neighbors.exclude(
            pk__in=Capital.objects.filter(territory__game=self.game).values_list('territory_id', flat=True)
        ).first()
        self.assertIsNotNone(adjacent_non_capital)
        Territory.objects.filter(pk=adjacent_non_capital.pk).update(owner_id=attacker.pk)
        battle = create_battle(self.game, attacker, enemy_capital)
        repeated = create_battle(self.game, attacker, enemy_capital)
        self.assertEqual(repeated.pk, battle.pk)
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.players[1], enemy_capital)
        self.assertEqual(caught.exception.reason, 'wrong_attacker')
        with self.assertRaises(BattleOperationError) as caught:
            other_target = Territory.objects.filter(game=self.game, owner=attacker).first()
            create_battle(self.game, attacker, other_target)
        self.assertEqual(caught.exception.reason, 'position_already_started')
        self.assertEqual(Round.objects.filter(game=self.game, stage_turn=progress.turn).count(), 1)

        battle_start = self.now + timedelta(minutes=1)
        with patch('games.rounds.timezone.now', return_value=battle_start):
            choice_step = start_round(battle)
        correct_option = choice_step.options.get(is_correct_snapshot=True).source_option_id
        for participant in (attacker, battle.defender):
            with patch('games.rounds.timezone.now', return_value=battle_start + timedelta(seconds=1)):
                submit_choice_answer(choice_step, participant, correct_option)
        activation = battle_start + timedelta(seconds=11)
        with patch('games.rounds.timezone.now', side_effect=(battle_start + timedelta(seconds=2), activation)):
            advance_round(battle)
        inner_numeric = battle.current_question
        during_tie_break = get_game_progress(Game.objects.get(pk=self.game.pk))
        self.assertEqual((during_tie_break.stage_number, during_tie_break.position), (1, 1))
        self.assertEqual(during_tie_break.round.pk, battle.pk)
        self.assertEqual(inner_numeric.sequence, 2)
        with patch('games.rounds.timezone.now', return_value=activation + timedelta(seconds=1)):
            submit_answer(inner_numeric, attacker, 0)
        with patch('games.rounds.timezone.now', return_value=activation + timedelta(seconds=2)):
            submit_answer(inner_numeric, battle.defender, 4)
        with patch('games.rounds.timezone.now', return_value=activation + timedelta(seconds=3)):
            advance_round(battle)
        self.assertEqual(battle.number, 2)
        reloaded_progress = get_game_progress(Game.objects.get(pk=self.game.pk))
        self.assertEqual(reloaded_progress.stage_number, 1)
        self.assertEqual(reloaded_progress.position, 2)
        self.assertEqual(reloaded_progress.next_attacker.pk, self.players[1].pk)
        self.assertEqual(list(stage.turns.values_list('attacker_id', flat=True)), [player.pk for player in self.players])
        self.assertEqual(city_numeric.pk, city_round.numeric_question_id)

    def test_missing_question_keeps_same_position_and_attacker_for_retry(self):
        self.fill_full_board()
        with self.keep_roster_order():
            create_next_stage(self.game)
        attacker = self.players[0]
        target = self.target_for(attacker)
        self.assertIsNotNone(target)
        before = get_game_progress(self.game)
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, attacker, target)
        self.assertEqual(caught.exception.reason, 'no_question_available')
        after = get_game_progress(self.game)
        self.assertEqual((after.stage_number, after.position, after.next_attacker.pk), (
            before.stage_number, before.position, before.next_attacker.pk,
        ))
        self.assertEqual(self.game.rounds.count(), 0)
        self.add_choice_questions(1)
        retry = create_battle(self.game, attacker, target)
        self.assertEqual(retry.attacker_id, attacker.pk)
        self.assertEqual(retry.stage_turn.position, 1)

    def test_completed_no_winner_uses_position_and_plan_reloads_without_redrawing(self):
        self.fill_full_board()
        self.add_choice_questions(1)
        with self.keep_roster_order():
            stage = create_next_stage(self.game)
        attacker = self.players[0]
        defender = self.players[1]
        target = self.target_for(attacker)
        round_obj = create_battle(self.game, attacker, target)
        with patch('games.rounds.timezone.now', return_value=self.now):
            question = start_round(round_obj)
        wrong = question.options.filter(is_correct_snapshot=False).first().source_option_id
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=1)):
            submit_choice_answer(question, attacker, wrong)
        with patch('games.rounds.timezone.now', return_value=question.deadline_at):
            result = advance_round(round_obj)
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertIsNone(result.winner_id)
        self.assertEqual(result.completion_reason, Round.REASON_NO_WINNER_BANK_EXHAUSTED)
        self.assertEqual(stage.turns.get(position=1).status, GameStageTurn.COMPLETED)
        progress = get_game_progress(Game.objects.get(pk=self.game.pk))
        self.assertEqual((progress.stage_number, progress.position, progress.next_attacker.pk), (1, 2, self.players[1].pk))
        self.assertEqual(list(stage.turns.order_by('position').values_list('attacker_id', flat=True)), [p.pk for p in self.players])

    def test_conflicting_round_link_is_refused_as_inconsistent_state(self):
        self.fill_full_board()
        self.add_choice_questions(1)
        with self.keep_roster_order():
            create_next_stage(self.game)
        attacker = self.players[0]
        round_obj = create_battle(self.game, attacker, self.target_for(attacker))
        Round.objects.filter(pk=round_obj.pk).update(attacker_id=self.players[2].pk)
        with self.assertRaises(GameStageOperationError) as caught:
            get_game_progress(self.game)
        self.assertEqual(caught.exception.reason, 'inconsistent_state')

    def test_full_execution_has_six_saved_permutations_and_exactly_eighteen_attacks(self):
        self.fill_full_board()
        self.add_choice_questions(18)
        historical = Round.objects.create(
            game=self.game,
            number=1,
            status=Round.PENDING,
            round_type=Round.LEGACY_QUIZ,
            question_type=Round.NUMERIC,
        )
        Round.objects.filter(pk=historical.pk).update(status=Round.COMPLETED)
        attack_index = 0
        for stage_number in range(1, 7):
            stage = create_next_stage(self.game)
            self.assertEqual(stage.number, stage_number)
            self.assertEqual(stage.turns.count(), 3)
            self.assertEqual(Round.objects.filter(stage_turn__stage=stage).count(), 0)
            if stage_number == 1:
                self.assertEqual(get_game_progress(self.game).position, 1)
                self.assertEqual(Round.objects.filter(stage_turn__stage__game=self.game).count(), 0)
            for position in range(1, 4):
                progress = get_game_progress(Game.objects.get(pk=self.game.pk))
                self.assertEqual((progress.stage_number, progress.position), (stage_number, position))
                attacker = progress.next_attacker
                target = self.target_for(attacker)
                self.assertIsNotNone(target, f'No legal target for player {attacker.pk} at stage {stage_number}, position {position}.')
                round_obj = create_battle(self.game, attacker, target)
                self.assertEqual(round_obj.number, attack_index + 2)
                current = self.now + timedelta(minutes=attack_index)
                with patch('games.rounds.timezone.now', return_value=current):
                    question = start_round(round_obj)
                correct = question.options.get(is_correct_snapshot=True).source_option_id
                wrong = question.options.filter(is_correct_snapshot=False).first().source_option_id
                with patch('games.rounds.timezone.now', return_value=current + timedelta(seconds=1)):
                    submit_choice_answer(question, attacker, correct)
                with patch('games.rounds.timezone.now', return_value=current + timedelta(seconds=2)):
                    submit_choice_answer(question, round_obj.defender, wrong)
                with patch('games.rounds.timezone.now', return_value=current + timedelta(seconds=3)):
                    advance_round(round_obj)
                round_obj.refresh_from_db()
                self.assertEqual(round_obj.status, Round.COMPLETED)
                self.assertEqual(round_obj.stage_turn.status, GameStageTurn.COMPLETED)
                attack_index += 1

        self.assertEqual(attack_index, 18)
        self.assertEqual(GameStage.objects.filter(game=self.game).count(), 6)
        self.assertEqual(GameStageTurn.objects.filter(stage__game=self.game, status=GameStageTurn.COMPLETED).count(), 18)
        for stage in GameStage.objects.filter(game=self.game):
            self.assertEqual(stage.turns.values('attacker_id').distinct().count(), 3)
        for player in self.players:
            self.assertEqual(player.stage_attacks.filter(status=GameStageTurn.COMPLETED).count(), 6)
        self.assertEqual(get_game_progress(self.game).phase, 'expected_final')
        self.assertEqual(Round.objects.filter(game=self.game, stage_turn__isnull=False).count(), 18)
        initial_steps = RoundQuestion.objects.filter(round__game=self.game, sequence=1)
        self.assertEqual(initial_steps.count(), 18)
        self.assertEqual(initial_steps.values('choice_question_id').distinct().count(), 18)
        with self.assertRaises(GameStageOperationError) as caught:
            create_next_stage(self.game)
        self.assertEqual(caught.exception.reason, 'stages_complete')
        with self.assertRaises(BattleOperationError) as caught:
            create_battle(self.game, self.players[0], self.target_for(self.players[0]))
        self.assertEqual(caught.exception.reason, 'stage_not_started')
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'attacks_started')


class ConcurrentGameStageTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        users = [
            User.objects.create_user(
                username=f'concurrent_stage_{index}',
                email=f'concurrent_stage_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        self.game = Game.objects.create(created_by=users[0], status=Game.WAITING)
        self.players = [
            GamePlayer.objects.create(game=self.game, user=user, player_order=index + 1, color=color)
            for index, (user, color) in enumerate(zip(users, (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN)))
        ]
        initialize_game(self.game)
        Territory.objects.filter(game=self.game, owner__isnull=True).update(owner_id=self.players[0].pk)
        self.barrier = Barrier(2)

    def test_simultaneous_stage_creation_keeps_one_permutation(self):
        def create_once():
            close_old_connections()
            self.barrier.wait()
            try:
                return create_next_stage(self.game.pk).pk
            except GameStageOperationError as exc:
                return exc.reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: create_once(), range(2)))
        self.assertTrue(any(isinstance(result, int) for result in results))
        self.assertEqual(GameStage.objects.filter(game=self.game).count(), 1)
        stage = GameStage.objects.get(game=self.game, number=1)
        self.assertEqual(stage.turns.count(), 3)
        self.assertEqual(set(stage.turns.values_list('attacker_id', flat=True)), {player.pk for player in self.players})
