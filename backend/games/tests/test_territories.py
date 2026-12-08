from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase

from accounts.models import User
from games.admin import CapitalAdmin, TerritoryAdmin
from games.map_definition import CAPITAL_TRIPLE, MAP_EDGES, MAP_TERRITORIES, validate_map_definition
from games.models import Capital, Game, GamePlayer, Territory, capital_for_player, territories_for_game
from games.territories import apply_project_map_neighbors, validate_game_map


class TerritoryMapTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='map_owner', email='map@example.com', password='secret123')
        self.game = Game.objects.create(created_by=self.user, status=Game.WAITING)

    def create_roster(self, game=None):
        game = game or self.game
        return [
            Territory.objects.create(game=game, slug=slug, name=name)
            for slug, name in MAP_TERRITORIES
        ]

    def test_project_map_definition_is_valid_and_has_a_nonadjacent_capital_triple(self):
        self.assertTrue(validate_map_definition())
        edge_set = {frozenset(edge) for edge in MAP_EDGES}
        self.assertEqual(len(CAPITAL_TRIPLE), 3)
        for index, slug in enumerate(CAPITAL_TRIPLE):
            for other_slug in CAPITAL_TRIPLE[index + 1:]:
                self.assertNotIn(frozenset((slug, other_slug)), edge_set)

    def test_definition_validator_rejects_repeated_logical_edges(self):
        with self.assertRaises(ValidationError):
            validate_map_definition(
                territories=MAP_TERRITORIES,
                edges=MAP_EDGES + ((MAP_EDGES[0][1], MAP_EDGES[0][0]),),
            )

    def test_game_map_is_incomplete_until_roster_and_edges_match(self):
        with self.assertRaises(ValidationError):
            validate_game_map(self.game)
        self.assertEqual(self.game.territories.count(), 0)

        self.create_roster()
        with self.assertRaises(ValidationError):
            validate_game_map(self.game)

        apply_project_map_neighbors(self.game)
        self.assertTrue(validate_game_map(self.game))
        self.assertEqual(territories_for_game(self.game).count(), len(MAP_TERRITORIES))

    def test_neighbor_changes_must_use_the_validated_map_service(self):
        territories = self.create_roster()
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                territories[0].neighbors.add(territories[1])
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                territories[0].neighbors.add(territories[0])

        other_user = User.objects.create_user(username='other_map_owner', email='other-map@example.com', password='secret123')
        other_game = Game.objects.create(created_by=other_user, status=Game.WAITING)
        other_territory = Territory.objects.create(game=other_game, name='Остров', slug='ostrov')
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                territories[0].neighbors.add(other_territory)

        apply_project_map_neighbors(self.game)
        self.assertSetEqual(
            set(territories[0].neighbors.values_list('slug', flat=True)),
            {'dunavia', 'leventa', 'pirina', 'sredets'},
        )

    def test_a_game_receives_independent_territory_rows(self):
        self.create_roster()
        other_user = User.objects.create_user(username='map_owner_2', email='map2@example.com', password='secret123')
        other_game = Game.objects.create(created_by=other_user, status=Game.WAITING)
        other_roster = self.create_roster(other_game)
        apply_project_map_neighbors(self.game)

        self.assertNotEqual(self.game.territories.get(slug='skali').pk, other_game.territories.get(slug='skali').pk)
        self.assertNotEqual(self.game.territories.get(slug='skali').neighbors.count(), other_roster[0].neighbors.count())

    def test_individual_territory_delete_is_refused(self):
        territory = Territory.objects.create(game=self.game, name='Остров', slug='ostrov')
        with self.assertRaises(ValidationError):
            territory.delete()

    def test_saved_territory_identity_cannot_change(self):
        territory = Territory.objects.create(game=self.game, name='Остров', slug='ostrov')
        territory.name = 'Друг остров'
        with self.assertRaises(ValidationError):
            territory.save()


class TerritoryRecordTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='owner', email='owner@example.com', password='secret123')
        self.other_user = User.objects.create_user(username='other', email='other@example.com', password='secret123')
        self.game = Game.objects.create(created_by=self.user, status=Game.WAITING)
        self.other_game = Game.objects.create(created_by=self.other_user, status=Game.WAITING)
        self.player = GamePlayer.objects.create(game=self.game, user=self.user, player_order=1)
        self.other_player = GamePlayer.objects.create(game=self.other_game, user=self.other_user, player_order=1)

    def test_name_and_slug_are_normalized_and_unique_per_game(self):
        territory = Territory.objects.create(
            game=self.game,
            name='  Дунавия   Север  ',
            slug=' Dunavia-North ',
        )
        self.assertEqual(territory.name, 'Дунавия Север')
        self.assertEqual(territory.slug, 'dunavia-north')

        duplicate_name = Territory(game=self.game, name='дунавия север', slug='different-slug')
        with self.assertRaises(ValidationError):
            duplicate_name.save()

        Territory.objects.create(game=self.other_game, name='Дунавия Север', slug='dunavia-north')

    def test_owner_must_belong_to_same_game_and_score_must_be_nonnegative(self):
        with self.assertRaises(ValidationError):
            Territory.objects.create(game=self.game, name='Wrong owner', slug='wrong-owner', owner=self.other_player)

        with self.assertRaises(ValidationError):
            Territory.objects.create(game=self.game, name='Negative', slug='negative', score=-1)

    def test_database_constraints_reject_negative_score_and_out_of_range_health(self):
        territory = Territory.objects.create(
            game=self.game,
            name='Дунавия',
            slug='dunavia',
            owner=self.player,
        )
        capital = Capital.objects.create(territory=territory, player=self.player)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Territory.objects.filter(pk=territory.pk).update(score=-1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Capital.objects.filter(pk=capital.pk).update(health=4)

    def test_database_constraints_allow_only_one_capital_per_player_and_territory(self):
        territory = Territory.objects.create(
            game=self.game,
            name='Дунавия',
            slug='dunavia',
            owner=self.player,
        )
        other_territory = Territory.objects.create(
            game=self.game,
            name='Балкания',
            slug='balkania',
            owner=self.player,
        )
        Capital.objects.create(territory=territory, player=self.player)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Capital.objects.bulk_create([Capital(territory=other_territory, player=self.player)])
        with self.assertRaises(IntegrityError), transaction.atomic():
            Capital.objects.bulk_create([Capital(territory=territory, player=self.other_player)])

    def test_capital_requires_same_game_matching_owner_and_valid_health(self):
        territory = Territory.objects.create(
            game=self.game,
            name='Дунавия',
            slug='dunavia',
            owner=self.player,
        )

        with self.assertRaises(ValidationError):
            Capital.objects.create(territory=territory, player=self.other_player)
        with self.assertRaises(ValidationError):
            Capital.objects.create(territory=territory, player=self.player, health=4)

        capital = Capital.objects.create(territory=territory, player=self.player)
        self.assertEqual(capital.health, 3)
        self.assertEqual(capital_for_player(self.player), capital)
        self.assertEqual(list(self.player.get_territories()), [territory])

        territory.owner = None
        with self.assertRaises(ValidationError):
            territory.save()

    def test_player_game_cannot_change_while_owned_territory_or_capital_would_mismatch(self):
        territory = Territory.objects.create(
            game=self.game,
            name='Левента',
            slug='leventa',
            owner=self.player,
        )
        Capital.objects.create(territory=territory, player=self.player)
        self.player.game = self.other_game
        with self.assertRaises(ValidationError):
            self.player.save()

    def test_missing_capital_returns_none_without_creating_data(self):
        self.assertIsNone(self.player.get_capital())
        self.assertEqual(Capital.objects.count(), 0)


class TerritoryAdminTests(TestCase):
    def test_admin_disables_structure_changes_but_exposes_state_fields(self):
        request = RequestFactory().get('/admin/')
        territory_admin = TerritoryAdmin(Territory, admin.site)
        capital_admin = CapitalAdmin(Capital, admin.site)

        self.assertFalse(territory_admin.has_add_permission(request))
        self.assertFalse(territory_admin.has_delete_permission(request))
        self.assertEqual(territory_admin.list_filter, ('game', 'owner'))
        self.assertIn('score', territory_admin.fields)
        self.assertIn('neighbors', territory_admin.readonly_fields)

        self.assertFalse(capital_admin.has_add_permission(request))
        self.assertFalse(capital_admin.has_delete_permission(request))
        self.assertEqual(capital_admin.list_filter, ('territory__game',))
        self.assertIn('health', capital_admin.fields)
        self.assertIn('player', capital_admin.readonly_fields)
