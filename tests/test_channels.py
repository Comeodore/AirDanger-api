from datetime import timedelta

from test_pipeline import T0, make_ctx


WAR = "war_monitor"
KPSZSU = "kpszsu"
ROCKETS = "rocketskyiv"

# Names Kyiv, so it rings in an open window. A plain "Підлітають" is silent in any window and proves nothing.
FOLLOW_UP = "Підлітають до нас"


async def recorded(*posts):
    ctx = make_ctx()
    for minute, source, text in posts:
        await ctx.handle_message(source, text, T0 + timedelta(minutes=minute))
    return [(severity if pushed else "suppressed", text) for _, _, severity, text, pushed in ctx.db.pushes]


async def assert_siren(source, text):
    ctx = make_ctx()
    await ctx.handle_message(source, text, T0)
    assert ctx.db.pushes == [(source, "ballistic", "inbound", text, True)], text
    assert ctx.push.sent == [text], text


async def test_the_fastest_channel_wins_and_the_rest_are_one_stream():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Балістика на Київ", T0)
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики!", T0)
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики! Друга",
                             T0 + timedelta(seconds=20))
    await ctx.handle_message(ROCKETS, "Ще балістика", T0 + timedelta(seconds=118))
    assert ctx.push.sent == ["Балістика на Київ"]


async def test_a_siren_breaks_the_cooldown_a_warning_started():
    second = "‼️ Київ — спуск балістики! Друга"
    for warning, siren in (
        ((WAR, "🟣 Загроза балістики з Брянська. Увага."), (ROCKETS, "Ціль на Київ")),
        ((WAR, "☄ Вихід балістики Брянськ"), (KPSZSU, "Ракета на Київ!")),
        ((KPSZSU, "☄️ Загроза застосування балістичного озброєння з півночі."),
         (ROCKETS, "Балістика на Київ/передмістя.")),
    ):
        ctx = make_ctx()
        await ctx.handle_message(*warning, T0)
        await ctx.handle_message(*siren, T0 + timedelta(seconds=30))
        await ctx.handle_message(WAR, second, T0 + timedelta(seconds=45))
        assert [p[2:5] for p in ctx.db.pushes] == [
            ("warning", warning[1], True), ("inbound", siren[1], True), ("inbound", second, False),
        ], warning


async def test_escalation_can_be_switched_off():
    ctx = make_ctx(push_escalation=False)
    await ctx.handle_message(WAR, "🟣 Загроза балістики з Брянська. Увага.", T0)
    await ctx.handle_message(ROCKETS, "Ціль на Київ", T0 + timedelta(seconds=30))
    assert len(ctx.push.sent) == 1


async def test_war_monitor_launch_on_another_city_is_silent():
    for text in (
        "‼️ Одеса/Чорноморське — спуск балістики!",
        "‼️Харків — спуск балістики!",
        "☄ Дніпро балістика",
        "☄ БР далі Кривий Ріг",
    ):
        assert await recorded((0, WAR, text)) == [], text


async def test_war_monitor_suburbs_count_as_kyiv():
    for text in (
        "‼️ Київ Бровари — спуск балістики!",
        "❗️ 2х Циркони у напрямку Бровари/Київ",
        "❗️ 1х КР Циркон на Українка / Васильків",
        "☄ балістика через Полтавщину на Київщину",
    ):
        await assert_siren(WAR, text)


