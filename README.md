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
