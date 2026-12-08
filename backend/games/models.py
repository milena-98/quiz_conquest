from django.conf import settings
from django.core.exceptions import ValidationError
from datetime import timedelta

from django.db import models, transaction
from django.db.models import Q
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.utils import timezone

from .territory_rules import (
    neighbor_updates_allowed,
    normalize_territory_name,
    normalize_territory_slug,
    territory_name_key,
    valid_territory_slug,
)


class Game(models.Model):
    WAITING = 'waiting'
    ACTIVE = 'active'
    # Keep the older M03 constant usable while storing the M05 status value.
    IN_PROGRESS = ACTIVE
    FINISHED = 'finished'
    COMPLETED = 'completed'
    CANCELLED = 'cancelled'

    STATUS_CHOICES = [
        (WAITING, 'Waiting'),
        (ACTIVE, 'Active'),
        (FINISHED, 'Finished'),
        (COMPLETED, 'Completed'),
        (CANCELLED, 'Cancelled'),
    ]

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='created_games',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if self.pk:
            previous_status = Game.objects.filter(pk=self.pk).values_list('status', flat=True).first()
            if previous_status == self.COMPLETED and self.status != self.COMPLETED:
                raise ValidationError({'status': 'A completed game cannot be reopened.'})
            if previous_status == self.ACTIVE and self.status == self.COMPLETED:
                raise ValidationError({'status': 'Use the game finalization operation to complete a game.'})
            if previous_status != self.ACTIVE and self.status == self.ACTIVE:
                raise ValidationError({'status': 'Use the game initialization operation to activate a game.'})
            if self.status == self.WAITING and (
                previous_status == self.ACTIVE or self.has_initialized_state
            ):
                raise ValidationError({'status': 'An initialized game cannot return to waiting.'})
        elif self.status == self.ACTIVE:
            raise ValidationError({'status': 'A game must be initialized before it can become active.'})
        return super().save(*args, **kwargs)

    @property
    def has_initialized_state(self):
        return (
            self.status == self.ACTIVE
            or Territory.objects.filter(game_id=self.pk).exists()
            or Capital.objects.filter(Q(player__game_id=self.pk) | Q(territory__game_id=self.pk)).exists()
        )

    def delete(self, *args, **kwargs):
        if not self.pk:
            return super().delete(*args, **kwargs)
        with transaction.atomic():
            current = Game.objects.select_for_update().filter(pk=self.pk).first()
            if current is None:
                return (0, {})
            if current.has_initialized_state:
                raise ValidationError('An initialized game cannot be deleted.')
            return super().delete(*args, **kwargs)

    def __str__(self):
        return f'Game #{self.pk} by {self.created_by}'

    def get_current_round(self):
        return self.rounds.order_by('-number').first()


class GamePlayer(models.Model):
    RED = 'red'
    BLUE = 'blue'
    GREEN = 'green'
    YELLOW = 'yellow'
    COLOR_CHOICES = [
        (RED, 'Red'),
        (BLUE, 'Blue'),
        (GREEN, 'Green'),
        (YELLOW, 'Yellow'),
    ]

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='players')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='game_players',
    )
    player_order = models.PositiveSmallIntegerField()
    color = models.CharField(max_length=16, choices=COLOR_CHOICES, default=RED)
    score = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['game', 'user'], name='unique_game_player_per_game'),
            models.UniqueConstraint(fields=['game', 'player_order'], name='unique_game_player_order'),
            models.UniqueConstraint(fields=['game', 'color'], name='unique_game_player_color_per_game'),
            models.CheckConstraint(condition=Q(score__gte=0), name='game_player_score_nonnegative'),
            models.CheckConstraint(
                condition=Q(color__in=('red', 'blue', 'green', 'yellow')),
                name='game_player_color_is_valid',
            ),
        ]
        ordering = ['game__id', 'player_order']

    def clean(self):
        super().clean()
        if self.player_order <= 0:
            raise ValidationError({'player_order': 'Player order must be greater than zero.'})
        self._validate_territory_relationships()

    def _validate_territory_relationships(self):
        if not self.pk:
            return
        if Territory.objects.filter(owner_id=self.pk).exclude(game_id=self.game_id).exists():
            raise ValidationError({'game': 'An owner cannot be moved to another game while owning territories.'})
        if Capital.objects.filter(player_id=self.pk).exclude(territory__game_id=self.game_id).exists():
            raise ValidationError({'game': 'A player cannot be moved away from their capital game.'})

    def save(self, *args, **kwargs):
        with transaction.atomic():
            original_game_id = None
            if self.pk:
                original_game_id = GamePlayer.objects.filter(pk=self.pk).values_list('game_id', flat=True).first()
                if original_game_id is None:
                    raise ValidationError('This player record no longer exists.')

            game_ids = {self.game_id}
            if original_game_id is not None:
                game_ids.add(original_game_id)
            locked_games = {
                game.pk: game
                for game in Game.objects.select_for_update().filter(pk__in=game_ids).order_by('pk')
            }
            game = locked_games.get(self.game_id)
            if game is None:
                return super().save(*args, **kwargs)

            original = None
            if self.pk:
                original = GamePlayer.objects.select_for_update().filter(pk=self.pk).values(
                    'game_id', 'user_id', 'color', 'player_order', 'is_active', 'score',
                ).first()
                if original is None or original['game_id'] != original_game_id:
                    raise ValidationError('The player changed concurrently; reload and retry.')
                identity_changed = any(
                    original[field] != getattr(self, field)
                    for field in ('game_id', 'user_id', 'color', 'player_order', 'is_active')
                )
            else:
                identity_changed = True

            if identity_changed and any(
                locked_games[game_id].has_initialized_state
                for game_id in game_ids
                if game_id in locked_games
            ):
                raise ValidationError('Players cannot be added or changed after game initialization.')
            if original and original['score'] != self.score and (
                game.status == Game.COMPLETED
                or GameFinalization.objects.filter(game_id=game.pk, status=GameFinalization.BONUS_PENDING).exists()
            ):
                raise ValidationError({'score': 'Scores cannot change during or after game finalization.'})
            self._validate_territory_relationships()
            return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if not self.pk:
            return super().delete(*args, **kwargs)
        with transaction.atomic():
            game_id = GamePlayer.objects.filter(pk=self.pk).values_list('game_id', flat=True).first()
            if game_id is None:
                return (0, {})
            game = Game.objects.select_for_update().get(pk=game_id)
            current = GamePlayer.objects.select_for_update().filter(pk=self.pk).first()
            if current is None:
                return (0, {})
            if game.has_initialized_state:
                raise ValidationError('Players cannot be removed after game initialization.')
            return super().delete(*args, **kwargs)

    def get_territories(self):
        return territories_for_player(self)

    def get_capital(self):
        return capital_for_player(self)

    def __str__(self):
        return f'{self.user} in Game #{self.game_id}'


class GameStage(models.Model):
    ACTIVE = 'active'
    COMPLETED = 'completed'
    STATUS_CHOICES = [(ACTIVE, 'Active'), (COMPLETED, 'Completed')]
    MAX_STAGES = 6

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='stages')
    number = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('game_id', 'number')
        constraints = [
            models.UniqueConstraint(fields=('game', 'number'), name='unique_stage_number_per_game'),
            models.UniqueConstraint(
                fields=('game',),
                condition=Q(status='active'),
                name='one_active_stage_per_game',
            ),
            models.CheckConstraint(condition=Q(number__gte=1, number__lte=6), name='stage_number_1_to_6'),
        ]

    def clean(self):
        super().clean()
        if self.number < 1 or self.number > self.MAX_STAGES:
            raise ValidationError({'number': 'A game has at most six stages.'})
        if self.status == self.COMPLETED and self.completed_at is None:
            raise ValidationError({'completed_at': 'A completed stage needs a completion time.'})
        if self.status == self.COMPLETED and self.pk and (
            self.turns.filter(status=GameStageTurn.COMPLETED).count() != 3
        ):
            raise ValidationError({'status': 'A stage completes only after all three positions complete.'})
        if self.status == self.ACTIVE and self.completed_at is not None:
            raise ValidationError({'completed_at': 'An active stage cannot have a completion time.'})

    def save(self, *args, **kwargs):
        if self.pk:
            previous = GameStage.objects.filter(pk=self.pk).first()
            if previous:
                if (previous.game_id, previous.number) != (self.game_id, self.number):
                    raise ValidationError('A stage cannot change its game or number.')
                if previous.status != self.status and (previous.status, self.status) != (self.ACTIVE, self.COMPLETED):
                    raise ValidationError({'status': 'A stage may only move active → completed.'})
                if previous.status == self.COMPLETED and previous.completed_at != self.completed_at:
                    raise ValidationError('A completed stage is immutable.')
        elif self.status != self.ACTIVE:
            raise ValidationError({'status': 'A stage must be created active.'})
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Attack stages are persistent plans and cannot be deleted individually.')

    def __str__(self):
        return f'Stage {self.number} for Game #{self.game_id}'