async def test_war_monitor_warns_for_every_ballistic_launch_site():
    for text in (
        "🟣 Загроза балістики з Брянська. Увага.",
        "🟣 Загроза балістики з Криму. Увага.",
        "🟣 Загроза балістики з Таганрога/Ростова. Увага.",
        "🟣 Загроза балістики зі Сходу.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert len(ctx.push.sent) == 1, text


WAR_PURPLE_FULL = (
    "🟣 Загроза балістики з Брянська. Увага.\n \n"
    "Імовірний пуск балістичних ракет комплексів «Іскандер» / С-400.\n"
    "або робота ворожої ППО С-300.\n\n"
    "Не знаходьтесь під відкритим небом — це небезпечно!"
)
WAR_MIG_TAKEOFF = (
    "🛫 Зліт МіГ-31К ВПС рф.\n\n"
    "МіГ-31К — носій гіперзвукової аеробалістичної ракети Х-47м2 комплексу "
    "\"Кинджал\", яка становить загрозу для всіх регіонів країни.\n\n@war_monitor"
)


async def test_war_monitor_full_warning_templates_pass_the_length_cap():
    for text, pushed in (
        (WAR_PURPLE_FULL, "🟣 Загроза балістики з Брянська"),
        (WAR_MIG_TAKEOFF, "🛫 Зліт МіГ-31К ВПС рф"),
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert ctx.push.sent == [pushed], text
        assert ctx.db.pushes == [(WAR, "ballistic", "warning", text, True)], text


async def test_war_monitor_long_launch_posts_are_still_capped():
    ctx = make_ctx()
    text = "‼️ Київ — спуск балістики! " + "Деталі згодом. " * 12
    await ctx.handle_message(WAR, text, T0)
    assert ctx.push.sent == []


async def test_war_monitor_drones_and_aftermath_are_silent():
    for text in (
        "⚠️ 10х БпЛА з Чернігівщини на Броварський район Київщини у напрямку Києва.",
        "🅿️ 1х реактивний БпЛА повз Бровари.",
        "💥 Київ та передмістя вибухи. Загроза балістики з Брянська триває.",
        "💥 Вибухи Дніпро, загроза балістики з Таганрогу триває",
        "📡 Обстановка станом на 00:00 03.07.26",
        "🟨 Ймовірність комбінованої атаки на низькому рівні.",
        "✈️ Активність тактичної авіації в акваторії Чорного моря.",
        "💣 Пуски КАБів у напрямку Херсон.",
    ):
        assert await recorded((0, WAR, text)) == [], text


async def test_a_far_oblast_town_does_not_wake_the_city():
    for source, text in (
        (ROCKETS, "Ще ціль на Білу Церкву"),
        (ROCKETS, "Летять на Фастів"),
        (WAR, "‼️ Біла Церква — спуск балістики!"),
        (KPSZSU, "🚀Швидкісна ціль на Кагарлик"),
    ):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, source, text))
        assert got == [("inbound", "Балістика на Київ")], text


async def test_a_launch_line_is_a_siren():
    for source, text in (
        (ROCKETS, "Знову є виходи з Брянська, слідкуємо"),
        (ROCKETS, "Вихід Цирконів з Курщини."),
        (ROCKETS, "Цикрони + С-400"),
        (ROCKETS, "Цикрони на Київ"),
        (WAR, "❗️ 2х Цирокни на Київ."),
        (WAR, "❗️ 2х КР Циркон з Міллерово у напрямку Київщини."),
        (WAR, "❗️ 2х Циркони у напрямку Київщини з Курьска"),
        (WAR, "❗️ Попередньо КР Циркон з Курщини у напрямку Києва."),
        (WAR, "❗️ 2х Циркони з Курська вектор Конотоп, далі Київщина"),
        (WAR, "❗️ 2х Циркони з Курська у напрямку Ніжин, далі Київщина"),
    ):
        await assert_siren(source, text)


async def test_what_rocketskyiv_calls_a_siren():
    for text in (
        "Ціль на Київ", "Цілі на Київ з Курська", "4 цілі на Київ", "Ціль на нас", "Ціль в бік Києва",
        "Ціль на Київ, балістика", "Цілі на Київ з Курська, балістика",
        "Швидкісна ціль з півдня курсом на Київ!", "🔴 Балістика на Київ!", "БАЛІСТИКА КИЇВ", "Циркони на Київ!",
        "Пуск балістики з Курська", "2 балістики з Брянська",
        "Балістика !!!", "Ще балістика", "Балістика + Циркони", "Ще Циркони", "Циркони", "Циркон", "циркон",
    ):
        await assert_siren(ROCKETS, text)


async def test_a_kyiv_channel_still_hears_launches_from_the_south():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Загроза Цирконів з Криму", T0)
    assert len(ctx.push.sent) == 1


async def test_drone_traffic_elsewhere_does_not_mute_another_channel():
    got = await recorded((0, ROCKETS, "Загроза балістики з Брянська"),
                         (1, WAR, "🅿️ 4х реактивних БпЛА у напрямку Одеса / порт."), (3, ROCKETS, FOLLOW_UP))
    assert got == [("warning", "Загроза балістики з Брянська"), ("inbound", FOLLOW_UP)]


