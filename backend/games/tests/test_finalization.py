from datetime import datetime, timezone as datetime_timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from accounts.models import User
from games.finalization import GameFinalizationError, finalize_game, get_final_result
from games.initialization import initialize_game
from games.battles import create_battle
from games.models import (
    Capital,
    Game,
    GameFinalization,
    GameFinalLeader,
    GameFinalStanding,
    GamePlayer,
    GameStage,
    GameStageTurn,
    Round,
    Territory,
    TerritoryCaptureRight,
)
from games.rounds import (
    RoundOperationError,
    advance_round,
    create_round,
    start_round,
    submit_answer,
    submit_choice_answer,
)
from games.stages import GameStageOperationError, create_next_stage, get_game_progress
from games.territory_capture import available_territories, choose_territory
from questions.models import AnswerOption, Category, ChoiceQuestion, NumericQuestion


class FinalizationFixture:
    """Fast persisted-plan fixture for finalization-specific rules."""

    def setUp(self):
        super().setUp()
        self.users = [
            User.objects.create_user(
                username=f'final_player_{index}',
                email=f'final_player_{index}@example.com',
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
            )
            for index, (user, color) in enumerate(zip(
                self.users,
                (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
            ))
        ]
        initialize_game(self.game)
        self.category = Category.objects.create(name='Finalization questions')
        self.fill_map()

    def fill_map(self):
        Territory.objects.filter(game=self.game, owner__isnull=True).update(owner_id=self.players[0].pk)

    def set_scores(self, scores):
        for player, score in zip(self.players, scores):
            GamePlayer.objects.filter(pk=player.pk).update(score=score)
            player.score = score

    def add_numeric_questions(self, count):
        return [
            NumericQuestion.objects.create(
                category=self.category,
                text=f'Final estimate {index} for {self.game.pk}?',
                correct_answer=100 + index,
            )
            for index in range(count)
        ]

    def build_complete_plan(self, stage_count=6, missing_last_position=False):
        """Create a coherent completed plan graph to isolate M10 behavior."""
        now = timezone.now()
        choice = ChoiceQuestion.objects.create(category=self.category, text=f'Completed battle for {self.game.pk}?')
        capital_by_player = {
            capital.player_id: capital
            for capital in Capital.objects.filter(territory__game=self.game).select_related('territory')
        }
        all_stages = []
        for number in range(1, stage_count + 1):
            stage = GameStage(
                game=self.game,
                number=number,
                status=GameStage.COMPLETED,
                completed_at=now,
            )
            all_stages.append(stage)
        GameStage.objects.bulk_create(all_stages)
        all_stages = list(GameStage.objects.filter(game=self.game).order_by('number'))
        turns = []
        for stage in all_stages:
            attackers = self.players if not (missing_last_position and stage.number == stage_count) else self.players[:2]
            for position, attacker in enumerate(attackers, start=1):
                turns.append(GameStageTurn(
                    stage=stage,
                    position=position,
                    attacker=attacker,
                    status=GameStageTurn.COMPLETED,
                    completed_at=now,
                ))
        GameStageTurn.objects.bulk_create(turns)
        turns = list(GameStageTurn.objects.filter(stage__game=self.game).select_related('stage', 'attacker').order_by('stage__number', 'position'))
        rounds = []
        for index, turn in enumerate(turns, start=1):
            attacker_index = self.players.index(turn.attacker)
            defender = self.players[(attacker_index + 1) % 3]
            rounds.append(Round(
                game=self.game,
                number=index,
                status=Round.COMPLETED,
                round_type=Round.BATTLE,
                question_type=Round.CHOICE,
                choice_question=choice,
                attacker=turn.attacker,
                defender=defender,
                target_territory=capital_by_player[defender.pk].territory,
                stage_turn=turn,
                completed_at=now,
                finished_at=now,
                completion_reason=Round.REASON_NO_WINNER_QUESTION_LIMIT,
            ))
        Round.objects.bulk_create(rounds)

    def make_ready(self, scores=(0, 0, 0)):
        self.fill_map()
        self.build_complete_plan()
        self.set_scores(scores)


class GameFinalizationTests(FinalizationFixture, TestCase):
    def test_not_ready_and_unlinked_rounds_do_not_finalize(self):
        with self.assertRaises(GameFinalizationError) as caught:
            finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'not_ready')
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())

        choice = ChoiceQuestion.objects.create(category=self.category, text='Unlinked round?')
        Round.objects.bulk_create([
            Round(
                game=self.game,
                number=index,
                status=Round.COMPLETED,
                round_type=Round.LEGACY_QUIZ,
                question_type=Round.CHOICE,
                choice_question=choice,
            )
            for index in range(1, 19)
        ])
        with self.assertRaises(GameFinalizationError) as caught:
            finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'not_ready')
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())

    def test_missing_position_blocks_finalization(self):
        self.build_complete_plan(missing_last_position=True)
        with self.assertRaises(GameFinalizationError) as caught:
            finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'invalid_plan')
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())

    def test_unfinished_round_blocks_finalization(self):
        self.make_ready((10, 5, 1))
        Round.objects.create(
            game=self.game,
            number=19,
            status=Round.PENDING,
            round_type=Round.LEGACY_QUIZ,
            question_type=Round.NUMERIC,
        )
        with self.assertRaises(GameFinalizationError) as caught:
            finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'invalid_plan')
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())

    def test_free_territory_blocks_finalization(self):
        self.make_ready((10, 5, 1))
        territory = self.game.territories.first()
        Territory.objects.filter(pk=territory.pk).update(owner_id=None)
        with self.assertRaises(GameFinalizationError) as caught:
            finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'invalid_plan')
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())

    def test_unresolved_capture_right_blocks_finalization(self):
        self.make_ready()
        capture_round = Round(
            game=self.game,
            number=19,
            status=Round.COMPLETED,
            round_type=Round.CITY_CAPTURE,
            question_type=Round.NUMERIC,
            completed_at=timezone.now(),
        )
        Round.objects.bulk_create([capture_round])
        TerritoryCaptureRight.objects.bulk_create([TerritoryCaptureRight(
            round_id=capture_round.pk,
            game=self.game,
            player=self.players[0],
            sequence=1,
            place=1,
            status=TerritoryCaptureRight.PENDING,
        )])
        with self.assertRaises(GameFinalizationError) as caught:
            finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'invalid_plan')
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())

    def test_unique_leader_completes_without_bonus_and_preserves_lower_tie(self):
        self.make_ready((30, 20, 20))
        self.assertEqual(get_final_result(self.game)['state'], 'expected_final')
        result = finalize_game(self.game)
        self.assertEqual(result['state'], GameFinalization.COMPLETED_WINNER)
        self.assertEqual(result['winner_id'], self.players[0].pk)
        self.assertIsNone(result['bonus_round_id'])
        self.assertEqual([row['place'] for row in result['standings']], [1, 2, 2])
        self.assertEqual(GameFinalStanding.objects.filter(finalization__game=self.game).count(), 3)
        self.assertEqual(GameFinalLeader.objects.filter(finalization__game=self.game).count(), 1)
        self.assertEqual(get_final_result(self.game.pk), result)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.COMPLETED)

        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'game_not_active')
        self.players[0].refresh_from_db()
        self.players[0].score += 1
        with self.assertRaises(ValidationError):
            self.players[0].save(update_fields=('score',))

    def test_two_leader_bonus_awards_five_and_reloads_same_result(self):
        self.make_ready((25, 25, 2))
        self.add_numeric_questions(1)
        territory_owners_before = list(self.game.territories.order_by('pk').values_list('pk', 'owner_id', 'score'))
        pending = finalize_game(self.game)
        self.assertEqual(pending['state'], GameFinalization.BONUS_PENDING)
        self.assertEqual(get_game_progress(self.game).phase, 'expected_final')
        self.assertEqual(len(pending['standings']), 3)
        self.assertEqual([row['score'] for row in pending['standings']], [25, 25, 2])
        self.assertEqual({leader['player_id'] for leader in pending['leaders']}, {self.players[0].pk, self.players[1].pk})
        bonus = Round.objects.get(pk=pending['bonus_round_id'])
        question = bonus.questions.get(sequence=1)
        self.assertEqual(bonus.number, 19)
        self.assertEqual(question.question_type, Round.NUMERIC)
        self.assertEqual(set(question.participants.values_list('pk', flat=True)), {self.players[0].pk, self.players[1].pk})
        self.players[0].score += 1
        with self.assertRaises(ValidationError):
            self.players[0].save(update_fields=('score',))

        again = finalize_game(self.game)
        self.assertEqual(again['bonus_round_id'], bonus.pk)
        self.assertEqual(bonus.numeric_question_id, Round.objects.get(pk=bonus.pk).numeric_question_id)

        fixed_now = datetime(2026, 12, 1, 12, 0, tzinfo=datetime_timezone.utc)
        with patch('games.rounds.timezone.now', return_value=fixed_now):
            active_question = start_round(bonus)
            with self.assertRaises(RoundOperationError) as caught:
                submit_answer(active_question.pk, self.players[2].pk, 100)
            self.assertEqual(caught.exception.reason, 'not_participant')
            submit_answer(active_question.pk, self.players[0].pk, active_question.correct_answer_snapshot)
            submit_answer(active_question.pk, self.players[1].pk, active_question.correct_answer_snapshot + 20)
            settled = advance_round(bonus)
        self.assertEqual(settled.status, Round.COMPLETED)
        self.assertEqual(settled.winner_id, self.players[0].pk)
        self.assertEqual(settled.victory_points_awarded, 5)
        self.players[0].refresh_from_db()
        self.assertEqual(self.players[0].score, 30)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.COMPLETED)
        final = get_final_result(self.game.pk)
        self.assertEqual(final['state'], GameFinalization.COMPLETED_WINNER)
        self.assertEqual(final['reason'], GameFinalization.REASON_BONUS_WINNER)
        self.assertEqual(final['winner_id'], self.players[0].pk)
        self.assertEqual(final, get_final_result(self.game.pk))
        self.assertEqual(list(self.game.territories.order_by('pk').values_list('pk', 'owner_id', 'score')), territory_owners_before)
        with self.assertRaises(RoundOperationError) as caught:
            submit_answer(question.pk, self.players[1].pk, question.correct_answer_snapshot)
        self.assertEqual(caught.exception.reason, 'game_not_active')

    def test_three_leader_bonus_question_limit_completes_as_persisted_tie(self):
        self.make_ready((15, 15, 15))
        self.add_numeric_questions(3)
        pending = finalize_game(self.game)
        bonus = Round.objects.get(pk=pending['bonus_round_id'])
        self.assertEqual(bonus.questions.get(sequence=1).participants.count(), 3)
        fixed_now = datetime(2026, 12, 1, 13, 0, tzinfo=datetime_timezone.utc)

        with patch('games.rounds.timezone.now', return_value=fixed_now):
            question = start_round(bonus)
            for player in self.players:
                submit_answer(question.pk, player.pk, question.correct_answer_snapshot + 1)
            advance_round(bonus)
            question = bonus.current_question
            self.assertEqual(question.sequence, 2)
            for player in self.players:
                submit_answer(question.pk, player.pk, question.correct_answer_snapshot + 1)
            advance_round(bonus)
            question = bonus.current_question
            self.assertEqual(question.sequence, 3)
            for player in self.players:
                submit_answer(question.pk, player.pk, question.correct_answer_snapshot + 1)
            settled = advance_round(bonus)

        self.assertEqual(settled.status, Round.COMPLETED)
        self.assertIsNone(settled.winner_id)
        self.assertEqual(settled.completion_reason, Round.REASON_NO_WINNER_QUESTION_LIMIT)
        final = get_final_result(self.game.pk)
        self.assertEqual(final['state'], GameFinalization.COMPLETED_TIE)
        self.assertEqual(final['reason'], GameFinalization.REASON_BONUS_QUESTION_LIMIT)
        self.assertEqual({leader['player_id'] for leader in final['leaders']}, {p.pk for p in self.players})
        self.assertEqual([row['place'] for row in final['standings']], [1, 1, 1])
        self.assertTrue(all(row['score'] == 15 for row in final['standings']))

    def test_two_leader_bonus_bank_exhaustion_preserves_original_tie(self):
        self.make_ready((11, 11, 4))
        self.add_numeric_questions(1)
        pending = finalize_game(self.game)
        bonus = Round.objects.get(pk=pending['bonus_round_id'])
        fixed_now = datetime(2026, 12, 1, 14, 0, tzinfo=datetime_timezone.utc)
        with patch('games.rounds.timezone.now', return_value=fixed_now):
            question = start_round(bonus)
            submit_answer(question.pk, self.players[0].pk, question.correct_answer_snapshot + 1)
            submit_answer(question.pk, self.players[1].pk, question.correct_answer_snapshot + 1)
            settled = advance_round(bonus)
        self.assertEqual(settled.completion_reason, Round.REASON_NO_WINNER_BANK_EXHAUSTED)
        final = get_final_result(self.game.pk)
        self.assertEqual(final['state'], GameFinalization.COMPLETED_TIE)
        self.assertEqual(final['reason'], GameFinalization.REASON_BONUS_BANK_EXHAUSTED)
        self.assertEqual({leader['player_id'] for leader in final['leaders']}, {self.players[0].pk, self.players[1].pk})
        self.assertEqual([row['score'] for row in final['standings']], [11, 11, 4])

    def test_no_initial_numeric_source_leaves_finalization_and_rounds_untouched(self):
        self.make_ready((9, 9, 1))
        counts = (Round.objects.filter(game=self.game).count(), GameFinalization.objects.count())
        with patch('games.rounds._choose_question', return_value=None):
            with self.assertRaises(GameFinalizationError) as caught:
                finalize_game(self.game)
        self.assertEqual(caught.exception.reason, 'no_question_available')
        self.assertEqual((Round.objects.filter(game=self.game).count(), GameFinalization.objects.count()), counts)
        self.assertEqual(get_final_result(self.game)['state'], 'expected_final')
        with self.assertRaises(GameStageOperationError) as caught:
            create_next_stage(self.game)
        self.assertEqual(caught.exception.reason, 'stages_complete')
        self.add_numeric_questions(1)
        retry = finalize_game(self.game)
        self.assertEqual(retry['state'], GameFinalization.BONUS_PENDING)
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'attacks_started')

    def test_bonus_creation_rolls_back_if_initial_question_snapshot_fails(self):
        self.make_ready((7, 7, 2))
        self.add_numeric_questions(1)
        before_rounds = Round.objects.filter(game=self.game).count()
        with patch('games.rounds._create_round_question', side_effect=RuntimeError('simulated snapshot failure')):
            with self.assertRaises(RuntimeError):
                finalize_game(self.game)
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())
        self.assertEqual(Round.objects.filter(game=self.game).count(), before_rounds)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.ACTIVE)

    def test_legacy_finished_game_without_finalization_data_remains_readable(self):
        legacy = Game.objects.create(created_by=self.users[0], status=Game.FINISHED)
        result = get_final_result(legacy)
        self.assertEqual(result['state'], 'legacy_completed')
        self.assertEqual(result['standings'], [])
        self.assertFalse(GameFinalization.objects.filter(game=legacy).exists())

    def test_finalization_creation_rolls_back_if_standings_fail(self):
        self.make_ready((20, 10, 4))
        with patch('games.finalization._save_standings', side_effect=RuntimeError('simulated standings failure')):
            with self.assertRaises(RuntimeError):
                finalize_game(self.game)
        self.assertFalse(GameFinalization.objects.filter(game=self.game).exists())
        self.assertEqual(self.game.rounds.count(), 18)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.ACTIVE)

    def test_bonus_settlement_rolls_back_score_and_game_status_together(self):
        self.make_ready((20, 20, 1))
        self.add_numeric_questions(1)
        pending = finalize_game(self.game)
        bonus = Round.objects.get(pk=pending['bonus_round_id'])
        fixed_now = datetime(2026, 12, 1, 15, 0, tzinfo=datetime_timezone.utc)
        with patch('games.rounds.timezone.now', return_value=fixed_now):
            question = start_round(bonus)
            submit_answer(question.pk, self.players[0].pk, question.correct_answer_snapshot)
            submit_answer(question.pk, self.players[1].pk, question.correct_answer_snapshot + 5)
            with patch('games.finalization._save_standings', side_effect=RuntimeError('simulated standings failure')):
                with self.assertRaises(RuntimeError):
                    advance_round(bonus)
        self.game.refresh_from_db()
        self.players[0].refresh_from_db()
        bonus.refresh_from_db()
        finalization = GameFinalization.objects.get(game=self.game)
        self.assertEqual(self.game.status, Game.ACTIVE)
        self.assertEqual(self.players[0].score, 20)
        self.assertEqual(bonus.status, Round.ACTIVE)
        self.assertEqual(finalization.status, GameFinalization.BONUS_PENDING)
        self.assertFalse(finalization.standings.exists())


