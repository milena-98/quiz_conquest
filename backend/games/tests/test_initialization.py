from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.test import RequestFactory, TestCase, TransactionTestCase

from accounts.models import User
from games.admin import GameAdmin, GamePlayerAdmin
from games.initialization import GameInitializationError, initialize_game
from games.map_definition import MAP_EDGES, MAP_TERRITORIES
from games.models import Capital, Game, GamePlayer, Round, Territory
from games.territories import validate_game_map
from questions.models import Category, NumericQuestion


class GameInitializationTests(TestCase):
    def setUp(self):
        self.users = [
            User.objects.create_user(
                username=f'initializer_{index}',
                email=f'initializer_{index}@example.com',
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
                score=index,
            )
            for index, (user, color) in enumerate(zip(
                self.users,
                (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
            ))
        ]

    def create_round(self):
        category = Category.objects.create(name='Initialization')
        question = NumericQuestion.objects.create(
            category=category,
            text='What is 2 + 2?',
            correct_answer=4,
        )
        return Round.objects.create(
            game=self.game,
            number=1,
            status=Round.PENDING,
            question_type=Round.NUMERIC,
            numeric_question=question,
        )

    def assert_rolled_back(self, expected_players=3, expected_capitals=0):
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.WAITING)
        self.assertEqual(self.game.territories.count(), 0)
        self.assertEqual(Capital.objects.filter(player__game=self.game).count(), expected_capitals)
        self.assertEqual(self.game.players.count(), expected_players)

    def test_initialization_creates_a_complete_independent_game_state(self):
        round_obj = self.create_round()
        original_round = (round_obj.pk, round_obj.number, round_obj.status, round_obj.numeric_question_id)
        original_players = list(
            self.game.players.order_by('pk').values_list('pk', 'user_id', 'color', 'score', 'player_order')
        )
        other_user = User.objects.create_user(
            username='untouched_game_owner',
            email='untouched@example.com',
            password='secret123',
        )
        other_game = Game.objects.create(created_by=other_user, status=Game.WAITING)

        initialized_game = initialize_game(self.game)

        self.assertEqual(initialized_game.pk, self.game.pk)
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.ACTIVE)
        self.assertEqual(self.game.territories.count(), len(MAP_TERRITORIES))
        self.assertTrue(validate_game_map(self.game))

        territories = list(self.game.territories.order_by('slug'))
        self.assertEqual({(item.slug, item.name) for item in territories}, set(MAP_TERRITORIES))
        self.assertTrue(all(item.score == 0 for item in territories))
        self.assertEqual(sum(item.owner_id is not None for item in territories), 3)
        self.assertEqual(sum(item.owner_id is None for item in territories), len(MAP_TERRITORIES) - 3)

        capitals = list(Capital.objects.filter(player__game=self.game).select_related('player', 'territory'))
        self.assertEqual(len(capitals), 3)
        self.assertEqual({capital.player_id for capital in capitals}, {player.pk for player in self.players})
        self.assertEqual(len({capital.territory_id for capital in capitals}), 3)
        self.assertTrue(all(capital.health == 3 for capital in capitals))
        self.assertTrue(all(capital.territory.owner_id == capital.player_id for capital in capitals))
        for index, capital in enumerate(capitals):
            for other in capitals[index + 1:]:
                self.assertFalse(capital.territory.neighbors.filter(pk=other.territory_id).exists())

        self.assertEqual(
            list(self.game.players.order_by('pk').values_list('pk', 'user_id', 'color', 'score', 'player_order')),
            original_players,
        )
        round_obj.refresh_from_db()
        self.assertEqual((round_obj.pk, round_obj.number, round_obj.status, round_obj.numeric_question_id), original_round)
        self.assertEqual(other_game.status, Game.WAITING)
        self.assertEqual(other_game.territories.count(), 0)

    def test_successful_initialization_cannot_be_repeated(self):
        initialize_game(self.game)
        self.game.refresh_from_db()
        before = {
            'territories': set(self.game.territories.values_list('pk', flat=True)),
            'capitals': set(Capital.objects.filter(player__game=self.game).values_list('pk', flat=True)),
        }

        with self.assertRaises(GameInitializationError) as caught:
            initialize_game(self.game.pk)

        self.assertEqual(caught.exception.reason, 'game_not_waiting')
        self.assertEqual(set(self.game.territories.values_list('pk', flat=True)), before['territories'])
        self.assertEqual(set(Capital.objects.filter(player__game=self.game).values_list('pk', flat=True)), before['capitals'])
        with self.assertRaises(ValidationError):
            self.game.delete()

    def test_waiting_player_can_move_between_waiting_games(self):
        other_user = User.objects.create_user(
            username='waiting_target',
            email='waiting-target@example.com',
            password='secret123',
        )
        other_game = Game.objects.create(created_by=other_user, status=Game.WAITING)
        player = self.players[0]
        player.game = other_game
        player.save()
        player.refresh_from_db()
        self.assertEqual(player.game_id, other_game.pk)

    def test_invalid_player_count_refuses_without_changing_the_waiting_game(self):
        self.players[-1].delete()

        with self.assertRaises(GameInitializationError) as caught:
            initialize_game(self.game)

        self.assertEqual(caught.exception.reason, 'invalid_players')
        self.assert_rolled_back(expected_players=2)

    def test_extra_player_refuses_without_repairing_the_roster(self):
        extra_user = User.objects.create_user(
            username='fourth_player',
            email='fourth@example.com',
            password='secret123',
        )
        GamePlayer.objects.create(
            game=self.game,
            user=extra_user,
            player_order=4,
            color=GamePlayer.YELLOW,
        )

        with self.assertRaises(GameInitializationError) as caught:
            initialize_game(self.game)

        self.assertEqual(caught.exception.reason, 'invalid_players')
        self.assert_rolled_back(expected_players=4)
        self.assertEqual(self.game.players.count(), 4)

    def test_partial_territory_map_is_refused_and_left_untouched(self):
        slug, name = MAP_TERRITORIES[0]
        existing = Territory.objects.create(game=self.game, slug=slug, name=name)

        with self.assertRaises(GameInitializationError) as caught:
            initialize_game(self.game)

        self.assertEqual(caught.exception.reason, 'territories_already_exist')
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.WAITING)
        self.assertEqual(list(self.game.territories.values_list('pk', flat=True)), [existing.pk])
        self.assertEqual(Capital.objects.count(), 0)

    def test_capital_linked_to_a_game_player_refuses_initialization(self):
        other_user = User.objects.create_user(
            username='other_game_owner',
            email='other-game@example.com',
            password='secret123',
        )
        other_game = Game.objects.create(created_by=other_user, status=Game.WAITING)
        other_player = GamePlayer.objects.create(
            game=other_game,
            user=other_user,
            player_order=1,
            color=GamePlayer.YELLOW,
        )
        other_territory = Territory.objects.create(
            game=other_game,
            name='Остров',
            slug='ostrov',
            owner=other_player,
        )
        # Exercise the precondition against corrupted/internal data that bypassed model validation.
        Capital.objects.bulk_create([Capital(territory=other_territory, player=self.players[0])])

        with self.assertRaises(GameInitializationError) as caught:
            initialize_game(self.game)

        self.assertEqual(caught.exception.reason, 'capitals_already_exist')
        self.assert_rolled_back(expected_capitals=1)
        self.assertEqual(Capital.objects.count(), 1)

    def test_map_without_an_independent_triple_refuses_and_rolls_back(self):
        with patch('games.initialization._eligible_capital_triples', return_value=[]):
            with self.assertRaises(GameInitializationError) as caught:
                initialize_game(self.game)

        self.assertEqual(caught.exception.reason, 'no_capital_triple')
        self.assert_rolled_back()

    def test_mid_operation_error_rolls_back_status_territories_and_capitals(self):
        with patch('games.models.Capital.save', side_effect=RuntimeError('simulated capital write failure')):
            with self.assertRaisesRegex(RuntimeError, 'simulated capital write failure'):
                initialize_game(self.game)

        self.assert_rolled_back()

    def test_missing_game_has_a_distinct_refusal_reason(self):
        with self.assertRaises(GameInitializationError) as caught:
            initialize_game(self.game.pk + 10000)

        self.assertEqual(caught.exception.reason, 'game_not_found')
        self.assertEqual(self.game.status, Game.WAITING)

    def test_ordinary_model_saves_cannot_activate_a_game(self):
        self.game.status = Game.ACTIVE
        with self.assertRaises(ValidationError):
            self.game.save()
        self.game.refresh_from_db()
        self.assertEqual(self.game.status, Game.WAITING)

        with self.assertRaises(ValidationError):
            Game.objects.create(created_by=self.users[0], status=Game.ACTIVE)

    def test_active_game_rejects_participant_identity_changes_but_allows_score_updates(self):
        initialize_game(self.game)
        self.game.refresh_from_db()
        player = self.players[0]

        self.game.status = Game.WAITING
        with self.assertRaises(ValidationError):
            self.game.save()
        self.game.refresh_from_db()

        player.color = GamePlayer.YELLOW
        with self.assertRaises(ValidationError):
            player.save()
        other_game = Game.objects.create(created_by=self.users[1], status=Game.WAITING)
        player.game = other_game
        with self.assertRaises(ValidationError):
            player.save()
        with self.assertRaises(ValidationError):
            player.delete()

        extra_user = User.objects.create_user(
            username='late_player',
            email='late@example.com',
            password='secret123',
        )
        with self.assertRaises(ValidationError):
            GamePlayer.objects.create(
                game=self.game,
                user=extra_user,
                player_order=4,
                color=GamePlayer.YELLOW,
            )

        player.refresh_from_db()
        player.score = 10
        player.save()
        self.assertEqual(self.game.players.count(), 3)
        self.assertEqual(Capital.objects.filter(player__game=self.game).count(), 3)