class GameStageTurn(models.Model):
    PLANNED = 'planned'
    ACTIVE = 'active'
    COMPLETED = 'completed'
    STATUS_CHOICES = [(PLANNED, 'Planned'), (ACTIVE, 'Active'), (COMPLETED, 'Completed')]

    stage = models.ForeignKey(GameStage, on_delete=models.CASCADE, related_name='turns')
    position = models.PositiveSmallIntegerField()
    attacker = models.ForeignKey(GamePlayer, on_delete=models.PROTECT, related_name='stage_attacks')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=PLANNED)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('stage_id', 'position')
        constraints = [
            models.UniqueConstraint(fields=('stage', 'position'), name='unique_stage_position'),
            models.UniqueConstraint(fields=('stage', 'attacker'), name='unique_stage_attacker'),
            models.UniqueConstraint(
                fields=('stage',),
                condition=Q(status='active'),
                name='one_active_turn_per_stage',
            ),
            models.CheckConstraint(condition=Q(position__gte=1, position__lte=3), name='stage_position_1_to_3'),
        ]

    @property
    def game_id(self):
        return self.stage.game_id

    def clean(self):
        super().clean()
        if self.position < 1 or self.position > 3:
            raise ValidationError({'position': 'A stage has three attack positions.'})
        if self.stage_id and self.attacker_id and self.attacker.game_id != self.stage.game_id:
            raise ValidationError({'attacker': 'The planned attacker must belong to this game.'})
        if self.status == self.COMPLETED and self.completed_at is None:
            raise ValidationError({'completed_at': 'A completed position needs a completion time.'})
        if self.status != self.COMPLETED and self.completed_at is not None:
            raise ValidationError({'completed_at': 'Only a completed position has a completion time.'})
        if self.pk:
            linked_round_status = Round.objects.filter(stage_turn_id=self.pk).values_list('status', flat=True).first()
            expected_round_status = {
                self.PLANNED: (None, Round.PENDING),
                self.ACTIVE: (Round.ACTIVE,),
                self.COMPLETED: (Round.COMPLETED,),
            }[self.status]
            if linked_round_status not in expected_round_status:
                raise ValidationError({'status': 'The position status must match its linked round.'})

    def save(self, *args, **kwargs):
        if self.pk:
            previous = GameStageTurn.objects.filter(pk=self.pk).first()
            if previous:
                if (previous.stage_id, previous.position, previous.attacker_id) != (
                    self.stage_id, self.position, self.attacker_id,
                ):
                    raise ValidationError('A planned attack position cannot be reassigned.')
                if previous.status != self.status and (previous.status, self.status) not in (
                    (self.PLANNED, self.ACTIVE),
                    (self.ACTIVE, self.COMPLETED),
                ):
                    raise ValidationError({'status': 'An attack position cannot move backwards.'})
                if previous.status == self.COMPLETED and previous.completed_at != self.completed_at:
                    raise ValidationError('A completed attack position is immutable.')
        elif self.status != self.PLANNED:
            raise ValidationError({'status': 'An attack position must be created planned.'})
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Planned attack positions cannot be deleted individually.')

    def __str__(self):
        return f'Stage {self.stage.number}, position {self.position}'


