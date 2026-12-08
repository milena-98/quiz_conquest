from django.contrib import admin

from .models import (
    Capital,
    Game,
    GameFinalization,
    GameFinalLeader,
    GameFinalStanding,
    GamePlayer,
    GameStage,
    GameStageTurn,
    Round,
    RoundAnswer,
    RoundQuestion,
    RoundQuestionOption,
    RoundQuestionParticipant,
    Territory,
    TerritoryCaptureRight,
)


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ('id', 'created_by', 'status', 'created_at', 'started_at', 'finished_at')
    list_filter = ('status', 'created_by')
    search_fields = ('created_by__username',)
    readonly_fields = ('status',)
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GamePlayer)
class GamePlayerAdmin(admin.ModelAdmin):
    list_display = ('game', 'user', 'player_order', 'score', 'is_active')
    list_filter = ('game', 'is_active')
    search_fields = ('user__username',)
    actions = None

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.game.has_initialized_state:
            fields = ['game', 'user', 'player_order', 'color', 'is_active']
            if obj.game.status == Game.COMPLETED or GameFinalization.objects.filter(
                game=obj.game,
                status=GameFinalization.BONUS_PENDING,
            ).exists():
                fields.append('score')
            return tuple(fields)
        return ()

    def has_delete_permission(self, request, obj=None):
        return not (obj and obj.game.has_initialized_state)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'game':
            kwargs['queryset'] = Game.objects.filter(
                status=Game.WAITING,
                territories__isnull=True,
            ).exclude(players__capital__isnull=False).distinct()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Round)
class RoundAdmin(admin.ModelAdmin):
    list_display = ('game', 'number', 'status', 'round_type', 'question_type', 'winner', 'runner_up', 'completion_reason')
    list_filter = ('status', 'round_type', 'question_type', 'game')
    search_fields = ('game__created_by__username',)
    actions = None

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.round_type in (Round.CITY_CAPTURE, Round.BATTLE, Round.CAPITAL_ATTACK, Round.BONUS):
            return tuple(field.name for field in self.model._meta.fields)
        return super().get_readonly_fields(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GameStage)
class GameStageAdmin(admin.ModelAdmin):
    list_display = ('game', 'number', 'status', 'created_at', 'completed_at')
    list_filter = ('status', 'number')
    readonly_fields = tuple(field.name for field in GameStage._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GameStageTurn)
class GameStageTurnAdmin(admin.ModelAdmin):
    list_display = ('stage', 'position', 'attacker', 'status', 'completed_at')
    list_filter = ('stage__game', 'stage__number', 'status')
    readonly_fields = tuple(field.name for field in GameStageTurn._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GameFinalization)
class GameFinalizationAdmin(admin.ModelAdmin):
    list_display = ('game', 'status', 'winner', 'reason', 'created_at', 'completed_at')
    list_filter = ('status', 'reason')
    readonly_fields = tuple(field.name for field in GameFinalization._meta.fields)
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GameFinalLeader)
class GameFinalLeaderAdmin(admin.ModelAdmin):
    list_display = ('finalization', 'player', 'score_at_start')
    readonly_fields = tuple(field.name for field in GameFinalLeader._meta.fields)
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GameFinalStanding)
class GameFinalStandingAdmin(admin.ModelAdmin):
    list_display = ('finalization', 'player', 'score', 'place')
    readonly_fields = tuple(field.name for field in GameFinalStanding._meta.fields)
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RoundAnswer)
class RoundAnswerAdmin(admin.ModelAdmin):
    list_display = ('round', 'player', 'selected_option', 'numeric_value', 'is_correct', 'points_awarded')
    list_filter = ('round__game', 'is_correct')
    search_fields = ('player__user__username',)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.round_question_id:
            return tuple(field.name for field in self.model._meta.fields)
        return super().get_readonly_fields(request, obj)


class RoundQuestionParticipantInline(admin.TabularInline):
    model = RoundQuestionParticipant
    extra = 0
    can_delete = False
    readonly_fields = ('player',)

    def has_add_permission(self, request, obj=None):
        return False


class RoundQuestionOptionInline(admin.TabularInline):
    model = RoundQuestionOption
    extra = 0
    can_delete = False
    readonly_fields = tuple(field.name for field in RoundQuestionOption._meta.fields)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(RoundQuestion)
class RoundQuestionAdmin(admin.ModelAdmin):
    list_display = ('round', 'sequence', 'question_type', 'status', 'target_place_start', 'target_place_end', 'activated_at', 'deadline_at')
    list_filter = ('status', 'question_type', 'game')
    search_fields = ('question_text_snapshot',)
    readonly_fields = tuple(field.name for field in RoundQuestion._meta.fields)
    inlines = (RoundQuestionParticipantInline, RoundQuestionOptionInline)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RoundQuestionOption)
class RoundQuestionOptionAdmin(admin.ModelAdmin):
    list_display = ('round_question', 'position', 'text_snapshot', 'is_correct_snapshot')
    list_filter = ('is_correct_snapshot',)
    search_fields = ('text_snapshot',)
    readonly_fields = tuple(field.name for field in RoundQuestionOption._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TerritoryCaptureRight)
class TerritoryCaptureRightAdmin(admin.ModelAdmin):
    list_display = ('round', 'sequence', 'place', 'player', 'status', 'territory', 'points_awarded')
    list_filter = ('game', 'status', 'place')
    search_fields = ('player__user__username', 'territory__name')
    readonly_fields = tuple(field.name for field in TerritoryCaptureRight._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Territory)
class TerritoryAdmin(admin.ModelAdmin):
    list_display = ('game', 'name', 'slug', 'owner', 'score', 'neighbor_names')
    list_filter = ('game', 'owner')
    search_fields = ('name', 'slug')
    readonly_fields = ('game', 'name', 'slug', 'owner', 'neighbors')
    fields = ('game', 'name', 'slug', 'owner', 'score', 'neighbors')
    actions = None

    @admin.display(description='Neighbors')
    def neighbor_names(self, territory):
        return ', '.join(territory.neighbors.order_by('slug').values_list('name', flat=True))

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = ['game', 'name', 'slug', 'owner', 'neighbors']
        if obj and (
            obj.game.status == Game.COMPLETED
            or GameFinalization.objects.filter(game=obj.game).exists()
        ):
            fields.append('score')
        return tuple(fields)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Capital)
class CapitalAdmin(admin.ModelAdmin):
    list_display = ('game', 'player', 'territory', 'health')
    list_filter = ('territory__game',)
    search_fields = ('player__user__username', 'player__user__email', 'territory__name', 'territory__slug')
    readonly_fields = ('game', 'player', 'territory')
    fields = ('game', 'player', 'territory', 'health')
    actions = None

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = ['game', 'player', 'territory']
        if obj and (
            obj.game.status == Game.COMPLETED
            or GameFinalization.objects.filter(game=obj.game).exists()
        ):
            fields.append('health')
        return tuple(fields)

    def has_delete_permission(self, request, obj=None):
        return False