async def test_an_all_clear_closes_the_window_for_every_channel():
    for opener in ((ROCKETS, "Загроза балістики з Брянська"), (WAR, "☄ Вихід у напрямку Києва")):
        for clear in ((ROCKETS, "Відбій"), (ROCKETS, "Вже все"), (WAR, "⚪️ Відбій загрози балістики.")):
            got = await recorded((0, *opener), (1, *clear), (3, ROCKETS, FOLLOW_UP))
            assert ("inbound", FOLLOW_UP) not in got, (opener, clear)


async def test_war_monitor_launch_opens_another_channels_bare_window():
    got = await recorded((0, WAR, "☄ Вихід у напрямку Києва"), (3, ROCKETS, FOLLOW_UP))
    assert got == [("inbound", "☄ Вихід у напрямку Києва"), ("inbound", FOLLOW_UP)]


async def test_all_clear_about_another_city_keeps_the_kyiv_window():
    got = await recorded((0, ROCKETS, "Загроза балістики з Брянська"),
                         (1, WAR, "⚪️ Відбій загрози БпЛА по Харкову."), (3, ROCKETS, FOLLOW_UP))
    assert got == [("warning", "Загроза балістики з Брянська"), ("inbound", FOLLOW_UP)]


async def test_nothing_in_the_air_is_silent_even_in_an_open_window():
    for source, text in (
        (ROCKETS, "Без виходів балістики на Київ."),
        (WAR, "Без виходів балістики на Київ."),
        (ROCKETS, "Наразі без пусків"),
        (ROCKETS, "Наразі без пусків на Київ"),
        (ROCKETS, "Балістики поки не видно"),
        (ROCKETS, "Поки цілей більше не видно"),
        (ROCKETS, "Нагадую, ціль може не фіксуватися"),
        (ROCKETS, "Київ - не спостерігається цілей."),
        (ROCKETS, "Понад 80 хвилин вже не спостерігається жодних цілей в області та Києві, "
                  "але тривогу потримаємо."),
        (ROCKETS, "Ворожі цілі в області не спостерігаються."),
    ):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, source, text))
        assert got == [("inbound", "Балістика на Київ")], (source, text)


async def test_a_launch_that_may_come_is_a_warning_not_a_siren():
    for text in ("Балістика ще може бути", "Може бути пуск на Київ", "Ще можуть бути пуски на Київ"):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, ROCKETS, text))
        assert got == [("inbound", "Балістика на Київ"), ("warning", text)], text


async def test_bryansk_continuations_stay_inbound_inside_context():
    for text in ("З Брянська летять також", "Ще з Брянська", "Ще ціль з Брянська"):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, ROCKETS, text))
        assert got == [("inbound", "Балістика на Київ"), ("inbound", text)], text