class FinalizationWorkflowTests(TestCase):
    """A real initialization, conquest, 18 battle, and terminal-result trace."""

    def setUp(self):
        self.users = [
            User.objects.create_user(
                username=f'workflow_player_{index}',
                email=f'workflow_player_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        self.game = Game.objects.create(created_by=self.users[0], status=Game.WAITING)
        self.players = [
            GamePlayer.objects.create(game=self.game, user=user, player_order=index + 1, color=color)
            for index, (user, color) in enumerate(zip(
                self.users,
                (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
            ))
        ]
        initialize_game(self.game)
        self.category = Category.objects.create(name='Finalization workflow')

    def add_bank(self):
        for index in range(19):
            NumericQuestion.objects.create(
                category=self.category,
                text=f'Conquest estimate {index} for {self.game.pk}?',
                correct_answer=100,
            )
        self.choice_bank = []
        for index in range(18):
            question = ChoiceQuestion.objects.create(
                category=self.category,
                text=f'Battle decision {index} for {self.game.pk}?',
            )
            options = [
                AnswerOption.objects.create(
                    question=question,
                    text=f'Battle option {index}.{position}',
                    is_correct=(position == 0),
                )
                for position in range(4)
            ]
            self.choice_bank.append((question, options))

    def finish_conquest(self):
        self.add_bank()
        free_count = Territory.objects.filter(game=self.game, owner__isnull=True).count()
        capture_round_count = (free_count + 2) // 3
        for _ in range(capture_round_count):
            city_round = create_round(self.game)
            question = start_round(city_round)
            for player, answer in zip(self.players, (100, 101, 102)):
                submit_answer(question.pk, player.pk, answer)
            advance_round(city_round)
            for right in city_round.capture_rights.order_by('sequence'):
                options = available_territories(self.game, right.player)
                self.assertTrue(options.exists())
                choose_territory(self.game, right.player, options.first())
        self.assertFalse(Territory.objects.filter(game=self.game, owner__isnull=True).exists())
        self.assertFalse(TerritoryCaptureRight.objects.filter(game=self.game, status=TerritoryCaptureRight.PENDING).exists())

    def _target_for(self, attacker):
        owned = Territory.objects.filter(game=self.game, owner=attacker)
        return Territory.objects.filter(game=self.game, owner__isnull=False).exclude(owner=attacker).filter(
            neighbors__in=owned,
        ).distinct().order_by('slug').first()

    def finish_attacks(self):
        for _stage_number in range(1, GameStage.MAX_STAGES + 1):
            create_next_stage(self.game)
            for _position in range(3):
                progress = get_game_progress(self.game)
                attacker = progress.next_attacker
                target = self._target_for(attacker)
                self.assertIsNotNone(target)
                battle = create_battle(self.game, attacker, target)
                question = start_round(battle)
                snapshot_options = list(question.options.order_by('position'))
                correct = next(option for option in snapshot_options if option.is_correct_snapshot)
                incorrect = next(option for option in snapshot_options if not option.is_correct_snapshot)
                submit_choice_answer(question.pk, battle.defender_id, correct.source_option_id)
                submit_choice_answer(question.pk, attacker.pk, incorrect.source_option_id)
                advance_round(battle)

    def test_initialization_conquest_all_stages_and_final_result(self):
        expected_city_rounds = (Territory.objects.filter(game=self.game, owner__isnull=True).count() + 2) // 3
        fixed_now = datetime(2026, 12, 8, 12, 0, tzinfo=datetime_timezone.utc)
        with patch('django.utils.timezone.now', return_value=fixed_now):
            self.finish_conquest()
            self.finish_attacks()
            self.assertEqual(get_game_progress(self.game).phase, 'expected_final')
            before_scores = dict(self.game.players.values_list('pk', 'score'))
            result = finalize_game(self.game)
        self.assertEqual(result['state'], GameFinalization.COMPLETED_WINNER)
        self.assertEqual(len(result['standings']), 3)
        self.assertEqual(result['winner_id'], max(before_scores, key=before_scores.get))
        self.assertEqual(self.game.rounds.count(), expected_city_rounds + 18)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.COMPLETED)


class FinalizationConcurrencyTests(FinalizationFixture, TransactionTestCase):
    reset_sequences = True

    def test_concurrent_finalize_and_bonus_settlement_are_idempotent(self):
        self.make_ready((20, 20, 1))
        self.add_numeric_questions(1)
        barrier = Barrier(2)

        def finalize_worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return finalize_game(self.game.pk)
            except GameFinalizationError as exc:
                return exc.reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _index: finalize_worker(), range(2)))
        self.assertEqual(GameFinalization.objects.filter(game=self.game).count(), 1)
        self.assertEqual(Round.objects.filter(game=self.game, round_type=Round.BONUS).count(), 1)
        bonus = Round.objects.get(game=self.game, round_type=Round.BONUS)
        self.assertTrue(all(outcome == 'concurrent_access' or outcome['bonus_round_id'] == bonus.pk for outcome in outcomes))

        question = start_round(bonus)
        submit_answer(question.pk, self.players[0].pk, question.correct_answer_snapshot)
        submit_answer(question.pk, self.players[1].pk, question.correct_answer_snapshot + 5)
        barrier = Barrier(2)

        def advance_worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return advance_round(bonus.pk)
            except RoundOperationError as exc:
                return exc.reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _index: advance_worker(), range(2)))
        self.game.refresh_from_db()
        self.players[0].refresh_from_db()
        self.assertEqual(self.game.status, Game.COMPLETED)
        self.assertEqual(self.players[0].score, 25)
        self.assertEqual(GameFinalStanding.objects.filter(finalization__game=self.game).count(), 3)
        self.assertEqual(Round.objects.filter(game=self.game, round_type=Round.BONUS).count(), 1)
        completed = Round.objects.get(pk=bonus.pk)
        self.assertEqual(completed.status, Round.COMPLETED)
        self.assertEqual(completed.winner_id, self.players[0].pk)
