# Quiz Conquest

## Територии и карта (M04)

Всички игри използват една фиксирана проектна карта от 12 територии. Дефиницията е в `backend/games/map_definition.py`: списъкът `MAP_TERRITORIES` задава идентификаторите и имената, а `MAP_EDGES` задава неориентираните ребра, като всяко ребро присъства точно веднъж.

Териториите са: Скали (`skali`), Дунавия (`dunavia`), Житно поле (`zhitno-pole`), Левента (`leventa`), Балкания (`balkania`), Царево (`tsarevo`), Мадара (`madara`), Пеликания (`pelikaniya`), Калиакра (`kaliakra`), Средец (`sredets`), Езера (`ezera`) и Пирина (`pirina`).

Съседства:

- Скали—Дунавия, Дунавия—Житно поле, Житно поле—Левента, Левента—Балкания.
- Балкания—Царево, Царево—Мадара, Мадара—Пеликания, Пеликания—Калиакра.
- Калиакра—Средец, Средец—Езера, Езера—Пирина, Пирина—Скали.
- Допълнителни връзки: Скали—Левента, Левента—Мадара, Мадара—Средец и Средец—Скали.

Допустима тройка за столици е Дунавия, Балкания и Пеликания: трите територии са различни и няма ребро между никоя двойка.

`Territory.neighbors` пази симетрична връзка между териториите. `validate_map_definition()` проверява дефиницията, а `validate_game_map(game)` проверява, че една игра има точно този набор от имена, slug-ове и ребра. `apply_project_map_neighbors(game)` прилага ребрата след като кодът по инициализацията е създал дванадесетте записа; създаването на `Game` само по себе си не създава територии. Директните `neighbors.add()/remove()/clear()` операции се отказват; използвайте валидираната функция.

Имената се нормализират до Unicode NFC, премахват се крайните интервали и поредиците от whitespace стават единичен интервал. Запазва се изписването с главни/малки букви, но уникалността в рамките на игра се сравнява с Unicode `casefold()`. Slug-овете се подрязват и превръщат в малки букви; допустими са ASCII букви, цифри и единични тирета между тях. Име и slug могат да се повтарят в различни игри.

`Territory.save()`, `Capital.save()` и преместване на `GamePlayer` през `save()` валидират допустимите промени. Territory score е цяло число ≥ 0; Capital health е цяло число от 0 до 3. Базата налага уникалност на име и slug в игра, уникалните връзки за столица и ограниченията за score/health. Проверки за същата игра и съвпадение на собственик/столица се правят на приложно ниво. Вътрешни операции като `bulk_create`, `QuerySet.update/delete` и директен SQL не са публични входни точки и могат да заобиколят приложната валидация.

Изтриването на отделна Territory е отказано. Изтриването на игра изтрива нейните територии, съседства и столици; изтриване на GamePlayer премахва неговата столица и оставя териториите без собственик. Изтриването на Capital е допустимо. Липсваща столица се връща като `None` чрез `capital_for_player(player)` или `player.get_capital()` и не създава запис. Териториите се получават чрез `territories_for_game(game)`, `territories_for_player(player)` или `player.get_territories()`.

В Django Admin структурните полета на Territory и Capital са само за преглед; добавяне и изтриване са забранени. Score и health могат да се редактират и минават през валидирането на моделите. Няма Admin действие за стартиране на игра.

## Инициализация на игра (M05)

Изричната операция `games.initialization.initialize_game(game_or_id)` е единственият приложен път от `waiting` към `active`. Тя връща активирания `Game`; при отказ вдига `GameInitializationError`, чийто `.reason` съдържа причината: `game_not_found`, `game_not_waiting`, `invalid_players`, `territories_already_exist`, `capitals_already_exist`, `invalid_project_map`, `no_capital_triple`, `map_validation_failed`, `invalid_game_state`, `database_constraint` или `concurrent_access`. Пример за ръчно задействане от Django shell:

```python
from games.initialization import initialize_game

game = initialize_game(42)
```

Операцията изисква чакаща игра с точно трима активни участници, различни потребители, три различни разрешени цвята и неотрицателни резултати. Играта трябва да няма територии и столици, свързани с нея или участниците ѝ. Рундове не са пречка и не се променят.

Избираме случайно измежду всички тройки взаимно несъседни територии в `MAP_EDGES`, след което случайно разбъркваме и съпоставяме участниците с тях. Това позволява всяко валидно разпределение и не зависи от реда на записите. При липса на допустима тройка операцията се отказва.

В една транзакция операцията заявява прехода към `active`, създава териториите и съседствата, задава score 0, разпределя трите столици с health 3 и записва крайния статус. Всяка грешка връща цялата транзакция; частична карта не се поправя или изтрива. Повторно стартиране се отказва като `game_not_waiting`.