async def test_a_war_monitor_launch_without_kyiv_is_a_warning():
    for text in (
        "❗️ Вихід Циркону з Курьска",
        "❗️ вихід ймовірно КР Циркон з Курщини",
        "☄ Вихід балістики Брянськ",
        "☄ Вихід Балістики через Білорусь, Гомель",
        "☄ Вихід балістики Смоленськ",
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text


async def test_belarus_alone_is_not_a_launch_site():
    for text in (
        "❗️ 2х Циркони у напрямку Білорусі ? з Міллєрово",
        "❗️ 2х Циркони локаційно втрачено над Білоруссю.",
        "☄ Вихід балістики Гомель на Чернігів",
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert ctx.db.pushes == [], text


async def test_s400_working_kyiv_oblast_is_inbound_not_a_warning():
    await assert_siren(WAR, "По Київщині відпрацювання С-400 з Брянщини.")


async def test_a_bare_second_launch_from_monitor_stays_silent():
    got = await recorded((0, WAR, "☄ Вихід у напрямку Києва"), (3, WAR, "☄ Другий вихід"))
    assert got == [("inbound", "☄ Вихід у напрямку Києва")]


async def test_a_marker_variant_still_alerts_via_the_text_pipeline():
    await assert_siren(WAR, "‼ Київ — спуск балістики!")


async def test_a_kyiv_district_counts_as_naming_kyiv():
    for text in ("Спуск на Позняки", "Циркон на Троєщину", "Балістика на Оболонь"):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.db.pushes[0][2] == "inbound", text


FORECASTS = (
    "Є попередження про можливе застосування балістики протягом ночі",
    "На цю ніч також діє підвищена загроза по балістиці та Цирконах, "
    "якщо вночі не відстріляються — на наступну ніч таке саме",
    "Також готується балістика по Києву/агломерації протягом ночі",
    "Сьогодні вночі останні 24 години на балістику від «вагомого» джерела.",
    "Де-факто атака вже розпочата, реактивні дрони атакують Київщину, після 00:10 полетить балістика.",
    "Цю ніч — балістика.",
    "Наступна ніч — циркони.",
    "У ніч на суботу балістика.",
    "Завтра балістика, ГУР.",
)


async def test_a_forecast_is_a_warning_that_opens_no_window():
    for text in FORECASTS:
        got = await recorded((0, ROCKETS, text), (4, ROCKETS, FOLLOW_UP))
        assert got == [("warning", text)], text


async def test_a_forecast_does_not_carry_a_donetsk_wave_onto_kyiv():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, FORECASTS[1], T0)
    await ctx.handle_message(
        ROCKETS, "4-5 їх. Покидають нас в напрямку Житомира.", T0 + timedelta(minutes=1))
    await ctx.handle_message(
        ROCKETS,
        "Ще з Донецька вилетіли до нас до 5шт. Ці з високою долею ймовірності "
        "будуть на Київ летіть(як мінімум маршрут звичний зараз).",
        T0 + timedelta(minutes=3))
    assert ctx.push.sent == [FORECASTS[1]]


async def test_another_weapon_closes_the_ballistic_window():
    for text in (
        "Це реактивні Шахеди",
        "Ще з Донецька вилетіли до нас до 5шт.",
        "Попередньо, пуски ракет із ТУшок",
        "Пуски Калібрів",
        "Ще пуски Калібрів",
        "Новий підлітає до Троєщини",
        "Новий підлітає до Броварів",
        "Заходить на правий берег Києва.",
        "Заходить в Київ по Дніпру.",
        "Перший наближається до Вишгорода.",
        "Курс на Бортничі",
        "Другий повторює курс попереднього",
    ):
        got = await recorded((0, ROCKETS, "Загроза балістики з Брянська"), (1, ROCKETS, text),
                             (4, ROCKETS, FOLLOW_UP))
        assert got == [("warning", "Загроза балістики з Брянська")], text


async def test_a_western_bearing_does_not_close_the_window():
    got = await recorded((0, ROCKETS, "Загроза балістики з Брянська"), (1, ROCKETS, "Ще цілі із заходу"),
                         (4, ROCKETS, FOLLOW_UP))
    assert got == [("warning", "Загроза балістики з Брянська"), ("inbound", FOLLOW_UP)]


TRACKED_TARGETS = (
    "Є ціль, центр!",
    "Лишається остання ціль, на Оболонь/Трою.",
    "Збиття цілі.",
    "Мимо дали. Назад ціль вилізла на Видубичі.",
    "Ціль втрачено над Русанівкою.",
    "Перша ціль наближається, йдуть парами по 2.",
)


async def test_a_bare_target_needs_a_ballistic_window():
    for text in TRACKED_TARGETS:
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, "Герань-5 в бік Київщини.", T0)
        await ctx.handle_message(ROCKETS, text, T0 + timedelta(minutes=2))
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_a_bare_target_rides_a_ballistic_window():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Загроза балістики з Брянська.", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(ROCKETS, "Ще ціль на Бориспіль.",
                             T0 + timedelta(minutes=2))
    assert ctx.push.sent == ["Ще ціль на Бориспіль."]
    assert ctx.db.pushes[-1] == (
        ROCKETS, "ballistic", "inbound", "Ще ціль на Бориспіль.", True,
    )


async def test_prose_targets_are_not_launches_even_in_an_open_window():
    for text in (
        "Робота наших систем Patriot по ворожим цілям 2 липня 2026.",
        "За попередніми даними - повітряні цілі знищені.",
        "Щонайменше 3 ракети збито Петріотом.",
        "Головна ціль цього удару - зрозуміти місце розташування систем ПРО Києва.",
        "Ціль реактивних дронів - витрата засобів ППО.",
        "Просто літають і шукають собі цілі.",
    ):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, ROCKETS, text))
        assert got == [("inbound", "Балістика на Київ")], text