class Round(models.Model):
    PENDING = 'pending'
    ACTIVE = 'active'
    COMPLETED = 'completed'
    # Compatibility aliases for the original M03 model vocabulary.
    OPEN = ACTIVE
    CLOSED = COMPLETED
    EVALUATED = COMPLETED

    ROUND_STATUS_CHOICES = [
        (PENDING, 'Pending'),
        (ACTIVE, 'Active'),
        (COMPLETED, 'Completed'),
    ]

    CHOICE = 'choice'
    NUMERIC = 'numeric'

    QUESTION_TYPE_CHOICES = [
        (CHOICE, 'Choice'),
        (NUMERIC, 'Numeric'),
    ]

    CITY_CAPTURE = 'city_capture'
    BATTLE = 'battle'
    CAPITAL_ATTACK = 'capital_attack'
    BONUS = 'bonus'
    LEGACY_QUIZ = 'quiz'
    ROUND_TYPE_CHOICES = [
        (CITY_CAPTURE, 'City Capture'),
        (BATTLE, 'Battle'),
        (CAPITAL_ATTACK, 'Capital Attack'),
        (BONUS, 'Bonus'),
        (LEGACY_QUIZ, 'Legacy Quiz'),
    ]

    REASON_INSUFFICIENT_ANSWERS = 'insufficient_answers'
    REASON_QUESTION_LIMIT = 'question_limit'
    REASON_NO_WINNER_QUESTION_LIMIT = 'no_winner_question_limit'
    REASON_BANK_EXHAUSTED = 'bank_exhausted'
    REASON_NO_WINNER_BANK_EXHAUSTED = 'no_winner_bank_exhausted'
    REASON_BATTLE_TARGET_CHANGED = 'battle_target_changed'
    COMPLETION_REASON_CHOICES = [
        (REASON_INSUFFICIENT_ANSWERS, 'Insufficient answers'),
        (REASON_QUESTION_LIMIT, 'Question limit reached'),
        (REASON_NO_WINNER_QUESTION_LIMIT, 'Question limit reached without a winner'),
        (REASON_BANK_EXHAUSTED, 'Question bank exhausted'),
        (REASON_NO_WINNER_BANK_EXHAUSTED, 'Question bank exhausted without a winner'),
        (REASON_BATTLE_TARGET_CHANGED, 'Battle target changed'),
    ]

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='rounds')
    number = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=ROUND_STATUS_CHOICES, default=PENDING)
    round_type = models.CharField(max_length=24, choices=ROUND_TYPE_CHOICES, default=LEGACY_QUIZ)
    question_type = models.CharField(max_length=20, choices=QUESTION_TYPE_CHOICES)
    choice_question = models.ForeignKey(
        'questions.ChoiceQuestion',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='rounds_as_choice',
    )
    numeric_question = models.ForeignKey(
        'questions.NumericQuestion',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='rounds_as_numeric',
    )
    attacker = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='attacking_rounds',
    )
    defender = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='defending_rounds',
    )
    target_territory = models.ForeignKey(
        'Territory',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='battle_rounds',
    )
    target_capital = models.ForeignKey(
        'Capital',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='attack_rounds',
    )
    stage_turn = models.OneToOneField(
        GameStageTurn,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='round',
    )
    finalization = models.OneToOneField(
        'GameFinalization',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='bonus_round',
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    free_territories_at_start = models.PositiveSmallIntegerField(null=True, blank=True)
    ranking_places_required = models.PositiveSmallIntegerField(null=True, blank=True)
    victory_points_awarded = models.PositiveSmallIntegerField(default=0)
    capture_points_awarded = models.PositiveIntegerField(default=0)
    target_score_before = models.IntegerField(null=True, blank=True)
    target_score_after = models.IntegerField(null=True, blank=True)
    winner_score_before = models.IntegerField(null=True, blank=True)
    winner_score_after = models.IntegerField(null=True, blank=True)
    resolved_first = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='rounds_resolved_first',
    )
    resolved_second = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='rounds_resolved_second',
    )
    winner = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='rounds_won',
    )
    runner_up = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='rounds_as_runner_up',
    )
    completion_reason = models.CharField(max_length=40, choices=COMPLETION_REASON_CHOICES, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['game', 'number'], name='unique_round_number_per_game'),
            models.UniqueConstraint(
                fields=['game'],
                condition=Q(status__in=('pending', 'active')),
                name='one_unfinished_round_per_game',
            ),
        ]
        ordering = ['game__id', 'number']

    def clean(self):
        super().clean()
        if self.number <= 0:
            raise ValidationError({'number': 'Round number must be greater than zero.'})
        if self.stage_turn_id and self.round_type not in (self.BATTLE, self.CAPITAL_ATTACK):
            raise ValidationError({'stage_turn': 'Only an attack round can occupy a stage position.'})
        if self.round_type == self.BONUS:
            if self.question_type != self.NUMERIC or not self.numeric_question_id or self.choice_question_id:
                raise ValidationError({'question_type': 'A bonus round must begin with a numeric question.'})
            if not self.finalization_id or self.finalization.game_id != self.game_id:
                raise ValidationError({'finalization': 'A bonus round must belong to this game’s finalization.'})
            if any((self.attacker_id, self.defender_id, self.target_territory_id, self.target_capital_id, self.stage_turn_id)):
                raise ValidationError('A bonus round cannot change players, territories, or attack plans.')
            if self.status == self.COMPLETED:
                if self.completed_at is None or self.finished_at is None:
                    raise ValidationError({'completed_at': 'A completed bonus needs completion timestamps.'})
                if self.winner_id and self.resolved_first_id != self.winner_id:
                    raise ValidationError({'winner': 'Bonus winner must match the resolved first place.'})
                if self.resolved_second_id or self.runner_up_id:
                    raise ValidationError('A bonus round resolves first place only.')
                if self.winner_id is None and self.completion_reason not in (
                    self.REASON_NO_WINNER_QUESTION_LIMIT,
                    self.REASON_NO_WINNER_BANK_EXHAUSTED,
                ):
                    raise ValidationError({'completion_reason': 'An undecided bonus needs a reason.'})
                if self.winner_id and self.completion_reason:
                    raise ValidationError({'completion_reason': 'A decided bonus cannot have an incomplete reason.'})
                if self.victory_points_awarded != (5 if self.winner_id else 0):
                    raise ValidationError({'victory_points_awarded': 'A bonus winner receives five points.'})
                if self.winner_id and (
                    self.winner_score_before is None
                    or self.winner_score_after != self.winner_score_before + self.victory_points_awarded
                ):
                    raise ValidationError({'winner_score_after': 'Bonus score snapshots must match the award.'})
                if not self.winner_id and (self.winner_score_before is not None or self.winner_score_after is not None):
                    raise ValidationError({'winner_score_before': 'A bonus without a winner cannot receive points.'})
            elif any((self.winner_id, self.runner_up_id, self.resolved_first_id, self.resolved_second_id, self.completed_at, self.completion_reason, self.victory_points_awarded, self.winner_score_before, self.winner_score_after)):
                raise ValidationError('Bonus result fields are only set when a bonus is completed.')
            if self.ranking_places_required not in (None, 1):
                raise ValidationError({'ranking_places_required': 'A bonus resolves first place only.'})
            return

        if self.round_type in (self.BATTLE, self.CAPITAL_ATTACK):
            if self.question_type != self.CHOICE or not self.choice_question_id or self.numeric_question_id:
                raise ValidationError({'question_type': 'Battle rounds must begin with a choice question.'})
            if not self.attacker_id or not self.defender_id or not self.target_territory_id:
                raise ValidationError('A battle needs an attacker, defender, and target territory.')
            if self.attacker_id == self.defender_id:
                raise ValidationError({'defender': 'Attacker and defender must be different players.'})
            for field in ('attacker', 'defender'):
                player_id = getattr(self, f'{field}_id')
                if self.game_id and GamePlayer.objects.filter(pk=player_id).exclude(game_id=self.game_id).exists():
                    raise ValidationError({field: 'Battle players must belong to the same game.'})
            target = self.target_territory
            if self.game_id and target.game_id != self.game_id:
                raise ValidationError({'target_territory': 'The target must belong to the battle game.'})
            if self.status == self.PENDING and target.owner_id != self.defender_id:
                raise ValidationError({'target_territory': 'The target must be owned by the defender when the battle is created.'})
            if self.round_type == self.CAPITAL_ATTACK:
                if not self.target_capital_id or self.target_capital.territory_id != self.target_territory_id or self.target_capital.player_id != self.defender_id:
                    raise ValidationError({'target_capital': 'A capital attack must target the defender’s capital.'})
            elif self.target_capital_id:
                raise ValidationError({'target_capital': 'An ordinary battle cannot have a capital target.'})
            if self.stage_turn_id:
                turn = self.stage_turn
                if turn.game_id != self.game_id or turn.attacker_id != self.attacker_id:
                    raise ValidationError({'stage_turn': 'The attack must match its planned game position and attacker.'})
                if self.status == self.PENDING:
                    if turn.stage.status != GameStage.ACTIVE or turn.status != GameStageTurn.PLANNED:
                        raise ValidationError({'stage_turn': 'A new round must use the next planned position.'})
                    if turn.stage.turns.filter(position__lt=turn.position).exclude(
                        status=GameStageTurn.COMPLETED,
                    ).exists():
                        raise ValidationError({'stage_turn': 'Earlier positions must complete before this round is created.'})
            if self.status == self.COMPLETED:
                if self.completed_at is None or self.finished_at is None or self.winner_id not in (None, self.attacker_id, self.defender_id):
                    raise ValidationError({'winner': 'A completed battle needs a valid winner or no winner.'})
                if self.runner_up_id or self.resolved_second_id or self.resolved_first_id != self.winner_id:
                    raise ValidationError('A battle records only its winner, without ranked places.')
                if self.winner_id is None and self.completion_reason not in (
                    self.REASON_NO_WINNER_QUESTION_LIMIT,
                    self.REASON_NO_WINNER_BANK_EXHAUSTED,
                ):
                    raise ValidationError({'completion_reason': 'An undecided battle needs a distinct reason.'})
                if self.winner_id is not None and self.completion_reason:
                    raise ValidationError({'completion_reason': 'A decided battle cannot have an incomplete reason.'})
                expected_capture = self.target_score_after if self.round_type == self.BATTLE and self.winner_id == self.attacker_id else 0
                if self.winner_id is None:
                    expected_award = 0
                else:
                    expected_award = self.victory_points_awarded + expected_capture
                if self.victory_points_awarded != (5 if self.winner_id else 0) or self.capture_points_awarded != expected_capture:
                    raise ValidationError({'victory_points_awarded': 'Battle awards must match the configured victory and capture formulas.'})
                if self.winner_id:
                    if self.winner_score_before is None or self.winner_score_after != self.winner_score_before + expected_award:
                        raise ValidationError({'winner_score_after': 'Battle score snapshots must match the award.'})
                elif self.winner_score_before is not None or self.winner_score_after is not None:
                    raise ValidationError({'winner_score_before': 'A battle without a winner cannot receive points.'})
                if self.round_type == self.BATTLE and self.winner_id == self.attacker_id:
                    if self.target_score_before is None or self.target_score_after != self.target_score_before + 1:
                        raise ValidationError({'target_score_after': 'Capturing an ordinary territory increases its score by one.'})
                elif self.target_score_before is not None or self.target_score_after is not None:
                    raise ValidationError({'target_score_before': 'Territory score changes are recorded only for successful attacks.'})
            elif any((
                self.resolved_first_id,
                self.resolved_second_id,
                self.winner_id,
                self.runner_up_id,
                self.completed_at,
                self.finished_at,
                self.completion_reason,
                self.victory_points_awarded,
                self.capture_points_awarded,
                self.winner_score_before,
                self.winner_score_after,
                self.target_score_before,
                self.target_score_after,
            )):
                raise ValidationError('Battle result fields are only set when a battle is completed.')
            return

        if self.round_type == self.CITY_CAPTURE:
            if self.question_type != self.NUMERIC or not self.numeric_question_id or self.choice_question_id:
                raise ValidationError({'question_type': 'City capture rounds require a numeric question.'})
            if self.status == self.COMPLETED:
                if self.completed_at is None:
                    raise ValidationError({'completed_at': 'Completed rounds need a completion time.'})
                if self.winner_id and self.resolved_first_id != self.winner_id:
                    raise ValidationError({'winner': 'Winner must match the resolved first place.'})
                if self.runner_up_id and self.resolved_second_id != self.runner_up_id:
                    raise ValidationError({'runner_up': 'Runner-up must match the resolved second place.'})
                if not self.winner_id and self.completion_reason not in (
                    self.REASON_NO_WINNER_QUESTION_LIMIT,
                    self.REASON_NO_WINNER_BANK_EXHAUSTED,
                ):
                    raise ValidationError({'completion_reason': 'A completed round without a winner needs a reason.'})
                if self.winner_id and not self.runner_up_id and self.ranking_places_required != 1 and self.completion_reason not in (
                    self.REASON_INSUFFICIENT_ANSWERS,
                    self.REASON_QUESTION_LIMIT,
                    self.REASON_BANK_EXHAUSTED,
                ):
                    raise ValidationError({'completion_reason': 'An incomplete ranking needs an incomplete-ranking reason.'})
                if self.ranking_places_required == 1 and self.runner_up_id:
                    raise ValidationError({'runner_up': 'Second place is not ranked when only one place is required.'})
                if self.winner_id and self.runner_up_id and self.completion_reason:
                    raise ValidationError({'completion_reason': 'A complete ranking cannot have an incomplete reason.'})
                if self.winner_id != self.resolved_first_id or self.runner_up_id != self.resolved_second_id:
                    raise ValidationError('The completed ranking must match the resolved places.')
                if self.winner_id and self.free_territories_at_start is not None:
                    if self.victory_points_awarded <= 0 or self.winner_score_before is None or self.winner_score_after is None:
                        raise ValidationError({'victory_points_awarded': 'A winner needs an audited positive victory award.'})
                    if self.winner_score_after - self.winner_score_before != self.victory_points_awarded:
                        raise ValidationError({'winner_score_after': 'Winner score snapshots must match the award.'})
                elif self.victory_points_awarded or self.winner_score_before is not None or self.winner_score_after is not None:
                    raise ValidationError({'victory_points_awarded': 'A round without a winner cannot receive a victory award.'})
            elif self.winner_id or self.runner_up_id or self.completed_at or self.completion_reason:
                raise ValidationError('Ranking and completion fields are only set when a round is completed.')
            if self.ranking_places_required is not None:
                expected_places = 2 if (self.free_territories_at_start or 0) >= 3 else 1
                grandfathered_active_ranking = (
                    self.ranking_places_required == 2
                    and self.status in (self.ACTIVE, self.COMPLETED)
                    and self.questions.filter(target_place_end=2).exists()
                )
                if self.ranking_places_required != expected_places and not grandfathered_active_ranking:
                    raise ValidationError({'ranking_places_required': 'Required places must match the start-of-round territory count.'})
            if self.free_territories_at_start is not None and self.free_territories_at_start < 1:
                raise ValidationError({'free_territories_at_start': 'A city-capture round needs at least one free territory.'})
            for field in ('resolved_first', 'resolved_second', 'winner', 'runner_up'):
                player_id = getattr(self, f'{field}_id')
                if player_id and self.game_id and GamePlayer.objects.filter(pk=player_id).exclude(game_id=self.game_id).exists():
                    raise ValidationError({field: 'Ranked players must belong to the same game.'})
            if self.resolved_first_id and self.resolved_first_id == self.resolved_second_id:
                raise ValidationError({'resolved_second': 'A player cannot occupy both places.'})
            if self.winner_id and self.winner_id != self.resolved_first_id:
                raise ValidationError({'winner': 'Winner must be the resolved first place.'})
            if self.runner_up_id and self.runner_up_id != self.resolved_second_id:
                raise ValidationError({'runner_up': 'Runner-up must be the resolved second place.'})
            return

        if self.question_type == self.CHOICE:
            if not self.choice_question_id:
                raise ValidationError({'choice_question': 'Choice question is required for choice rounds.'})
            if self.numeric_question_id:
                raise ValidationError({'numeric_question': 'Numeric question must be empty for choice rounds.'})
        elif self.question_type == self.NUMERIC:
            if not self.numeric_question_id:
                raise ValidationError({'numeric_question': 'Numeric question is required for numeric rounds.'})
            if self.choice_question_id:
                raise ValidationError({'choice_question': 'Choice question must be empty for numeric rounds.'})
        else:
            raise ValidationError({'question_type': 'Invalid question type.'})

    def __str__(self):
        return f'Round {self.number} for Game #{self.game_id}'

    @property
    def current_question(self):
        return self.questions.filter(status=RoundQuestion.ACTIVE).first() or self.questions.order_by('-sequence').first()

    def save(self, *args, **kwargs):
        if self.game_id and Game.objects.filter(pk=self.game_id, status=Game.COMPLETED).exists():
            raise ValidationError('A completed game cannot accept round changes.')
        if self.game_id and GameFinalization.objects.filter(game_id=self.game_id).exists():
            if self.round_type != self.BONUS or self.finalization_id is None:
                raise ValidationError('Only the fixed bonus round may change during finalization.')
        if self.pk:
            previous = Round.objects.filter(pk=self.pk).first()
            if previous:
                if previous.status != self.status and (previous.status, self.status) not in (
                    (self.PENDING, self.ACTIVE),
                    (self.ACTIVE, self.COMPLETED),
                ):
                    raise ValidationError({'status': 'Rounds may only move pending → active → completed.'})
                if (previous.round_type == self.CITY_CAPTURE or self.round_type == self.CITY_CAPTURE) and any(
                    getattr(previous, field) != getattr(self, field)
                    for field in ('game_id', 'number', 'round_type', 'question_type', 'numeric_question_id', 'choice_question_id')
                ):
                    raise ValidationError('A city-capture round cannot change its game, number, or initial question.')
                if (previous.round_type == self.CITY_CAPTURE or self.round_type == self.CITY_CAPTURE) and any(
                    getattr(previous, field) is not None and getattr(previous, field) != getattr(self, field)
                    for field in ('free_territories_at_start', 'ranking_places_required')
                ):
                    raise ValidationError('The territory and ranking snapshots cannot change after round creation.')
                if (previous.round_type == self.CITY_CAPTURE or self.round_type == self.CITY_CAPTURE) and previous.status != self.PENDING and any(
                    getattr(previous, field) is None and getattr(self, field) is not None
                    for field in ('free_territories_at_start', 'ranking_places_required')
                ):
                    raise ValidationError('An active city-capture round must already have its start snapshots.')
                if previous.round_type == self.BONUS or self.round_type == self.BONUS:
                    immutable_bonus_fields = (
                        'game_id', 'number', 'round_type', 'question_type', 'numeric_question_id',
                        'choice_question_id', 'finalization_id', 'ranking_places_required',
                    )
                    if any(getattr(previous, field) != getattr(self, field) for field in immutable_bonus_fields):
                        raise ValidationError('A bonus round’s source and finalization cannot change after creation.')
                if previous.status == self.COMPLETED and any(
                    getattr(previous, field) != getattr(self, field)
                    for field in (
                        'resolved_first_id', 'resolved_second_id', 'winner_id', 'runner_up_id',
                        'completed_at', 'finished_at', 'completion_reason', 'victory_points_awarded',
                        'winner_score_before', 'winner_score_after',
                        'capture_points_awarded', 'target_score_before', 'target_score_after',
                    )
                ):
                    raise ValidationError('A completed round result is immutable.')
                battle_types = (self.BATTLE, self.CAPITAL_ATTACK)
                if previous.round_type in battle_types or self.round_type in battle_types:
                    immutable_battle_fields = (
                        'game_id', 'number', 'round_type', 'question_type', 'choice_question_id',
                        'numeric_question_id', 'attacker_id', 'defender_id', 'target_territory_id',
                        'target_capital_id', 'stage_turn_id',
                    )
                    if any(getattr(previous, field) != getattr(self, field) for field in immutable_battle_fields):
                        raise ValidationError('Battle participants, type, and target cannot change after creation.')
                    if previous.status == self.COMPLETED and any(
                        getattr(previous, field) != getattr(self, field)
                        for field in ('resolved_first_id', 'winner_id', 'completed_at', 'finished_at', 'completion_reason')
                    ):
                        raise ValidationError('A completed battle result is immutable.')
        elif self.status != self.PENDING:
            raise ValidationError({'status': 'A round must be created as pending.'})
        if self.round_type in (self.CITY_CAPTURE, self.BATTLE, self.CAPITAL_ATTACK, self.BONUS):
            self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.round_type in (self.CITY_CAPTURE, self.BATTLE, self.CAPITAL_ATTACK, self.BONUS):
            raise ValidationError('Resolved game rounds are historical records and cannot be deleted individually.')
        return super().delete(*args, **kwargs)


