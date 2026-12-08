import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('games', '0003_gameplayer_color_waitingroomentry'),
    ]

    operations = [
        migrations.CreateModel(
            name='Territory',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=120)),
                ('name_key', models.CharField(editable=False, max_length=255)),
                ('slug', models.SlugField(max_length=64)),
                ('score', models.IntegerField(default=0)),
                ('game', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='territories', to='games.game')),
                ('owner', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='owned_territories', to='games.gameplayer')),
                ('neighbors', models.ManyToManyField(blank=True, to='games.territory')),
            ],
            options={
                'ordering': ('game_id', 'slug'),
            },
        ),
        migrations.CreateModel(
            name='Capital',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('health', models.PositiveSmallIntegerField(default=3)),
                ('player', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='capital', to='games.gameplayer')),
                ('territory', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='capital', to='games.territory')),
            ],
        ),
        migrations.AddConstraint(
            model_name='territory',
            constraint=models.UniqueConstraint(fields=('game', 'name_key'), name='unique_territory_name_per_game'),
        ),
        migrations.AddConstraint(
            model_name='territory',
            constraint=models.UniqueConstraint(fields=('game', 'slug'), name='unique_territory_slug_per_game'),
        ),
        migrations.AddConstraint(
            model_name='territory',
            constraint=models.CheckConstraint(condition=models.Q(('score__gte', 0)), name='territory_score_nonnegative'),
        ),
        migrations.AddConstraint(
            model_name='capital',
            constraint=models.CheckConstraint(
                condition=models.Q(('health__gte', 0), ('health__lte', 3)),
                name='capital_health_between_0_and_3',
            ),
        ),
    ]