M03 чакалнята продължава да създава игри със статус `waiting`; добавянето на третия участник не инициализира играта автоматично. `Game.save()` отказва преход към `active`, а Admin не позволява ръчно добавяне и изтриване на Game. В чакаща игра Admin може да добавя, премахва и променя участници; формата за добавяне предлага само чакащи игри без map данни. След активация `GamePlayer.save()` отказва промяна на състава, `delete()` отказва премахване, а Admin прави полетата за състав само за преглед и скрива изтриването. Наличието на map данни пази тези ограничения и при бъдеща промяна на game status; инициализирана игра не може да се върне в `waiting` или да се изтрие. Резултатът на участник остава редактируем. `QuerySet.update/delete`, `bulk_create` и директният SQL са вътрешни операции и могат да заобиколят тези приложни проверки.

Проектът използва SQLite от `backend/config/settings.py` (`backend/db.sqlite3`). SQLite не прилага `select_for_update`; вместо това инициализацията първо прави условна атомарна промяна `waiting` → `active`, която сериализира записващите транзакции. Конкурентният опит се отказва като `game_not_waiting` или `concurrent_access`; транзакцията на неуспешния опит не оставя частични данни. Настройката е за един SQLite файл; не се заявява поддръжка на няколко бази.

## Числови рундове (M06)

Операциите са в `games.rounds` и променят данните в транзакция:

- `create_round(game_or_id)` създава следващия `pending` рунд и първия му въпрос, без да стартира срока.
- `start_round(round_or_id)` активира рунда и първия му въпрос за 10 секунди.
- `submit_answer(round_question_or_id, player_or_id, value)` приема едно цяло число от участник в текущия въпрос.
- `advance_round(round_or_id)` изрично обработва готовия въпрос. Той е готов, когато са отговорили всички негови участници или срокът е изтекъл. Ако е необходимо, операцията активира tie-break въпрос и връща активния рунд; иначе връща завършения рунд.

Например от Django shell, след M05 инициализация на игра:

```python
from games.rounds import create_round, start_round, submit_answer, advance_round

round = create_round(42)
question = start_round(round.pk)
for player_id, value in ((101, "184"), (102, "181"), (103, "190")):
    submit_answer(question.pk, player_id, value)
round = advance_round(round.pk)
```

За вход към следващия tie-break се използват `round.current_question` и същото `submit_answer`; `advance_round` се извиква отново след всички отговори или крайния срок. При отказ операциите вдигат `RoundOperationError`; `.reason` различава липсващ запис (`game_not_found`, `round_not_found`, `question_not_found`, `player_not_found`), невалиден вход (`invalid_input`) и невалидно състояние (`game_not_active`, `invalid_state`, `round_not_ready`, `deadline_closed`, `unfinished_round_exists`, `not_participant`, `already_answered`, `no_question_available`, `concurrent_access`). Например:

```python
from games.rounds import RoundOperationError, advance_round

try:
    round = advance_round(round_id)
except RoundOperationError as error:
    print(error.reason)  # напр. 'round_not_ready'
```

`Game.get_current_round()` връща най-големия номер. `Round.current_question` връща текущия `active` въпрос или последния, ако рундът е приключил. `RoundQuestion.remaining_time` връща оставащото време като `timedelta`. След повторно зареждане резултатът е в `Round.winner`, `Round.runner_up`, `Round.resolved_first`, `Round.resolved_second`, `Round.status`, `Round.completed_at` и `Round.completion_reason`. При непълно класиране липсващите места остават `None`; причините включват `insufficient_answers`, `question_limit`, `bank_exhausted`, `no_winner_question_limit` и `no_winner_bank_exhausted`.

Всяко `RoundQuestion` пази копие на текста и верния отговор, времевия прозорец, целевите места и участниците си. `RoundAnswer` пази подаденото число, абсолютната грешка и доверения timestamp с микросекундна точност. Приемат се цели числа в signed 32-bit диапазона. Точният tie-break сравнява първо абсолютното отклонение, после момента на приемане; при пълно равенство се създава нов въпрос само за изравнената група. Най-много три въпроса се задават в един рунд. Въпрос се счита за използван, когато е свързан с `RoundQuestion`, и не се повтаря в същата игра.

Изборът на отделен `RoundQuestion` ред запазва историята и снимката на всеки въпрос. Отхвърлената алтернатива беше да се подменя `Round.numeric_question` при tie-break: така биха се загубили въпросът, по който са подадени предишните отговори, и неговият верен отговор.