class RoundAnswer(models.Model):
    round = models.ForeignKey(Round, on_delete=models.CASCADE, related_name='answers')
    round_question = models.ForeignKey(
        'RoundQuestion',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='answers',
    )
    player = models.ForeignKey(
        GamePlayer,
        on_delete=models.CASCADE,
        related_name='round_answers',
    )
    selected_option = models.ForeignKey(
        'questions.AnswerOption',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='selected_in_answers',
    )
    selected_round_question_option = models.ForeignKey(
        'RoundQuestionOption',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='answers',
    )
    numeric_value = models.IntegerField(null=True, blank=True)
    absolute_error = models.PositiveBigIntegerField(null=True, blank=True)
    is_correct = models.BooleanField(null=True, blank=True)
    points_awarded = models.IntegerField(default=0)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['round', 'player'],
                condition=Q(round_question__isnull=True),
                name='unique_legacy_round_answer_per_player',
            ),
            models.UniqueConstraint(
                fields=['round_question', 'player'],
                condition=Q(round_question__isnull=False),
                name='unique_answer_per_round_question_player',
            ),
        ]
        ordering = ['round__game__id', 'round__number', 'player__player_order']

    def clean(self):
        super().clean()
        if self.round_question_id:
            question = self.round_question
            if self.round_id != question.round_id:
                raise ValidationError({'round_question': 'The question must belong to the answer round.'})
            if self.player_id and not question.participants.filter(pk=self.player_id).exists():
                raise ValidationError({'player': 'The player must participate in this question.'})
            if question.question_type == Round.NUMERIC:
                if self.numeric_value is None or self.selected_option_id is not None or self.selected_round_question_option_id is not None:
                    raise ValidationError('Numeric answers must contain only an integer value.')
                if self.absolute_error != abs(self.numeric_value - question.correct_answer_snapshot):
                    raise ValidationError({'absolute_error': 'Error must match the snapshotted answer.'})
                if self.is_correct != (self.numeric_value == question.correct_answer_snapshot):
                    raise ValidationError({'is_correct': 'Correctness must match the snapshotted answer.'})
            elif question.question_type == Round.CHOICE:
                if self.numeric_value is not None or self.absolute_error is not None:
                    raise ValidationError('Choice answers cannot contain a numeric value or error.')
                if not self.selected_option_id or not self.selected_round_question_option_id:
                    raise ValidationError('Choice answers must reference their source and question snapshot option.')
                snapshot_option = self.selected_round_question_option
                if snapshot_option.round_question_id != question.pk or snapshot_option.source_option_id != self.selected_option_id:
                    raise ValidationError({'selected_round_question_option': 'The option snapshot must belong to this exact question.'})
                if self.is_correct != snapshot_option.is_correct_snapshot:
                    raise ValidationError({'is_correct': 'Correctness must match the option snapshot.'})
            else:
                raise ValidationError({'round_question': 'The question type is invalid.'})
            return
        if self.round_id and self.player_id and self.round.game_id != self.player.game_id:
            raise ValidationError('The player must belong to the same game as the round.')

        if self.round_id and self.round.question_type == Round.CHOICE:
            if self.selected_option_id is None:
                raise ValidationError({'selected_option': 'Selected option is required for choice rounds.'})
            if self.numeric_value is not None:
                raise ValidationError({'numeric_value': 'Numeric value must be empty for choice rounds.'})
            if self.round.choice_question_id and self.selected_option_id and self.selected_option.question_id != self.round.choice_question_id:
                raise ValidationError({'selected_option': 'Selected option must belong to the round question.'})
        elif self.round_id and self.round.question_type == Round.NUMERIC:
            if self.numeric_value is None:
                raise ValidationError({'numeric_value': 'Numeric value is required for numeric rounds.'})
            if self.selected_option_id is not None:
                raise ValidationError({'selected_option': 'Selected option must be empty for numeric rounds.'})

    def __str__(self):
        return f'{self.player} answer for Round {self.round.number}'

    def save(self, *args, **kwargs):
        if self.round_id and Game.objects.filter(pk=self.round.game_id, status=Game.COMPLETED).exists():
            raise ValidationError('A completed game cannot accept answer changes.')
        if self.round_id and GameFinalization.objects.filter(game_id=self.round.game_id).exists() and self.round.round_type != Round.BONUS:
            raise ValidationError('Only bonus answers are accepted during finalization.')
        if self.round_question_id and self.pk:
            raise ValidationError('An accepted answer cannot be changed.')
        if self.round_question_id:
            self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.round_question_id:
            raise ValidationError('Accepted answers are historical records and cannot be deleted individually.')
        return super().delete(*args, **kwargs)