class ActiveGameAdminTests(TestCase):
    def test_admin_can_add_waiting_players_but_cannot_change_active_rosters(self):
        request = RequestFactory().get('/admin/')
        request.user = type('StaffUser', (), {'has_perm': lambda self, _permission: True})()
        game_admin = GameAdmin(Game, admin.site)
        player_admin = GamePlayerAdmin(GamePlayer, admin.site)
        user = User.objects.create_user(username='admin_guard', email='admin-guard@example.com', password='secret123')
        game = Game.objects.create(created_by=user, status=Game.WAITING)
        player = GamePlayer.objects.create(game=game, user=user, player_order=1)

        self.assertFalse(game_admin.has_add_permission(request))
        self.assertFalse(game_admin.has_delete_permission(request))
        self.assertIn('status', game_admin.readonly_fields)
        self.assertTrue(player_admin.has_add_permission(request))
        self.assertTrue(player_admin.has_delete_permission(request, player))
        self.assertEqual(player_admin.get_readonly_fields(request, player), ())

        Game.objects.filter(pk=game.pk).update(status=Game.ACTIVE)
        game.refresh_from_db()
        player.refresh_from_db()
        self.assertFalse(player_admin.has_delete_permission(request, player))
        self.assertTrue(
            {'game', 'user', 'player_order', 'color', 'is_active'}.issubset(
                player_admin.get_readonly_fields(request, player),
            ),
        )
        game_field = player_admin.formfield_for_foreignkey(GamePlayer._meta.get_field('game'), request)
        self.assertFalse(game_field.queryset.filter(pk=game.pk).exists())


class InitializationConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_two_simultaneous_initializations_have_at_most_one_success(self):
        users = [
            User.objects.create_user(
                username=f'concurrent_{index}',
                email=f'concurrent_{index}@example.com',
                password='secret123',
            )
            for index in range(3)
        ]
        game = Game.objects.create(created_by=users[0], status=Game.WAITING)
        for index, (user, color) in enumerate(zip(
            users,
            (GamePlayer.RED, GamePlayer.BLUE, GamePlayer.GREEN),
        ), start=1):
            GamePlayer.objects.create(game=game, user=user, player_order=index, color=color)

        game_id = game.pk
        barrier = Barrier(2)

        def attempt_initialization():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                try:
                    result = initialize_game(game_id)
                    return ('success', result.pk)
                except GameInitializationError as error:
                    return ('refused', error.reason)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _index: attempt_initialization(), range(2)))

        self.assertEqual(sum(result[0] == 'success' for result in results), 1)
        refused = [result for result in results if result[0] == 'refused']
        self.assertEqual(len(refused), 1)
        self.assertIn(refused[0][1], {'game_not_waiting', 'concurrent_access'})

        game.refresh_from_db()
        self.assertEqual(game.status, Game.ACTIVE)
        self.assertEqual(game.territories.count(), len(MAP_TERRITORIES))
        self.assertEqual(Capital.objects.filter(player__game=game).count(), 3)