За конкурентни отговори SQLite не осигурява row lock чрез `select_for_update`. Всяка валидна заявка започва с условен no-op `UPDATE` на активния въпрос, преди да прочете състоянието му; това сериализира SQLite записвачите, без да променя данните. Уникалното ограничение в базата върху `(round_question, player)` е окончателната гаранция, че ще има най-много един приет отговор за участник и въпрос. Вторият конкурентен опит се връща като `already_answered` след вече записан отговор или `concurrent_access`, ако SQLite отказва операцията заради заключена база; в последния случай извикващият може да повтори опита. Това е тествано с два едновременни потока върху SQLite тестовата база.

## Завземане и точкуване на територии (M07)

След завършен `city_capture` рунд `Round.capture_rights` пази кой избира, поредността и броя избори. При 3 или повече свободни територии победителят получава две права, а вторият — едно, ако мястото му е определено. При две свободни победителят получава две; при една — едно. Затова `create_round()` записва `free_territories_at_start` преди началото, а числовият рунд изисква само първо място, когато свободните територии са една или две. Ако второто място остане неразрешено при 3+ територии, победителят пак получава двете си права, а останалите земи се запазват за следващия рунд.

За проверка на наличните цели и завземане използвайте:

```python
from games.territory_capture import available_territories, choose_territory

options = available_territories(game_or_id=42, player_or_id=101)
right = choose_territory(game_or_id=42, player_or_id=101, territory_or_id=options.first().pk)
```

`available_territories()` връща текущите свободни съседи на владенията и столицата на играча. Ако няма свободен съсед, връща всички свободни територии. `choose_territory()` проверява отново правото, реда, играта, съседството и свободния owner в транзакция; не разчита на предварително показания списък. Изборът е само на следващия участник според правата от последния завършен `city_capture`. Причините за отказ включват `game_not_active`, `no_capture_right`, `not_your_turn`, `territory_not_found`, `foreign_territory`, `territory_not_free`, `not_adjacent` и `concurrent_access`.

Победителят получава **5 точки** при приключване на рунда. Всяко завземане увеличава `Territory.score` с **1**; избирачът получава точки, равни на стойността на територията след увеличението, тоест `territory_score_before + 1`. При нова карта територията започва от 0, затова първото завземане носи 1 точка на играча и променя територийния score от 0 на 1. Формулата и стойностите преди/след се пазят в `TerritoryCaptureRight`; победната награда и score snapshot-ите са в `Round`. Пълната карта отказва следващ `create_round()` с `territories_exhausted`, без да променя `Game.status` от `active`.

Две системи, приложени върху една и съща последователност — победителят взема две нови територии (score 0→1 и 0→1), а вторият взема трета (0→1):

| Система | Награда за победа | Точки за завземане | Краен score на победителя | Краен score на втория |
|---|---:|---|---:|---:|
| Избрана | 5 | новият `Territory.score` след +1 | 7 | 1 |
| Фиксирана | 3 | +2 за всяка територия | 7 | 2 |

Избираме първата: победата е по-ценна от едно завземане, а завземането на вече по-ценна територия носи по-голям бонус, без да намалява резултата на друг играч. Реалните редове и snapshots за този пример се създават и проверяват в `games.tests.test_territory_capture.TerritoryCaptureTests.test_choice_order_eligibility_recalculation_scoring_and_following_round`.

След рунда следващ не може да се създаде, докато има pending право. Втората територия на победителя се валидира спрямо вече променената карта. След употреба на всички права, ако има свободна територия, следващият `city_capture` може да започне; рунд без победител не раздава точки или права и не пречи на следващия опит. Изборът сменя owner, увеличава двата score-а и маркира правото като използвано в една транзакция. Конкурентните избори започват с no-op `UPDATE` на играта, защото SQLite няма row lock, а уникалното ограничение върху избрания `territory` е допълнителната гаранция, че територията няма да бъде завзета два пъти. Тестовете проверяват едновременен избор на една свободна територия и едновременна употреба на последното право.

## Битки (M08)

`games.battles.create_battle(game, attacker, target, defender=None)` създава битка между атакуващия и собственика на избраната цел. След M09 операцията изисква активен етап и атакуващия от текущата му позиция. Играта трябва да е активна, картата да е пълна и валидна, да няма друг незавършен рунд или неизползвани права за територия. Целта трябва да е чуждо владение от същата игра и да граничи с поне едно владение на атакуващия. Защитникът се определя от текущия owner; подаден `defender` служи само за проверка и трябва да съвпада. Няма автоматичен избор на несъседна цел. Обикновена територия създава `battle`, а столица — `capital_attack`.