class RoundQuestion(models.Model):
    PENDING = 'pending'
    ACTIVE = 'active'
    COMPLETED = 'completed'
    STATUS_CHOICES = [
        (PENDING, 'Pending'),
        (ACTIVE, 'Active'),
        (COMPLETED, 'Completed'),
    ]
    MAX_QUESTIONS = 3
    ANSWER_WINDOW = timedelta(seconds=10)
    QUESTION_TYPE_CHOICES = Round.QUESTION_TYPE_CHOICES

    round = models.ForeignKey(Round, on_delete=models.CASCADE, related_name='questions')
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='round_questions')
    sequence = models.PositiveSmallIntegerField()
    question_type = models.CharField(max_length=20, choices=QUESTION_TYPE_CHOICES, default=Round.NUMERIC)
    numeric_question = models.ForeignKey(
        'questions.NumericQuestion',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='round_questions',
    )
    choice_question = models.ForeignKey(
        'questions.ChoiceQuestion',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='round_questions',
    )
    question_text_snapshot = models.TextField()
    correct_answer_snapshot = models.IntegerField(null=True, blank=True)
    target_place_start = models.PositiveSmallIntegerField(default=1)
    target_place_end = models.PositiveSmallIntegerField(default=2)
    participants = models.ManyToManyField(GamePlayer, through='RoundQuestionParticipant', related_name='round_questions')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=PENDING)
    activated_at = models.DateTimeField(null=True, blank=True)
    deadline_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ('round_id', 'sequence')
        constraints = [
            models.UniqueConstraint(fields=['round', 'sequence'], name='unique_round_question_sequence'),
            models.CheckConstraint(
                condition=Q(sequence__gte=1, sequence__lte=3),
                name='round_question_sequence_1_to_3',
            ),
            models.UniqueConstraint(
                fields=['game', 'numeric_question'],
                condition=Q(numeric_question__isnull=False),
                name='unique_numeric_question_per_game',
            ),
            models.UniqueConstraint(
                fields=['game', 'choice_question'],
                condition=Q(choice_question__isnull=False),
                name='unique_choice_question_per_game',
            ),
            models.UniqueConstraint(
                fields=['round'],
                condition=Q(status='active'),
                name='one_active_question_per_round',
            ),
            models.CheckConstraint(
                condition=Q(target_place_start__gte=1, target_place_end__lte=2, target_place_start__lte=models.F('target_place_end')),
                name='round_question_targets_first_or_second',
            ),
        ]

    @property
    def remaining_time(self):
        if self.status != self.ACTIVE or self.deadline_at is None:
            return timedelta(0)
        return max(timedelta(0), self.deadline_at - timezone.now())

    def clean(self):
        super().clean()
        if self.sequence < 1 or self.sequence > self.MAX_QUESTIONS:
            raise ValidationError({'sequence': 'A round may contain one to three questions.'})
        if self.round_id and self.game_id != self.round.game_id:
            raise ValidationError({'game': 'Question and round must belong to the same game.'})
        if self.round_id and self.round.round_type not in (Round.CITY_CAPTURE, Round.BATTLE, Round.CAPITAL_ATTACK, Round.BONUS):
            raise ValidationError({'round': 'Round questions require a supported game round.'})
        if not self.question_text_snapshot.strip():
            raise ValidationError({'question_text_snapshot': 'Question text cannot be empty.'})
        if self.question_type == Round.NUMERIC:
            if not self.numeric_question_id or self.choice_question_id or self.correct_answer_snapshot is None:
                raise ValidationError({'numeric_question': 'A numeric step needs one numeric source and its answer snapshot.'})
        elif self.question_type == Round.CHOICE:
            if not self.choice_question_id or self.numeric_question_id or self.correct_answer_snapshot is not None:
                raise ValidationError({'choice_question': 'A choice step needs one choice source and no numeric answer snapshot.'})
        else:
            raise ValidationError({'question_type': 'Invalid question type.'})
        if self.sequence == 1 and self.round_id:
            if self.question_type != self.round.question_type:
                raise ValidationError({'question_type': 'The first question type must match the round type.'})
            if self.question_type == Round.NUMERIC and self.numeric_question_id != self.round.numeric_question_id:
                raise ValidationError({'numeric_question': 'The first numeric question must match its round.'})
            if self.question_type == Round.CHOICE and self.choice_question_id != self.round.choice_question_id:
                raise ValidationError({'choice_question': 'The first choice question must match its round.'})
        if self.target_place_start not in (1, 2) or self.target_place_end not in (1, 2):
            raise ValidationError({'target_place_start': 'Only first and second place can be targeted.'})
        if self.target_place_start > self.target_place_end:
            raise ValidationError({'target_place_end': 'Target place range must be ordered.'})
        if self.status == self.ACTIVE and (self.activated_at is None or self.deadline_at is None):
            raise ValidationError({'deadline_at': 'An active question requires activation and deadline times.'})
        if self.activated_at and self.deadline_at and self.deadline_at <= self.activated_at:
            raise ValidationError({'deadline_at': 'The deadline must be later than activation.'})
        if self.status == self.COMPLETED and self.completed_at is None:
            raise ValidationError({'completed_at': 'A completed question requires a completion time.'})
        if self.status == self.ACTIVE and self.pk and not self.participants.exists():
            raise ValidationError({'participants': 'An active question requires at least one participant.'})
        if self.question_type == Round.CHOICE and self.status != self.PENDING and self.pk:
            options = list(self.options.all())
            if len(options) != 4 or sum(option.is_correct_snapshot for option in options) != 1:
                raise ValidationError({'options': 'An active choice question needs four snapshots and exactly one correct option.'})

    def save(self, *args, **kwargs):
        if self.game_id and Game.objects.filter(pk=self.game_id, status=Game.COMPLETED).exists():
            raise ValidationError('A completed game cannot accept question changes.')
        if self.game_id and GameFinalization.objects.filter(game_id=self.game_id).exists() and self.round.round_type != Round.BONUS:
            raise ValidationError('Only bonus questions may be created during finalization.')
        if self.pk:
            previous = RoundQuestion.objects.filter(pk=self.pk).first()
            if previous:
                if previous.status != self.status and (previous.status, self.status) not in (
                    (self.PENDING, self.ACTIVE),
                    (self.ACTIVE, self.COMPLETED),
                ):
                    raise ValidationError({'status': 'Round questions may only move pending → active → completed.'})
                immutable = (
                    'round_id', 'game_id', 'sequence', 'question_type', 'numeric_question_id',
                    'choice_question_id', 'question_text_snapshot', 'correct_answer_snapshot',
                )
                if any(getattr(previous, field) != getattr(self, field) for field in immutable):
                    raise ValidationError('A question snapshot cannot be changed.')
                if previous.status != self.PENDING and any(
                    getattr(previous, field) != getattr(self, field)
                    for field in ('target_place_start', 'target_place_end')
                ):
                    raise ValidationError('Target places are fixed when a question is activated.')
                if previous.status != self.PENDING and (
                    previous.activated_at != self.activated_at or previous.deadline_at != self.deadline_at
                ):
                    raise ValidationError('An activated question cannot change its start time or deadline.')
                if previous.status == self.COMPLETED and previous.completed_at != self.completed_at:
                    raise ValidationError('A completed question cannot change its completion time.')
                if previous.status == self.ACTIVE and self.status == self.ACTIVE and previous.completed_at != self.completed_at:
                    raise ValidationError('An active question cannot have a completion time.')
        elif self.status != self.PENDING:
            raise ValidationError({'status': 'A round question must be created as pending.'})
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Asked questions are historical records and cannot be deleted individually.')

    def __str__(self):
        return f'Question {self.sequence} for Round {self.round_id}'