async def test_a_target_that_names_no_kyiv_is_silent_even_in_an_open_window():
    for text in (
        "З Черкащини ще 2 летять, ймовірно через них досі тримають тривогу",
        "З Чернігівщини ще летять",
        "Ще ціль повз Чернігівщину",
        "Ціль на Сумщині",
        "Ціль на Кременчук, не до нас",
        "Без фіксації цілей",
        "Підлітають",
        "Ще 2 летять",
        "Ще пуски",
        "Ще можуть бути пуски, поки не висовуйтеся",
    ):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, ROCKETS, text))
        assert got == [("inbound", "Балістика на Київ")], text


async def test_a_salvo_closing_in_is_still_ballistic():
    ctx = make_ctx()
    await ctx.handle_message(
        ROCKETS, "Повторні залпи балістики та цирконів на Київ, перші наближаються.", T0)
    assert ctx.db.pushes[0][2] == "inbound"


async def test_a_launch_noun_arms_but_the_verb_does_not():
    for text, follow_up in (
        ("Ще пуски з Брянська", [("inbound", "Ще пуски з Брянська")]),
        ("Ще пуски на Троєщину", [("inbound", "Ще пуски на Троєщину")]),
        ("МакДональдс на Петра Григоренкa, правда що в паркінг не пускали?", []),
        ("На Троєщині в паркінг не пускали?", []),
    ):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, ROCKETS, text))
        assert got == [("inbound", "Балістика на Київ"), *follow_up], text


async def test_a_weapon_that_has_flown_stays_a_siren():
    for text in ("Балістика полетіла", "Полетіли 2 балістики з Брянська"):
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, text, T0)
        assert ctx.db.pushes[0][2] == "inbound", text


async def test_a_weapon_that_will_come_is_a_warning_that_opens_the_window():
    ctx = make_ctx()
    await ctx.handle_message(
        ROCKETS, "Реагуємо, циркони і балістика зараз буде.", T0)
    assert [p[2] for p in ctx.db.pushes] == ["warning"]
    await ctx.handle_message(ROCKETS, "Ракета на Київ!", T0 + timedelta(minutes=2))
    assert [p[2] for p in ctx.db.pushes] == ["warning", "inbound"]


async def test_a_live_call_that_says_will_stays_a_siren():
    for text in (
        "ще 2 циркони будуть на/повз київ",
        "Друга слідом пішла. Перша зараз уже буде на спуск.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["inbound"], text


ABSENT_THREAT = (
    "Загроза балістики відсутня.\n\nВорожі цілі в області не спостерігаються.",
    "Відсутня загроза по балістиці зараз.\n\nВорожі цілі в області не спостерігаються.",
)


async def test_an_absent_threat_is_an_all_clear_not_a_warning():
    for text in ABSENT_THREAT:
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, "Загроза балістики з Курська.", T0)
        await ctx.handle_message(ROCKETS, text, T0 + timedelta(minutes=21))
        assert ctx.push.cleared == [text], text
        assert [p[2] for p in ctx.db.pushes] == ["warning", "clear"], text


async def test_a_bare_target_over_kyiv_rides_the_context():
    for text in (
        "Лівий берег - підлітає",
        "Летить на Центр",
        "Жуляни - підлітають",
        "Летять сюди",
        "Летять низько над містом",
        "З Брянська летять також",
        "Підлітають до Борисполя",
    ):
        got = await recorded((0, ROCKETS, "Балістика на Київ"), (4, ROCKETS, text))
        assert got == [("inbound", "Балістика на Київ"), ("inbound", text)], text


async def test_declined_suburb_names_count_as_kyiv():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(ROCKETS, "Ще 2 ракети по Борисполю.",
                             T0 + timedelta(minutes=3))
    assert ctx.db.pushes[-1][2:5] == ("inbound", "Ще 2 ракети по Борисполю.", True)
    for text in ("Дрон біля Ірпеня.", "Бандеролі в бік Обухова.",
                 "Шахед над Голосієвом", "Реактивний над Харківським масивом"):
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, text, T0)
        assert ctx.sky.other_live(T0), text


async def test_kpszsu_missile_on_kyiv_is_a_launch():
    for text in ("Ракета на Київ!", "Ракета через Київщину!", "🚀 Київ в укриття - ракета."):
        await assert_siren(KPSZSU, text)