Изборният вход се приема чрез `games.rounds.submit_choice_answer(question, player, answer_option)`; числовият вход използва M06 `submit_answer`. И двата типа следват същите операции `start_round` и `advance_round`, два участника, срок от 10 секунди и най-много три въпроса за целия рунд. Един верен избор определя победителя. Два верни избора създават числов въпрос за същите двама играчи; нула верни създава нов изборен въпрос за тях. След първия числов въпрос остават само числови tie-break въпроси. Те сравняват близостта и времето, като класират само първото място. При липса на победител причината е `no_winner_question_limit` или `no_winner_bank_exhausted`; лимитът има предимство пред проверката на банката.

Пример с два верни избора и числово разрешаване:

```python
from games.battles import create_battle
from games.rounds import advance_round, start_round, submit_answer, submit_choice_answer
from games.stages import create_next_stage, get_game_progress

create_next_stage(game_id)
attacker_id = get_game_progress(game_id).next_attacker.pk
round = create_battle(game_id, attacker_id, target_territory_id)
question = start_round(round.pk)
submit_choice_answer(question.pk, attacker_id, correct_option_id)
submit_choice_answer(question.pk, defender_id, correct_option_id)
round = advance_round(round.pk)

question = round.current_question  # numeric, същата двойка участници
submit_answer(question.pk, attacker_id, 184)
submit_answer(question.pk, defender_id, 190)
round = advance_round(round.pk)
```

Представянето пази за всеки `RoundQuestion` отделен `question_type` и конкретна nullable връзка към `ChoiceQuestion` или `NumericQuestion`. Уникалните ограничения са условни за съответния модел, затова еднакви числови ID не смесват типовете. Записът отговор сочи към точно една стъпка; изборният отговор сочи и към snapshot ред за избраната опция. `RoundQuestion` пази копие на текста и верния числов отговор, а `RoundQuestionOption` — позицията, текста и верността на четирите избора. Така последователността и приетите отговори остават обясними дори ако първоначалната банка бъде редактирана.

При победа атакуващият в `battle` получава 5 точки за победа плюс новия `Territory.score`; целта сменя owner и score нараства с 1. Победилият защитник получава 5 точки, а територията остава същата. `capital_attack` дава 5 точки на победителя, без промяна на owner, score или връзките на столицата и без промяна на `Capital.health`. Рундът, наградата и евентуалната смяна на целта се записват в една транзакция. Ако owner вече не е записаният защитник, `advance_round` отказва с `RoundOperationError.reason == 'battle_target_changed'`; транзакцията връща крайния въпрос в активен статус и запазва по-рано приетите отговори.

## Етапи и ходове (M09)

`GameStage` пази етапите 1–6, а `GameStageTurn` пази три позиции и пермутацията от атакуващи за всеки етап. Един `Round.stage_turn` свързва най-много един действителен боен рунд с позицията. Редът се създава веднъж чрез `games.stages.create_next_stage(game)` и остава записан при повторни извиквания. Само последната позиция на активния етап може да създаде рунд; `create_battle` отказва друг атакуващ, връща същия рунд при повторен опит със същата цел и отказва опит да се подмени вече фиксираната цел.

`games.stages.get_game_progress(game)` възстановява фазата, етапа, позицията и следващия атакуващ от базата. В `conquest` фазата има свободна територия или неизпълнено право. При пълна карта и изпълнени права връща `attacks`; след 18 свързани приключени рунда връща `expected_final`. Незавършен кръгъл въпрос остава вътре в една позиция. Рунд без победител приключва позицията, а грешен вход, липсващ начален въпрос или rollback не я използва. Непоследователни планове и рундове водят до `GameStageOperationError.reason == 'inconsistent_state'`.

Примерно възстановяване на шестте подредби и всичките 18 позиции след играта:

```python
from games.models import GameStage
from games.stages import get_game_progress

for stage in GameStage.objects.filter(game_id=game_id).order_by('number'):
    order = list(stage.turns.order_by('position').values_list('attacker_id', flat=True))
    print(stage.number, order)

progress = get_game_progress(game_id)
print(progress.phase, progress.stage_number, progress.position, progress.next_attacker)
```

Позициите изпълняват точно по една атака от всеки играч на етап. `Round.number` продължава общата номерация, а `GameStage.number` и `GameStageTurn.position` са отделни броячи. Рунд без `stage_turn` остава исторически и не изпълнява позиция. Приключването на третата позиция и промяната на етапа се записват в същата транзакция; повторен опит не повтаря награда или ход.

## Backend

The backend is built with Django.

### Load the question bank

From the project root, run:

```bash
python backend/manage.py loaddata questions/question_bank.json
```

### Run backend tests

```bash
python backend/manage.py test accounts questions games
```