class RoundQuestionOption(models.Model):
    round_question = models.ForeignKey(RoundQuestion, on_delete=models.CASCADE, related_name='options')
    source_option = models.ForeignKey(
        'questions.AnswerOption',
        on_delete=models.PROTECT,
        related_name='round_option_snapshots',
    )
    position = models.PositiveSmallIntegerField()
    text_snapshot = models.CharField(max_length=255)
    is_correct_snapshot = models.BooleanField()

    class Meta:
        ordering = ('round_question_id', 'position')
        constraints = [
            models.UniqueConstraint(fields=('round_question', 'source_option'), name='unique_source_option_per_round_question'),
            models.UniqueConstraint(fields=('round_question', 'position'), name='unique_option_position_per_round_question'),
            models.CheckConstraint(condition=Q(position__gte=1, position__lte=4), name='round_option_position_1_to_4'),
        ]

    def clean(self):
        super().clean()
        if self.round_question_id:
            question = self.round_question
            if question.question_type != Round.CHOICE:
                raise ValidationError({'round_question': 'Option snapshots require a choice question.'})
            if self.source_option_id and self.source_option.question_id != question.choice_question_id:
                raise ValidationError({'source_option': 'The option must belong to this exact choice question.'})
        if self.position < 1 or self.position > 4:
            raise ValidationError({'position': 'Choice option positions range from one to four.'})
        if not self.text_snapshot.strip():
            raise ValidationError({'text_snapshot': 'Option text cannot be empty.'})

    def save(self, *args, **kwargs):
        if not self.pk and self.round_question_id and self.round_question.status != RoundQuestion.PENDING:
            raise ValidationError('Question option snapshots must be fixed before activation.')
        self.full_clean(validate_constraints=False)
        if self.pk and RoundQuestionOption.objects.filter(pk=self.pk).exists():
            previous = RoundQuestionOption.objects.get(pk=self.pk)
            if any(
                getattr(previous, field) != getattr(self, field)
                for field in ('round_question_id', 'source_option_id', 'position', 'text_snapshot', 'is_correct_snapshot')
            ):
                raise ValidationError('Question option snapshots are immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Question option snapshots are historical records and cannot be deleted individually.')

    def __str__(self):
        return self.text_snapshot


