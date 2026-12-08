from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as datetime_timezone
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase

from accounts.models import User
from games.initialization import initialize_game
from games.models import (
    Capital,
    Game,
    GamePlayer,
    Round,
    RoundQuestion,
    Territory,
    TerritoryCaptureRight,
)
from games.rounds import RoundOperationError, advance_round, create_round, start_round, submit_answer
from games.territory_capture import (
    TerritoryCaptureError,
    VICTORY_BONUS,
    available_territories,
    choose_territory,
)
from questions.models import Category, NumericQuestion


class TerritoryCaptureTests(TestCase):
    def setUp(self):
        self.users = [
            User.objects.create_user(
                username=f'capture_player_{index}',
                email=f'capture_player_{index}@example.com',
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
        self.category = Category.objects.create(name='Territory capture')
        self.questions = [
            NumericQuestion.objects.create(
                category=self.category,
                text=f'Capture question {index + 1}?',
                correct_answer=0,
            )
            for index in range(12)
        ]
        self.now = datetime(2026, 2, 1, 10, 0, tzinfo=datetime_timezone.utc)

    def finish_round(self, values=(0, 1, 2)):
        round_obj = create_round(self.game.pk)
        question = round_obj.current_question
        with patch('games.rounds.timezone.now', return_value=self.now):
            start_round(round_obj.pk)
        question.refresh_from_db()
        for index, (player, value) in enumerate(zip(self.players, values)):
            with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=index + 1)):
                submit_answer(question.pk, player.pk, value)
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=5)):
            result = advance_round(round_obj.pk)
        result.refresh_from_db()
        return result

    def _right_for(self, round_obj, player):
        return round_obj.capture_rights.filter(player=player, status=TerritoryCaptureRight.PENDING).order_by('sequence').first()

    def _leave_free_territories(self, count):
        free = list(Territory.objects.filter(game=self.game, owner__isnull=True).order_by('slug'))
        self.assertGreaterEqual(len(free), count)
        for territory in free[count:]:
            Territory.objects.filter(pk=territory.pk).update(owner_id=self.players[2].pk)
        return free[:count]

    def test_round_result_grants_ordered_two_plus_one_rights_and_rewards_once(self):
        round_obj = self.finish_round()
        self.assertEqual(round_obj.winner_id, self.players[0].pk)
        self.assertEqual(round_obj.runner_up_id, self.players[1].pk)
        self.assertEqual(round_obj.free_territories_at_start, 9)
        self.assertEqual(round_obj.ranking_places_required, 2)
        self.assertEqual(round_obj.victory_points_awarded, VICTORY_BONUS)
        self.assertEqual((round_obj.winner_score_before, round_obj.winner_score_after), (0, VICTORY_BONUS))
        self.players[0].refresh_from_db()
        self.assertEqual(self.players[0].score, VICTORY_BONUS)
        rights = list(round_obj.capture_rights.order_by('sequence'))
        self.assertEqual([(right.player_id, right.place) for right in rights], [
            (self.players[0].pk, 1),
            (self.players[0].pk, 1),
            (self.players[1].pk, 2),
        ])
        self.assertTrue(all(right.status == TerritoryCaptureRight.PENDING for right in rights))

        with self.assertRaises(RoundOperationError) as caught:
            advance_round(round_obj.pk)
        self.assertEqual(caught.exception.reason, 'invalid_state')
        self.players[0].refresh_from_db()
        self.assertEqual(self.players[0].score, VICTORY_BONUS)
        self.assertEqual(round_obj.capture_rights.count(), 3)

    def test_choice_order_eligibility_recalculation_scoring_and_following_round(self):
        round_obj = self.finish_round()
        first_player = self.players[0]
        second_player = self.players[1]
        first_right = self._right_for(round_obj, first_player)
        legal_before = list(available_territories(self.game, first_player))
        legal_before_ids = {territory.pk for territory in legal_before}

        # Pick an adjacent territory that opens a new neighbor for the same player.
        first_target = None
        newly_eligible = set()
        for candidate in legal_before:
            new_neighbors = set(candidate.neighbors.filter(
                game=self.game,
                owner__isnull=True,
            ).exclude(pk__in=legal_before_ids).values_list('pk', flat=True))
            if new_neighbors:
                first_target = candidate
                newly_eligible = new_neighbors
                break
        self.assertIsNotNone(first_target, 'The map should allow a capture to open at least one new adjacent target.')

        with self.assertRaises(TerritoryCaptureError) as caught:
            choose_territory(self.game, second_player, first_target)
        self.assertEqual(caught.exception.reason, 'not_your_turn')
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'capture_rights_pending')

        unrelated = Territory.objects.filter(game=self.game, owner__isnull=True).exclude(pk__in=legal_before_ids).first()
        with self.assertRaises(TerritoryCaptureError) as caught:
            choose_territory(self.game, first_player, unrelated)
        self.assertEqual(caught.exception.reason, 'not_adjacent')
        self.assertEqual(first_right.status, TerritoryCaptureRight.PENDING)
        self.players[0].refresh_from_db()
        self.assertEqual(self.players[0].score, VICTORY_BONUS)

        used_first = choose_territory(self.game, first_player, first_target)
        self.assertEqual(used_first.status, TerritoryCaptureRight.USED)
        self.assertEqual(used_first.territory_score_before, 0)
        self.assertEqual(used_first.territory_score_after, 1)
        self.assertEqual(used_first.points_awarded, 1)
        self.assertEqual((used_first.player_score_before, used_first.player_score_after), (5, 6))
        first_target.refresh_from_db()
        self.players[0].refresh_from_db()
        self.assertEqual(first_target.owner_id, first_player.pk)
        self.assertEqual(first_target.score, 1)
        self.assertEqual(self.players[0].score, 6)
        self.assertTrue(newly_eligible <= set(available_territories(self.game, first_player).values_list('pk', flat=True)))

        with self.assertRaises(TerritoryCaptureError) as caught:
            choose_territory(self.game, first_player, first_target)
        self.assertEqual(caught.exception.reason, 'territory_not_free')
        second_right = self._right_for(round_obj, first_player)
        self.assertIsNotNone(second_right)
        self.assertEqual(second_right.sequence, 2)

        second_target = available_territories(self.game, first_player).exclude(pk=first_target.pk).first()
        with self.assertRaises(TerritoryCaptureError) as caught:
            choose_territory(self.game, second_player, second_target)
        self.assertEqual(caught.exception.reason, 'not_your_turn')
        choose_territory(self.game, first_player, second_target)

        third_target = available_territories(self.game, second_player).first()
        choose_territory(self.game, second_player, third_target)
        self.players[0].refresh_from_db()
        self.players[1].refresh_from_db()
        self.assertEqual(self.players[0].score, 7)
        self.assertEqual(self.players[1].score, 1)
        self.assertEqual(round_obj.capture_rights.filter(status=TerritoryCaptureRight.USED).count(), 3)
        with self.assertRaises(TerritoryCaptureError) as caught:
            available_territories(self.game, first_player)
        self.assertEqual(caught.exception.reason, 'no_capture_right')

        next_round = create_round(self.game)
        self.assertEqual(next_round.number, round_obj.number + 1)
        self.assertEqual(next_round.free_territories_at_start, 6)

    def test_last_two_territories_only_require_first_place_and_grant_two_rights(self):
        self._leave_free_territories(2)
        round_obj = create_round(self.game)
        question = round_obj.current_question
        self.assertEqual(round_obj.free_territories_at_start, 2)
        self.assertEqual(round_obj.ranking_places_required, 1)
        self.assertEqual(question.target_place_end, 1)
        with patch('games.rounds.timezone.now', return_value=self.now):
            start_round(round_obj)
        question.refresh_from_db()
        for index, (player, value) in enumerate(zip(self.players, (0, -1, 1))):
            with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=index + 1)):
                submit_answer(question, player, value)
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=5)):
            result = advance_round(round_obj)
        result.refresh_from_db()
        self.assertEqual(result.status, Round.COMPLETED)
        self.assertEqual(result.winner_id, self.players[0].pk)
        self.assertIsNone(result.runner_up_id)
        self.assertEqual(result.questions.count(), 1)
        self.assertEqual(list(result.capture_rights.values_list('player_id', flat=True)), [self.players[0].pk, self.players[0].pk])

    def test_last_single_territory_grants_one_choice_and_full_map_refuses_next_round(self):
        self._leave_free_territories(1)
        round_obj = self.finish_round()
        self.assertEqual(round_obj.free_territories_at_start, 1)
        self.assertEqual(round_obj.ranking_places_required, 1)
        self.assertEqual(round_obj.capture_rights.count(), 1)
        target = available_territories(self.game, self.players[0]).get()
        choose_territory(self.game, self.players[0], target)
        self.assertEqual(Territory.objects.filter(game=self.game, owner__isnull=True).count(), 0)

        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'territories_exhausted')
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.ACTIVE)

    def test_one_answer_winner_keeps_two_rights_and_unresolved_second_is_not_promoted(self):
        round_obj = create_round(self.game)
        question = round_obj.current_question
        with patch('games.rounds.timezone.now', return_value=self.now):
            start_round(round_obj)
        question.refresh_from_db()
        with patch('games.rounds.timezone.now', return_value=self.now + timedelta(seconds=1)):
            submit_answer(question, self.players[1], 0)
        with patch('games.rounds.timezone.now', return_value=question.deadline_at):
            result = advance_round(round_obj)
        result.refresh_from_db()
        self.assertEqual(result.winner_id, self.players[1].pk)
        self.assertIsNone(result.runner_up_id)
        self.assertEqual(result.completion_reason, Round.REASON_INSUFFICIENT_ANSWERS)
        self.assertEqual(result.capture_rights.count(), 2)
        self.assertEqual(set(result.capture_rights.values_list('player_id', flat=True)), {self.players[1].pk})
        with self.assertRaises(RoundOperationError) as caught:
            create_round(self.game)
        self.assertEqual(caught.exception.reason, 'capture_rights_pending')
        while (right := result.capture_rights.filter(status=TerritoryCaptureRight.PENDING).order_by('sequence').first()):
            target = available_territories(self.game, right.player).first()
            choose_territory(self.game, right.player, target)
        next_round = create_round(self.game)
        self.assertEqual(next_round.free_territories_at_start, 7)

    def test_no_winner_creates_no_award_or_rights_and_does_not_block_next_round(self):
        round_obj = create_round(self.game)
        with patch('games.rounds.timezone.now', return_value=self.now):
            start_round(round_obj)
        question = round_obj.current_question
        for sequence in (1, 2, 3):
            with patch('games.rounds.timezone.now', return_value=question.deadline_at):
                if sequence < 3:
                    with patch('games.rounds.timezone.now', side_effect=(question.deadline_at, question.deadline_at + timedelta(microseconds=1))):
                        advance_round(round_obj)
                else:
                    advance_round(round_obj)
            round_obj.refresh_from_db()
            if sequence < 3:
                question = round_obj.current_question

        round_obj.refresh_from_db()
        self.assertEqual(round_obj.status, Round.COMPLETED)
        self.assertIsNone(round_obj.winner_id)
        self.assertEqual(round_obj.victory_points_awarded, 0)
        self.assertEqual(round_obj.capture_rights.count(), 0)
        self.assertEqual([player.score for player in self.players], [0, 0, 0])
        self.assertEqual(create_round(self.game).number, round_obj.number + 1)

    def test_nonadjacent_fallback_only_applies_when_no_free_neighbor_exists(self):
        round_obj = self.finish_round()
        player = self.players[0]
        capital_id = Capital.objects.get(player=player).territory_id
        target = Territory.objects.filter(game=self.game, owner__isnull=True).exclude(
            neighbors__pk=capital_id,
        ).first()
        self.assertIsNotNone(target)
        Territory.objects.filter(game=self.game, owner__isnull=True).exclude(pk=target.pk).update(
            owner_id=self.players[1].pk,
        )
        self.assertEqual(list(available_territories(self.game, player)), [target])
        choose_territory(self.game, player, target)
        target.refresh_from_db()
        self.assertEqual(target.owner_id, player.pk)
        self.assertEqual(round_obj.capture_rights.filter(status=TerritoryCaptureRight.USED).count(), 1)

    def test_foreign_player_and_foreign_territory_are_refused_without_spending_right(self):
        round_obj = self.finish_round()
        right = self._right_for(round_obj, self.players[0])
        other_user = User.objects.create_user(username='other_capture', email='other_capture@example.com', password='secret123')
        other_game = Game.objects.create(created_by=other_user, status=Game.WAITING)
        other_player = GamePlayer.objects.create(game=other_game, user=other_user, player_order=1, color=GamePlayer.RED)
        foreign_territory = Territory.objects.create(game=other_game, name='Foreign land', slug='foreign-land')
        with self.assertRaises(TerritoryCaptureError) as caught:
            choose_territory(self.game, other_player, available_territories(self.game, self.players[0]).first())
        self.assertEqual(caught.exception.reason, 'not_participant')
        with self.assertRaises(TerritoryCaptureError) as caught:
            choose_territory(self.game, self.players[0], foreign_territory)
        self.assertEqual(caught.exception.reason, 'foreign_territory')
        right.refresh_from_db()
        self.assertEqual(right.status, TerritoryCaptureRight.PENDING)
        self.players[0].refresh_from_db()
        self.assertEqual(self.players[0].score, VICTORY_BONUS)

    def test_failure_after_owner_change_rolls_back_owner_scores_and_right(self):
        round_obj = self.finish_round()
        player = self.players[0]
        right = self._right_for(round_obj, player)
        target = available_territories(self.game, player).first()
        with patch.object(GamePlayer, 'save', side_effect=RuntimeError('simulated score write failure')):
            with self.assertRaises(RuntimeError):
                choose_territory(self.game, player, target)

        target.refresh_from_db()
        right.refresh_from_db()
        player.refresh_from_db()
        self.assertIsNone(target.owner_id)
        self.assertEqual(target.score, 0)
        self.assertEqual(right.status, TerritoryCaptureRight.PENDING)
        self.assertEqual(player.score, VICTORY_BONUS)


