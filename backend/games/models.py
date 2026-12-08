from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q
from django.db.models.signals import m2m_changed
from django.dispatch import receiver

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
    CANCELLED = 'cancelled'

    STATUS_CHOICES = [
        (WAITING, 'Waiting'),
        (ACTIVE, 'Active'),
        (FINISHED, 'Finished'),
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
                    'game_id', 'user_id', 'color', 'player_order', 'is_active',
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


class Round(models.Model):
    PENDING = 'pending'
    OPEN = 'open'
    CLOSED = 'closed'
    EVALUATED = 'evaluated'

    ROUND_STATUS_CHOICES = [
        (PENDING, 'Pending'),
        (OPEN, 'Open'),
        (CLOSED, 'Closed'),
        (EVALUATED, 'Evaluated'),
    ]

    CHOICE = 'choice'
    NUMERIC = 'numeric'

    QUESTION_TYPE_CHOICES = [
        (CHOICE, 'Choice'),
        (NUMERIC, 'Numeric'),
    ]

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='rounds')
    number = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=ROUND_STATUS_CHOICES)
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
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['game', 'number'], name='unique_round_number_per_game'),
        ]
        ordering = ['game__id', 'number']

    def clean(self):
        super().clean()
        if self.number <= 0:
            raise ValidationError({'number': 'Round number must be greater than zero.'})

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


class RoundAnswer(models.Model):
    round = models.ForeignKey(Round, on_delete=models.CASCADE, related_name='answers')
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
    numeric_value = models.IntegerField(null=True, blank=True)
    is_correct = models.BooleanField(null=True, blank=True)
    points_awarded = models.IntegerField(default=0)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['round', 'player'], name='unique_round_answer_per_player'),
        ]
        ordering = ['round__game__id', 'round__number', 'player__player_order']

    def clean(self):
        super().clean()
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
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.player} capital at {self.territory}'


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