class RoundQuestionParticipant(models.Model):
    round_question = models.ForeignKey(RoundQuestion, on_delete=models.CASCADE, related_name='participant_links')
    player = models.ForeignKey(GamePlayer, on_delete=models.PROTECT, related_name='question_participations')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['round_question', 'player'], name='unique_round_question_participant'),
        ]

    def clean(self):
        super().clean()
        if self.round_question_id and self.player_id and self.round_question.game_id != self.player.game_id:
            raise ValidationError({'player': 'Question participants must belong to the same game.'})

    def save(self, *args, **kwargs):
        self.full_clean()
        if self.pk:
            previous = RoundQuestionParticipant.objects.filter(pk=self.pk).values('round_question_id', 'player_id').first()
            if previous and previous != {'round_question_id': self.round_question_id, 'player_id': self.player_id}:
                raise ValidationError('Question participants cannot be replaced.')
        if self.round_question_id and self.round_question.status != RoundQuestion.PENDING:
            raise ValidationError('Participants are fixed once a question is activated.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.round_question.status != RoundQuestion.PENDING:
            raise ValidationError('Participants are fixed once a question is activated.')
        return super().delete(*args, **kwargs)


@receiver(m2m_changed, sender=RoundQuestion.participants.through)
def protect_round_question_participants(sender, instance, action, **kwargs):
    if action in ('pre_add', 'pre_remove', 'pre_clear') and instance.status != RoundQuestion.PENDING:
        raise ValidationError('Participants are fixed once a question is activated.')


class WaitingRoomEntry(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='waiting_room_entry',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

    def __str__(self):
        return f'{self.user} in the waiting room'


class Territory(models.Model):
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='territories')
    name = models.CharField(max_length=120)
    # name_key gives the database the same Unicode case-insensitive uniqueness
    # rule on every supported backend.
    name_key = models.CharField(max_length=255, editable=False)
    slug = models.SlugField(max_length=64)
    neighbors = models.ManyToManyField('self', blank=True, symmetrical=True)
    owner = models.ForeignKey(
        GamePlayer,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='owned_territories',
    )
    score = models.IntegerField(default=0)

    class Meta:
        ordering = ('game_id', 'slug')
        constraints = [
            models.UniqueConstraint(fields=('game', 'name_key'), name='unique_territory_name_per_game'),
            models.UniqueConstraint(fields=('game', 'slug'), name='unique_territory_slug_per_game'),
            models.CheckConstraint(condition=Q(score__gte=0), name='territory_score_nonnegative'),
        ]

    def clean(self):
        super().clean()
        if self.name and self.name != normalize_territory_name(self.name):
            raise ValidationError({'name': 'Use a trimmed name with consecutive whitespace collapsed.'})
        if self.name and len(territory_name_key(self.name)) > 255:
            raise ValidationError({'name': 'The normalized name is too long.'})
        if self.name and self.game_id:
            duplicate_name = Territory.objects.filter(
                game_id=self.game_id,
                name_key=territory_name_key(self.name),
            )
            if self.pk:
                duplicate_name = duplicate_name.exclude(pk=self.pk)
            if duplicate_name.exists():
                raise ValidationError({'name': 'Territory names must be unique within a game, ignoring case.'})
        if self.slug and self.slug != normalize_territory_slug(self.slug):
            raise ValidationError({'slug': 'Use a trimmed lowercase slug.'})
        if self.owner_id and self.game_id:
            owner_game_id = GamePlayer.objects.filter(pk=self.owner_id).values_list('game_id', flat=True).first()
            if owner_game_id is not None and owner_game_id != self.game_id:
                raise ValidationError({'owner': 'The owner must belong to the same game as the territory.'})
        if self.pk:
            if self.neighbors.exclude(game_id=self.game_id).exists():
                raise ValidationError({'neighbors': 'Neighbors must belong to the same game.'})
            capital_player_id = Capital.objects.filter(territory_id=self.pk).values_list('player_id', flat=True).first()
            if capital_player_id and self.owner_id != capital_player_id:
                raise ValidationError({'owner': 'A capital territory must remain owned by its capital player.'})
        if self.slug and not valid_territory_slug(self.slug):
            raise ValidationError({'slug': 'Use lowercase ASCII letters, numbers, and single hyphens.'})

    def save(self, *args, **kwargs):
        if self.game_id and (
            Game.objects.filter(pk=self.game_id, status=Game.COMPLETED).exists()
            or GameFinalization.objects.filter(game_id=self.game_id).exists()
        ):
            raise ValidationError('Territories cannot change during or after game finalization.')
        self.name = normalize_territory_name(self.name)
        self.slug = normalize_territory_slug(self.slug)
        self.name_key = territory_name_key(self.name)
        if self.pk:
            previous = Territory.objects.filter(pk=self.pk).values('game_id', 'name', 'slug').first()
            if previous and (
                previous['game_id'] != self.game_id
                or previous['name'] != self.name
                or previous['slug'] != self.slug
            ):
                raise ValidationError('A saved territory cannot change its game, name, or slug.')
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'name' in update_fields:
            kwargs['update_fields'] = set(update_fields) | {'name_key'}
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Territories are structural map data and cannot be deleted individually.')

    def __str__(self):
        return self.name


class Capital(models.Model):
    territory = models.OneToOneField(
        Territory,
        on_delete=models.CASCADE,
        related_name='capital',
    )
    player = models.OneToOneField(
        GamePlayer,
        on_delete=models.CASCADE,
        related_name='capital',
    )
    health = models.PositiveSmallIntegerField(default=3)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(health__gte=0) & Q(health__lte=3),
                name='capital_health_between_0_and_3',
            ),
        ]

    @property
    def game(self):
        return self.territory.game

    def clean(self):
        super().clean()
        if self.health is not None and not 0 <= self.health <= 3:
            raise ValidationError({'health': 'Capital health must be between 0 and 3.'})
        if self.territory_id and self.player_id:
            territory = Territory.objects.filter(pk=self.territory_id).values('game_id', 'owner_id').first()
            player_game_id = GamePlayer.objects.filter(pk=self.player_id).values_list('game_id', flat=True).first()
            errors = {}
            if territory and player_game_id is not None and territory['game_id'] != player_game_id:
                errors['player'] = 'The player and capital territory must belong to the same game.'
            if territory and territory['owner_id'] != self.player_id:
                errors['territory'] = 'The capital territory must be owned by its player.'
            if errors:
                raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.territory_id and (
            Game.objects.filter(pk=self.territory.game_id, status=Game.COMPLETED).exists()
            or GameFinalization.objects.filter(game_id=self.territory.game_id).exists()
        ):
            raise ValidationError('Capitals cannot change during or after game finalization.')
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.player} capital at {self.territory}'


class TerritoryCaptureRight(models.Model):
    PENDING = 'pending'
    USED = 'used'
    STATUS_CHOICES = [(PENDING, 'Pending'), (USED, 'Used')]

    round = models.ForeignKey(Round, on_delete=models.PROTECT, related_name='capture_rights')
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='territory_capture_rights')
    player = models.ForeignKey(GamePlayer, on_delete=models.PROTECT, related_name='territory_capture_rights')
    sequence = models.PositiveSmallIntegerField()
    place = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING)
    territory = models.ForeignKey(
        Territory,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='capture_rights',
    )
    used_at = models.DateTimeField(null=True, blank=True)
    territory_score_before = models.IntegerField(null=True, blank=True)
    territory_score_after = models.IntegerField(null=True, blank=True)
    player_score_before = models.IntegerField(null=True, blank=True)
    player_score_after = models.IntegerField(null=True, blank=True)
    points_awarded = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ('round_id', 'sequence')
        constraints = [
            models.UniqueConstraint(fields=('round', 'sequence'), name='unique_capture_right_sequence'),
            models.UniqueConstraint(
                fields=('territory',),
                condition=Q(territory__isnull=False),
                name='territory_captured_by_one_right',
            ),
            models.CheckConstraint(
                condition=Q(sequence__gte=1, sequence__lte=3),
                name='capture_right_sequence_1_to_3',
            ),
            models.CheckConstraint(
                condition=Q(place__in=(1, 2)),
                name='capture_right_place_is_first_or_second',
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status='pending',
                        territory__isnull=True,
                        used_at__isnull=True,
                        territory_score_before__isnull=True,
                        territory_score_after__isnull=True,
                        player_score_before__isnull=True,
                        player_score_after__isnull=True,
                        points_awarded=0,
                    )
                    | Q(status='used', territory__isnull=False, used_at__isnull=False, points_awarded__gt=0)
                ),
                name='capture_right_status_matches_territory',
            ),
        ]

    def clean(self):
        super().clean()
        if self.round_id and self.game_id and self.round.game_id != self.game_id:
            raise ValidationError({'game': 'Capture right and round must belong to the same game.'})
        if self.player_id and self.game_id and self.player.game_id != self.game_id:
            raise ValidationError({'player': 'Capture right player must belong to the same game.'})
        if self.round_id and self.round.round_type != Round.CITY_CAPTURE:
            raise ValidationError({'round': 'Capture rights require a city-capture round.'})
        if self.round_id and self.round.status == Round.COMPLETED:
            expected_player_id = self.round.winner_id if self.place == 1 else self.round.runner_up_id
            if expected_player_id != self.player_id:
                raise ValidationError({'player': 'Capture right must belong to the player in its ranked place.'})
        if self.status == self.PENDING:
            if self.territory_id or self.used_at or self.points_awarded or any(
                value is not None
                for value in (
                    self.territory_score_before,
                    self.territory_score_after,
                    self.player_score_before,
                    self.player_score_after,
                )
            ):
                raise ValidationError('A pending capture right cannot have a territory or award.')
        elif self.status == self.USED:
            if not self.territory_id or not self.used_at:
                raise ValidationError({'territory': 'A used capture right needs a territory and timestamp.'})
            if self.territory.game_id != self.game_id or self.territory.owner_id != self.player_id:
                raise ValidationError({'territory': 'The captured territory must now be owned by this player in this game.'})
            if self.territory.score != self.territory_score_after:
                raise ValidationError({'territory_score_after': 'The captured territory must retain its recorded score.'})
            if self.territory_score_before is None or self.territory_score_after != self.territory_score_before + 1:
                raise ValidationError({'territory_score_after': 'Territory score must increase by exactly one.'})
            if self.points_awarded != self.territory_score_after:
                raise ValidationError({'points_awarded': 'Capture award must equal the territory score after capture.'})
            if self.player_score_before is None or self.player_score_after != self.player_score_before + self.points_awarded:
                raise ValidationError({'player_score_after': 'Player score snapshots must match the capture award.'})
        else:
            raise ValidationError({'status': 'Invalid capture right status.'})

    def save(self, *args, **kwargs):
        if self.game_id and GameFinalization.objects.filter(game_id=self.game_id).exists():
            raise ValidationError('Territory capture rights cannot change during or after game finalization.')
        if self.pk:
            previous = TerritoryCaptureRight.objects.filter(pk=self.pk).first()
            if previous:
                if previous.status != self.status and (previous.status, self.status) != (self.PENDING, self.USED):
                    raise ValidationError({'status': 'A capture right may only move pending → used.'})
                identity_fields = ('round_id', 'game_id', 'player_id', 'sequence', 'place')
                if any(getattr(previous, field) != getattr(self, field) for field in identity_fields):
                    raise ValidationError('A capture right cannot change its owner, round, or order.')
                if previous.status == self.USED:
                    raise ValidationError('A used capture right is immutable.')
        elif self.status != self.PENDING:
            raise ValidationError({'status': 'Capture rights must be created as pending.'})
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Capture rights are historical records and cannot be deleted.')

    def __str__(self):
        return f'Capture right {self.sequence} for Round {self.round_id}'