async def test_a_kpszsu_launch_without_kyiv_is_a_warning():
    text = "🚀Вихід балістики з Брянська!"
    assert await recorded((0, KPSZSU, text)) == [("warning", text)]


async def test_kpszsu_north_and_unnamed_ballistic_threats_are_quiet_warnings():
    for text in (
        "☄️ Загроза застосування балістичного озброєння з півночі.",
        "☄️ Загроза застосування балістичного озброєння з північного сходу!",
        "☄️ Загроза застосування балістичного озброєння з північно-східного напрямку.",
        "☄️ Загроза балістики (північ)",
        "☄️ Загроза застосування балістичного озброєння з півночі, сходу та південного сходу!",
        "☄️ Загроза застосування балістичного озброєння з курська та півдня.",
        "☄️ Загроза застосування балістичного озброєння з Вороніжа",
        "☄️ Загроза застосування балістичного озброєння",
        "Загроза застосування балістичного озброєння.",
        "☄️ Загроза застосування балістичного озброєння для північних, центральних та східних областей!",
        "☄️ Загроза застосування балістичного озброєння для центральних областей.",
        "☄️ Загроза застосування балістичного озброєння для південних і центральних областей!",
        "☄️ Загроза застосування балістичного озброєння в північних областях.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [text], text
        assert ctx.db.pushes[0][2] == "warning", text


async def test_voronizh_is_a_launch_site_only_as_an_origin():
    for text in ("Загроза балістики з Вороніжа", "☄ Вихід балістики з Вороніжа"):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text
    # The town in Sumy oblast.
    for text in (
        "🏍 Сумщина: реактивний БпЛА повз Вороніж ➡️ у західному напрямку",
        "🚀Балістична ракета через Вороніж!",
        "🚀Балістична ракета повз Вороніж курсом на захід.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.db.pushes == [], text


async def test_kpszsu_south_east_and_regional_threats_stay_silent():
    for text in (
        "☄️ Загроза застосування балістичного озброєння з півдня.",
        "☄️ Загроза застосування балістичного озброєння зі сходу.",
        "☄️ Загроза застосування балістичного озброєння з південно-східного напрямку.",
        "☄️ Загроза балістики (південь)",
        "☄️ Загроза застосування балістичного озброєння з Криму.",
        "☄️ Загроза застосування балістичного озброєння з міллірево.",
        "☄️ Загроза застосування балістичного озброєння для Сумської області.",
        "☄️ Харківська область - загроза застосування балістичного озброєння!",
        "☄️ Загроза застосування балістичного озброєння в областях де оголошена повітряна тривога.",
        "☄️ Загроза застосування балістичного озброєння для південних та східних областей!",
        "☄️ Загроза застосування балістичного озброєння для північно-східних областей.",
        "☄️ Загроза застосування балістичного озброєння з північного сходу для Харківської області.",
        "☄️ Загроза застосування балістичного озброєння для північних областей: Сумщина, Чернігівщина.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_kpszsu_missiles_on_a_cruise_route_stay_silent():
    for text in (
        "🚀Ракети повз Бориспіль на Київ.",
        "🚀Ракети в р-ні. Баришівки західним курсом на Київ.",
        "🚀Ракета пройшла через Київщину у напрямку Житомира.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [], text


CRUISE_POST = "❗️ 1 група КР Калібр повз Богуслав заходить на Обухівський район Київщини"


async def test_kpszsu_missile_is_dropped_while_cruise_leads():
    ctx = make_ctx()
    await ctx.handle_message(WAR, CRUISE_POST, T0)
    await ctx.handle_message(KPSZSU, "Ракета на Київ!", T0 + timedelta(seconds=20))
    assert ctx.push.sent == []


async def test_a_ballistic_or_an_all_clear_ends_the_lead_of_a_cruise_missile():
    for source, text in ((ROCKETS, "Загроза балістики з Брянська"), (WAR, "⚪️ Відбій")):
        got = await recorded((0, WAR, CRUISE_POST), (1, source, text), (4, KPSZSU, "Ракета на Київ!"))
        assert got[-1:] == [("inbound", "Ракета на Київ!")], text


async def test_kpszsu_missile_is_dropped_after_its_own_kh22_kh32():
    for mention, text in (
        ("🚀Загроза застосування ракет Х-22/32 із літаків Ту-22М3 з північного напрямку",
         "🚀Ще ракета на Київщину"),
        ("✈ Ту-22М3 на пускових рубежах! Висока вірогідність пусків ракет Х-22/32!",
         "🚀Ракета курсом на Київщину"),
        ('✈ Зліт ще 2-х бортів Ту-22 із аеродрому "Оленья". Існує загроза пусків ракет X-32',
         "🚀Ракети на Київщину з півночі!"),
    ):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, mention, T0)
        await ctx.handle_message(KPSZSU, text, T0 + timedelta(minutes=5))
        assert ctx.push.sent == [], (mention, text)


async def test_kpszsu_missile_ignores_kh22_kh32_named_by_other_channels():
    for source, mention, text in (
        (ROCKETS, "2-4 ракети Х-22 на Наливайківку.", "🚀Ракета курсом на Київщину"),
        (ROCKETS, "X-22 повз Білорусь на Наливайківку.", "🚀Ракети на Київщину з півночі!"),
        (WAR, "❗️ 2х Х-32 повз Чернігів далі на Київське водосховище",
         "🚀Ракети через Чернігівщину на Київщину!"),
    ):
        ctx = make_ctx()
        await ctx.handle_message(source, mention, T0)
        await ctx.handle_message(KPSZSU, text, T0 + timedelta(seconds=60))
        assert ctx.push.sent == [text], (mention, text)


async def test_kpszsu_ballistic_still_pushes_after_kh22():
    for text, severity in (
        ("🚀Балістика на Київ!", "inbound"),
        ("☄️ Загроза застосування балістичного озброєння з півночі.", "warning"),
    ):
        ctx = make_ctx()
        await ctx.handle_message(
            KPSZSU, "✈ Ту-22М3 на пускових рубежах! Висока вірогідність пусків ракет Х-22/32!",
            T0)
        await ctx.handle_message(KPSZSU, text, T0 + timedelta(seconds=60))
        assert ctx.push.sent == [text], text
        assert ctx.db.pushes[0][2] == severity, text


async def test_cruise_missiles_never_push():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Увага! Йдуть Іскандери крилаті схоже. До 5 штук!", T0)
    await ctx.handle_message(ROCKETS, "Бровари, Київ, Бориспіль - увага по КР.",
                             T0 + timedelta(seconds=130))
    assert ctx.push.sent == []


async def test_launches_aimed_away_from_kyiv_stay_silent():
    for source, text in (
        (KPSZSU, "🚀Швидкісна ціль у напрямку Сум з Курської області."),
        (WAR, "☄ Вихід балістики з Бєлгорода"),
        (WAR, "☄ціль на Охтирку з Бєлгорода"),
        (KPSZSU, "Цілі на Київщині на/повз Бородянку південно-західним курсом."),
    ):
        ctx = make_ctx()
        await ctx.handle_message(source, text, T0)
        assert ctx.push.sent == [], text


async def test_a_running_tally_of_the_salvo_is_not_a_launch():
    for text in (
        "По Києву запустили на цю хвилину 10 Цирконів / Онікс-М та 6 Іскандер / С-400",
        "За сьогодні по Києву 8 балістичних ракет",
        "За цю ніч на Київ 12 Цирконів та 4 Іскандери",
        "За добу по Київщині 6 балістик",
        "Підсумок: по Києву 10 Цирконів",
        "З початку атаки на Київ вже 14 балістичних",
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text
    ctx = make_ctx()
    await ctx.handle_message(
        WAR, "По Києву запустили на цю хвилину 10 Цирконів / Онікс-М та 6 Іскандер / С-400", T0)
    await ctx.handle_message(WAR, "Ще Онікс / Циркон у напрямку Обухів",
                             T0 + timedelta(seconds=10))
    assert ctx.push.sent == ["Ще Онікс / Циркон у напрямку Обухів"]


async def test_talk_of_the_remaining_stock_is_not_a_launch():
    for source, text in (
        (ROCKETS, "Ворог вистрілив всі Циркони з попередження, лишається лише "
                  "орієнтовно 12 Іскандерів у запасі в Брянську."),
        (ROCKETS, "Ворог вистрілив всі Циркони, лишається 12 Іскандерів у Брянську."),
        (ROCKETS, "Весь запас балістики відстріляли."),
        (ROCKETS, "2-4 Цирконів. 6 С-400.  Іскандери в запасі тримають."),
        (ROCKETS, "По нашому регіону кинули близько 10 балістичних ракет, "
               "ви самі розумієте - це не весь запас."),
    ):
        ctx = make_ctx()
        await ctx.handle_message(source, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Пішли Іскандери з Брянска !!!", T0)
    await ctx.handle_message(ROCKETS, "спуск 2-4 ракет!", T0 + timedelta(seconds=111))
    assert ctx.push.sent == ["Пішли Іскандери з Брянска !!!", "спуск 2-4 ракет!"]


async def test_a_live_call_on_a_named_night_stays_a_siren():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Ця ніч гаряча, балістика летить на Київ", T0)
    assert [p[2] for p in ctx.db.pushes] == ["inbound"]


ROCKETS_INTEL_WARNINGS = (
    "48 США балістика.",
    "48 годин США балістика.",
    "48 годин США.",
    "24 США.",
    "72 години ГУР.",
    "48 годин(ГУР)\n72 години(США)\n\nБалістика + калібри.",
    "ГУР попереджає про удар цієї ночі.",
    "Ця ніч, балістика, США.",
    "Чергові 48 годин зранку отримали від США. \n\n"
    "Ризик обстрілу американці відмітили як дуже високий.",
    "Останні 24 години спливають в цю ніч.",
    "‼️ Відмічена підготовка до запуску ракет з Брянської та Курської областей.",
    "⏱ За інформацією розвідки, активність балістичних установок ми очікуємо після ~01:30.",
    "‼️Увага, протягом ночі очікуються масовані удари по столиці.",
    "Вітаю, працюємо штатно. \n\nВорог готує масований удар по всій території України, "
    "в планах ворога застосування щонайменше 15 балістичних ракет по нашому регіону.",
    "Розвідспільнота США попереджає про масований обстріл ЗОКРЕМА Київського регіону "
    "у наступні 72 години.",
    "фіксуємо перші дії ворога, які вказують на підготовку до масованого комбінованого удару "
    "цієї ночі.\n\n❗️з 22:30 вводимо на каналі статус підвищеної ракетної небезпеки.",
)


ROCKETS_NOT_A_WARNING = (
    "✅ Попередження про будь які атаки відсутні станом на цей вечір.",
    "Думаю… тепер попередження себе вичерпало.",
    "Ви все чуєте, ви були попереджені. \n\nБʼють по передмістю Києва.",
    "Масованої супер-пупер атаки не було.",
    "Ворог вистрілив всі Циркони з попередження, лишається лише орієнтовно "
    "12 Іскандерів у запасі в Брянську.",
    "❗️Надійшло попередження на найближчі 48 годин. \n\n"
    "Під загрозу підпадають Полтавщина і Кривий Ріг.",
)


async def test_a_rocketskyiv_intel_warning_opens_no_window():
    for text in ROCKETS_INTEL_WARNINGS:
        got = await recorded((0, ROCKETS, text), (4, ROCKETS, FOLLOW_UP))
        assert got == [("warning", text)], text


async def test_a_live_call_that_quotes_intel_is_a_siren():
    for text in ("ГУР: балістика летить на Київ!", "За даними розвідки, вихід балістики на Київ"):
        await assert_siren(ROCKETS, text)


async def test_rocketskyiv_intel_news_that_is_not_a_warning_stays_silent():
    for text in ROCKETS_NOT_A_WARNING:
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, text, T0)
        assert ctx.push.sent == [], text


TOLD_YOU_SO = (
    (ROCKETS, "Криють балістикою. Я вас попереджав про 72 години."),
    (ROCKETS, "Я вас попереджав про 72 години."),
    (ROCKETS, "Ми ж вас попереджали: балістика на Київ."),
    (WAR, "‼️ Київ — спуск балістики! Ми попереджали."),
    (KPSZSU, "Ракета на Київ! Я попереджала."),
)


async def test_a_told_you_so_is_commentary_on_every_channel():
    for channel, text in TOLD_YOU_SO:
        ctx = make_ctx()
        await ctx.handle_message(channel, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_a_warning_from_someone_else_is_not_a_told_you_so():
    for text in ("ГУР попереджає про удар цієї ночі.",
                 "Розвідка попереджала про удар цієї ночі."):
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text
