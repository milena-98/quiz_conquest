from django.contrib import admin

from .models import Capital, Game, GamePlayer, Round, RoundAnswer, Territory


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ('id', 'created_by', 'status', 'created_at', 'started_at', 'finished_at')
    list_filter = ('status', 'created_by')
    search_fields = ('created_by__username',)


@admin.register(GamePlayer)
class GamePlayerAdmin(admin.ModelAdmin):
    list_display = ('game', 'user', 'player_order', 'score', 'is_active')
    list_filter = ('game', 'is_active')
    search_fields = ('user__username',)


@admin.register(Round)
class RoundAdmin(admin.ModelAdmin):
    list_display = ('game', 'number', 'status', 'question_type', 'choice_question', 'numeric_question')
    list_filter = ('status', 'question_type', 'game')
    search_fields = ('game__created_by__username',)


@admin.register(RoundAnswer)
class RoundAnswerAdmin(admin.ModelAdmin):
    list_display = ('round', 'player', 'selected_option', 'numeric_value', 'is_correct', 'points_awarded')
    list_filter = ('round__game', 'is_correct')
    search_fields = ('player__user__username',)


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

    def has_delete_permission(self, request, obj=None):
        return False