@receiver(m2m_changed, sender=Territory.neighbors.through)
def protect_territory_neighbors(sender, instance, action, reverse, model, pk_set, **kwargs):
    if action not in ('pre_add', 'pre_remove', 'pre_clear') or neighbor_updates_allowed():
        return
    if action == 'pre_add' and pk_set:
        if instance.pk in pk_set:
            raise ValidationError('A territory cannot neighbor itself.')
        if model.objects.filter(pk__in=pk_set).exclude(game_id=instance.game_id).exists():
            raise ValidationError('Neighbors must belong to the same game.')
    raise ValidationError('Change neighbors through the validated project map service.')


def territories_for_game(game):
    return Territory.objects.filter(game=game).order_by('slug')


def territories_for_player(player):
    return Territory.objects.filter(owner=player).order_by('slug')


def capital_for_player(player):
    return Capital.objects.select_related('territory', 'territory__game').filter(player=player).first()


class GameFinalization(models.Model):
    BONUS_PENDING = 'bonus_pending'
    COMPLETED_WINNER = 'completed_winner'
    COMPLETED_TIE = 'completed_tie'
    STATUS_CHOICES = [
        (BONUS_PENDING, 'Bonus pending'),
        (COMPLETED_WINNER, 'Completed with winner'),
        (COMPLETED_TIE, 'Completed tie'),
    ]

    REASON_UNIQUE_LEADER = 'unique_leader'
    REASON_BONUS_WINNER = 'bonus_winner'
    REASON_BONUS_QUESTION_LIMIT = 'bonus_question_limit'
    REASON_BONUS_BANK_EXHAUSTED = 'bonus_bank_exhausted'
    REASON_CHOICES = [
        (REASON_UNIQUE_LEADER, 'Unique leader'),
        (REASON_BONUS_WINNER, 'Bonus winner'),
        (REASON_BONUS_QUESTION_LIMIT, 'Bonus question limit without winner'),
        (REASON_BONUS_BANK_EXHAUSTED, 'Bonus question bank exhausted without winner'),
    ]

    game = models.OneToOneField(Game, on_delete=models.PROTECT, related_name='finalization')
    status = models.CharField(max_length=24, choices=STATUS_CHOICES)
    winner = models.ForeignKey(
        GamePlayer, null=True, blank=True, on_delete=models.PROTECT,
        related_name='game_finalizations_won',
    )
    reason = models.CharField(max_length=32, choices=REASON_CHOICES, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(status='bonus_pending', winner__isnull=True, completed_at__isnull=True)
                    | Q(status='completed_winner', winner__isnull=False, completed_at__isnull=False)
                    | Q(status='completed_tie', winner__isnull=True, completed_at__isnull=False)
                ),
                name='game_finalization_status_consistent',
            ),
        ]

    @property
    def is_completed(self):
        return self.status in (self.COMPLETED_WINNER, self.COMPLETED_TIE)

    def clean(self):
        super().clean()
        if self.winner_id and self.winner.game_id != self.game_id:
            raise ValidationError({'winner': 'The winner must belong to the finalized game.'})
        if self.status == self.BONUS_PENDING and self.reason:
            raise ValidationError({'reason': 'A pending bonus has no final reason yet.'})
        if self.status == self.COMPLETED_WINNER and not self.winner_id:
            raise ValidationError({'winner': 'A completed winner result needs a winner.'})
        if self.status == self.COMPLETED_TIE and self.winner_id:
            raise ValidationError({'winner': 'A completed tie cannot have a winner.'})

    def save(self, *args, **kwargs):
        if self.pk:
            previous = GameFinalization.objects.filter(pk=self.pk).first()
            if previous:
                if previous.game_id != self.game_id:
                    raise ValidationError('A finalization cannot move to another game.')
                if previous.is_completed:
                    raise ValidationError('A completed final result is immutable.')
                if self.status not in (self.BONUS_PENDING, self.COMPLETED_WINNER, self.COMPLETED_TIE):
                    raise ValidationError({'status': 'Invalid finalization status.'})
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('A game finalization is historical and cannot be deleted.')

    def __str__(self):
        return f'{self.status} for Game #{self.game_id}'


class GameFinalLeader(models.Model):
    finalization = models.ForeignKey(GameFinalization, on_delete=models.PROTECT, related_name='leaders')
    player = models.ForeignKey(GamePlayer, on_delete=models.PROTECT, related_name='final_leaderships')
    score_at_start = models.IntegerField()

    class Meta:
        ordering = ('player__player_order',)
        constraints = [
            models.UniqueConstraint(fields=('finalization', 'player'), name='unique_game_final_leader'),
            models.CheckConstraint(condition=Q(score_at_start__gte=0), name='final_leader_score_nonnegative'),
        ]

    def clean(self):
        super().clean()
        if self.player_id and self.finalization_id and self.player.game_id != self.finalization.game_id:
            raise ValidationError({'player': 'A final leader must belong to the finalized game.'})

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Initial final leaders are immutable.')
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Initial final leaders are historical records and cannot be deleted.')


class GameFinalStanding(models.Model):
    finalization = models.ForeignKey(GameFinalization, on_delete=models.PROTECT, related_name='standings')
    player = models.ForeignKey(GamePlayer, on_delete=models.PROTECT, related_name='final_standings')
    score = models.IntegerField()
    place = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ('place', 'player__player_order')
        constraints = [
            models.UniqueConstraint(fields=('finalization', 'player'), name='unique_game_final_standing'),
            models.CheckConstraint(condition=Q(score__gte=0), name='final_standing_score_nonnegative'),
            models.CheckConstraint(condition=Q(place__gte=1, place__lte=3), name='final_standing_place_one_to_three'),
        ]

    def clean(self):
        super().clean()
        if self.player_id and self.finalization_id and self.player.game_id != self.finalization.game_id:
            raise ValidationError({'player': 'A final standing must belong to the finalized game.'})

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('A persisted final standing is immutable.')
        self.full_clean(validate_constraints=False)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Final standings are historical records and cannot be deleted.')