class ConcurrentTerritoryCaptureTests(TransactionTestCase):
    reset_sequences = True

    def _create_game(self, free_count=9):
        users = [
            User.objects.create_user(
                username=f'capture_race_{free_count}_{index}',
                email=f'capture_race_{free_count}_{index}@example.com',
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
                score=0,
            )
            for index, (user, color) in enumerate(zip(
                users,
                (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
            ))
        ]
        initialize_game(game)
        free = list(Territory.objects.filter(game=game, owner__isnull=True).order_by('slug'))
        for territory in free[free_count:]:
            Territory.objects.filter(pk=territory.pk).update(owner_id=players[2].pk)
        category = Category.objects.create(name=f'Capture race {free_count}')
        for index in range(5):
            NumericQuestion.objects.create(category=category, text=f'Race question {index}?', correct_answer=0)
        round_obj = create_round(game)
        question = start_round(round_obj)
        for index, (player, value) in enumerate(zip(players, (0, 1, 2))):
            with patch('games.rounds.timezone.now', return_value=question.activated_at + timedelta(seconds=index + 1)):
                submit_answer(question, player, value)
        with patch('games.rounds.timezone.now', return_value=question.activated_at + timedelta(seconds=5)):
            advance_round(round_obj)
        round_obj.refresh_from_db()
        return game, players, round_obj

    def _race_choice(self, game, player, territory):
        barrier = Barrier(2)

        def attempt():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                choose_territory(game.pk, player.pk, territory.pk)
                return 'accepted'
            except TerritoryCaptureError as exc:
                return exc.reason
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(lambda _item: attempt(), (1, 2)))

    def test_simultaneous_claims_for_one_free_territory_have_one_winner(self):
        game, players, round_obj = self._create_game(free_count=9)
        target = available_territories(game, players[0]).first()
        outcomes = self._race_choice(game, players[0], target)

        self.assertEqual(outcomes.count('accepted'), 1, msg=f'Concurrent outcomes: {outcomes!r}')
        self.assertEqual(TerritoryCaptureRight.objects.filter(round=round_obj, territory=target, status='used').count(), 1)
        target.refresh_from_db()
        players[0].refresh_from_db()
        self.assertEqual(target.owner_id, players[0].pk)
        self.assertEqual(target.score, 1)
        self.assertEqual(players[0].score, VICTORY_BONUS + 1)

    def test_simultaneous_use_of_the_last_right_only_awards_once(self):
        game, players, round_obj = self._create_game(free_count=1)
        target = available_territories(game, players[0]).get()
        outcomes = self._race_choice(game, players[0], target)

        self.assertEqual(outcomes.count('accepted'), 1, msg=f'Concurrent outcomes: {outcomes!r}')
        self.assertEqual(round_obj.capture_rights.filter(status='used').count(), 1)
        target.refresh_from_db()
        players[0].refresh_from_db()
        self.assertEqual(target.owner_id, players[0].pk)
        self.assertEqual(target.score, 1)
        self.assertEqual(players[0].score, VICTORY_BONUS + 1)
