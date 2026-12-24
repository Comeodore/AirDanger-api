from datetime import timedelta

from test_pipeline import T0, make_ctx


NEBO = "kyiv_nebo"
WAR = "war_monitor"
KPSZSU = "kpszsu"
ROCKETS = "rocketskyiv"


async def test_the_fastest_channel_wins_and_the_rest_are_one_stream():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики!", T0)
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики! Друга",
                             T0 + timedelta(seconds=20))
    await ctx.handle_message(NEBO, "Ще балістика", T0 + timedelta(seconds=118))
    assert ctx.push.sent == ["Балістика на Київ"]


async def test_a_launch_is_still_announced_after_the_burst_ends():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики!", T0)
    await ctx.handle_message(NEBO, "Балістика на Київ", T0 + timedelta(seconds=121))
    assert len(ctx.push.sent) == 2


async def test_a_launch_breaks_the_cooldown_a_warning_started():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(WAR, "🟣 Загроза балістики з Брянська. Увага.", T0)
    await ctx.handle_message(NEBO, "Ціль на Київ", T0 + timedelta(seconds=30))
    assert len(ctx.push.sent) == 2
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики! Друга",
                             T0 + timedelta(seconds=45))
    assert len(ctx.push.sent) == 2


async def test_escalation_can_be_switched_off():
    ctx = make_ctx(push_warnings=True, push_escalation=False)
    await ctx.handle_message(WAR, "🟣 Загроза балістики з Брянська. Увага.", T0)
    await ctx.handle_message(NEBO, "Ціль на Київ", T0 + timedelta(seconds=30))
    assert len(ctx.push.sent) == 1


async def test_war_monitor_launch_on_kyiv_pushes():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики!", T0)
    assert ctx.push.sent == ["‼️ Київ — спуск балістики!"]


async def test_war_monitor_launch_on_another_city_is_silent():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "‼️ Одеса/Чорноморське — спуск балістики!", T0)
    await ctx.handle_message(WAR, "‼️Харків — спуск балістики!", T0)
    await ctx.handle_message(WAR, "☄ Дніпро балістика", T0)
    await ctx.handle_message(WAR, "☄ БР далі Кривий Ріг", T0)
    assert ctx.push.sent == []


async def test_war_monitor_suburbs_count_as_kyiv():
    for text in (
        "‼️ Київ Бровари — спуск балістики!",
        "❗️ 2х Циркони у напрямку Бровари/Київ",
        "❗️ 1х КР Циркон на Українка / Васильків",
        "☄ балістика через Полтавщину на Київщину",
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert ctx.push.sent == [text], text


async def test_war_monitor_warns_for_every_ballistic_launch_site():
    for text in (
        "🟣 Загроза балістики з Брянська. Увага.",
        "🟣 Загроза балістики з Криму. Увага.",
        "🟣 Загроза балістики з Таганрога/Ростова. Увага.",
        "🟣 Загроза балістики зі Сходу.",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert len(ctx.push.sent) == 1, text


async def test_war_monitor_warning_push_is_cut_to_the_first_sentence():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        WAR,
        "🟣 Загроза балістики з Криму. Увага. Імовірний пуск ракет системи "
        "«Іскандер», або робота ворожої ППО С-300/С-400.",
        T0,
    )
    assert ctx.push.sent == ["🟣 Загроза балістики з Криму"]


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
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert ctx.push.sent == [pushed], text
        assert ctx.db.pushes == [(WAR, "ballistic", "warning", text, True)], text


async def test_war_monitor_long_launch_posts_are_still_capped():
    ctx = make_ctx()
    text = "‼️ Київ — спуск балістики! " + "Деталі згодом. " * 12
    await ctx.handle_message(WAR, text, T0)
    assert ctx.push.sent == []


async def test_war_monitor_drones_and_aftermath_never_push():
    ctx = make_ctx()
    for text in (
        "⚠️ 10х БпЛА з Чернігівщини на Броварський район Київщини у напрямку Києва.",
        "🅿️ 1х реактивний БпЛА повз Бровари.",
        "💥 Київ та передмістя вибухи. Загроза балістики з Брянська триває.",
        "📡 Обстановка станом на 00:00 03.07.26",
        "🟨 Ймовірність комбінованої атаки на низькому рівні.",
        "✈️ Активність тактичної авіації в акваторії Чорного моря.",
        "💣 Пуски КАБів у напрямку Херсон.",
    ):
        await ctx.handle_message(WAR, text, T0)
    assert ctx.push.sent == []


async def test_war_monitor_all_clear_is_silent_but_reopens_the_alarm():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "☄ Вихід балістики Брянськ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(WAR, "⚪️ Відбій загрози балістики.",
                             T0 + timedelta(minutes=1))
    assert ctx.push.sent == []
    await ctx.handle_message(WAR, "‼️ Київ — спуск балістики!",
                             T0 + timedelta(minutes=2))
    assert ctx.push.sent == ["‼️ Київ — спуск балістики!"]


async def test_all_clear_closes_the_context_for_telegraphic_follow_ups():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Загроза балістики з Брянська", T0)
    await ctx.handle_message(NEBO, "Вже все", T0 + timedelta(minutes=1))
    await ctx.handle_message(NEBO, "Підлітають", T0 + timedelta(minutes=5))
    assert ctx.push.sent == []


async def test_far_kyiv_oblast_alone_does_not_wake_the_city():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "🅿️1х реактив у Білоцерківському районі.", T0)
    await ctx.handle_message(WAR, "❗️ 1х реактив Переяслав", T0)
    assert ctx.push.sent == []


async def test_watching_a_real_launch_still_counts_as_inbound():
    ctx = make_ctx(push_warnings=False)
    await ctx.handle_message(NEBO, "Знову є виходи з Брянська, слідкуємо", T0)
    assert ctx.push.sent == ["Знову є виходи з Брянська, слідкуємо"]


async def test_a_kyiv_channel_still_hears_launches_from_the_south():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Загроза Цирконів з Криму", T0)
    assert len(ctx.push.sent) == 1


async def test_drone_traffic_elsewhere_does_not_mute_another_channel():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Загроза балістики з Брянська", T0)
    await ctx.handle_message(
        WAR, "🅿️ 4х реактивних БпЛА у напрямку Одеса / порт.",
        T0 + timedelta(minutes=1),
    )
    await ctx.handle_message(NEBO, "Підлітають до нас", T0 + timedelta(minutes=3))
    assert ctx.push.sent == ["Підлітають до нас"]


async def test_war_monitor_launch_opens_nebo_bare_window():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "☄ Вихід у напрямку Києва", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітають до нас", T0 + timedelta(minutes=3))
    assert ctx.push.sent == ["Підлітають до нас"]


async def test_drone_context_alone_does_not_open_bare():
    ctx = make_ctx()
    await ctx.handle_message(
        WAR,
        "⚠️ 10х БпЛА з Чернігівщини на Броварський район Київщини у напрямку Києва.",
        T0,
    )
    await ctx.handle_message(NEBO, "Підлітають", T0 + timedelta(minutes=1))
    assert ctx.push.sent == []


async def test_all_clear_on_war_monitor_closes_the_bare_window():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "☄ Вихід у напрямку Києва", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(WAR, "⚪️ Відбій загрози балістики.",
                             T0 + timedelta(minutes=1))
    await ctx.handle_message(NEBO, "Підлітають", T0 + timedelta(minutes=3))
    assert ctx.push.sent == []


async def test_all_clear_on_one_channel_closes_the_other_channels_window():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Загроза балістики з Брянська", T0)
    await ctx.handle_message(WAR, "⚪️ Відбій загрози балістики.",
                             T0 + timedelta(minutes=1))
    await ctx.handle_message(NEBO, "Підлітають", T0 + timedelta(minutes=3))
    assert ctx.push.sent == []


async def test_all_clear_about_another_city_keeps_the_kyiv_window():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Загроза балістики з Брянська", T0)
    await ctx.handle_message(WAR, "⚪️ Відбій загрози БпЛА по Харкову.",
                             T0 + timedelta(minutes=1))
    await ctx.handle_message(NEBO, "Підлітають до нас", T0 + timedelta(minutes=3))
    assert ctx.push.sent == ["Підлітають до нас"]


async def test_no_launches_report_is_not_an_alert():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "Без виходів балістики на Київ.", T0)
    await ctx.handle_message(NEBO, "Загроза балістики з Брянська", T0)
    await ctx.handle_message(NEBO, "Наразі без пусків", T0 + timedelta(minutes=1))
    await ctx.handle_message(WAR, "Без виходів балістики на Київ.",
                             T0 + timedelta(minutes=2))
    assert ctx.push.sent == []


async def test_target_toward_kyiv_pushes_without_any_context():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Ціль в бік Києва", T0)
    assert ctx.push.sent == ["Ціль в бік Києва"]


async def test_misspelled_zircon_launch_on_war_monitor_pushes():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "❗️ 2х Цирокни на Київ.", T0)
    assert ctx.push.sent == ["❗️ 2х Цирокни на Київ."]


async def test_bryansk_continuations_stay_inbound_inside_context():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "З Брянська летять також",
                             T0 + timedelta(seconds=125))
    await ctx.handle_message(NEBO, "Ще з Брянська", T0 + timedelta(seconds=250))
    await ctx.handle_message(NEBO, "Ще ціль з Брянська", T0 + timedelta(seconds=380))
    assert ctx.push.sent == [
        "З Брянська летять також", "Ще з Брянська", "Ще ціль з Брянська",
    ]


async def test_hypothetical_launches_from_a_site_stay_silent():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Ще можуть бути пуски, поки не висовуйтеся",
                             T0 + timedelta(seconds=125))
    await ctx.handle_message(NEBO, "Може бути пуск", T0 + timedelta(seconds=250))
    assert ctx.push.sent == []


async def test_zircons_toward_kyiv_from_a_launch_site_are_inbound():
    for text in (
        "❗️ 2х КР Циркон з Міллерово у напрямку Київщини.",
        "❗️ 2х Циркони у напрямку Київщини з Курьска",
        "❗️ Попередньо КР Циркон з Курщини у напрямку Києва.",
    ):
        ctx = make_ctx()
        await ctx.handle_message(WAR, text, T0)
        assert ctx.push.sent == [text], text


async def test_zircons_from_a_launch_site_then_on_to_kyiv_are_inbound():
    for text in (
        "❗️ 2х Циркони з Курська вектор Конотоп, далі Київщина",
        "❗️ 2х Циркони з Курська у напрямку Ніжин, далі Київщина",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["inbound"], text


async def test_a_war_monitor_launch_without_kyiv_is_a_warning():
    for text in (
        "❗️ Вихід Циркону з Курьска",
        "❗️ вихід ймовірно КР Циркон з Курщини",
        "☄ Вихід балістики Брянськ",
        "☄ Вихід Балістики через Білорусь, Гомель",
        "☄ Вихід балістики Смоленськ",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text


async def test_belarus_alone_is_not_a_launch_site():
    for text in (
        "❗️ 2х Циркони у напрямку Білорусі ? з Міллєрово",
        "❗️ 2х Циркони локаційно втрачено над Білоруссю.",
        "☄ Вихід балістики Гомель на Чернігів",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert ctx.db.pushes == [], text


async def test_a_kyiv_mention_after_a_quiet_launch_goes_out_loud():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(WAR, "☄ Вихід балістики Брянськ", T0)
    await ctx.handle_message(KPSZSU, "Ракета на Київ!", T0 + timedelta(seconds=20))
    assert [p[2] for p in ctx.db.pushes] == ["warning", "inbound"]


async def test_a_rocketskyiv_launch_without_kyiv_stays_inbound():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Вихід Цирконів з Курщини.", T0)
    assert [p[2] for p in ctx.db.pushes] == ["inbound"]


async def test_s400_working_kyiv_oblast_is_inbound_not_a_warning():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "По Київщині відпрацювання С-400 з Брянщини.", T0)
    assert ctx.push.sent == ["По Київщині відпрацювання С-400 з Брянщини."]


async def test_a_bare_second_launch_from_monitor_stays_silent():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "☄ Вихід у напрямку Києва", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(WAR, "☄ Другий вихід", T0 + timedelta(seconds=121))
    assert ctx.push.sent == []


async def test_a_bare_launch_without_kyiv_context_is_silent():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "☄ Дніпро балістика", T0)
    await ctx.handle_message(WAR, "☄ Другий вихід", T0 + timedelta(seconds=30))
    assert ctx.push.sent == []


async def test_a_marker_variant_still_alerts_via_the_text_pipeline():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "‼ Київ — спуск балістики!", T0)
    assert len(ctx.push.sent) == 1


async def test_explosion_reports_stay_silent_even_with_warnings_on():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        WAR, "💥 Київ та передмістя вибухи. Загроза балістики з Брянська триває.", T0,
    )
    await ctx.handle_message(
        WAR, "💥 Вибухи Дніпро, загроза балістики з Таганрогу триває",
        T0 + timedelta(minutes=5),
    )
    assert ctx.push.sent == []


async def test_a_bare_target_on_nebo_pushes_without_context():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Ціль", T0)
    assert ctx.push.sent == ["Ціль"]
    assert ctx.db.pushes == [(NEBO, "ballistic", "inbound", "Ціль", True)]


async def test_a_bare_target_opens_the_window_for_later_follow_ups():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Ціль", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітають до Києва", T0 + timedelta(seconds=125))
    assert ctx.push.sent == ["Підлітають до Києва"]


async def test_a_bare_target_after_the_all_clear_still_pushes():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Загроза балістики з Брянська", T0)
    await ctx.handle_message(NEBO, "Відбій", T0 + timedelta(minutes=1))
    await ctx.handle_message(NEBO, "Ще цілі", T0 + timedelta(minutes=5))
    assert ctx.push.sent == ["Ще цілі"]


MONIT = "kyiv_m0nitoring"


async def test_a_launch_call_on_m0nitoring_pushes():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Вихід балістики з Брянска.", T0)
    assert ctx.push.sent == ["Вихід балістики з Брянска."]
    assert ctx.db.pushes == [
        (MONIT, "ballistic", "warning", "Вихід балістики з Брянска.", True),
    ]


async def test_m0nitoring_sirens_only_once_kyiv_is_named():
    ctx = make_ctx()
    await ctx.handle_message(MONIT, "Балістика на Київ/передмістя.", T0)
    assert ctx.db.pushes == [
        (MONIT, "ballistic", "inbound", "Балістика на Київ/передмістя.", True),
    ]


async def test_a_kyiv_district_counts_as_naming_kyiv():
    for text in ("Спуск на Позняки", "Циркон на Троєщину", "Балістика на Оболонь"):
        ctx = make_ctx()
        await ctx.handle_message(MONIT, text, T0)
        assert ctx.db.pushes[0][2] == "inbound", text


async def test_m0nitoring_takes_the_slot_when_it_is_first():
    ctx = make_ctx()
    await ctx.handle_message(MONIT, "Балістика на Київ/передмістя.", T0)
    await ctx.handle_message(NEBO, "Цілі на Київ з Брянська",
                             T0 + timedelta(seconds=58))
    assert ctx.push.sent == ["Балістика на Київ/передмістя."]


async def test_m0nitoring_warnings_and_launches_share_one_stream():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Загроза балістики з Курська.", T0)
    await ctx.handle_message(NEBO, "Ціль з Курська", T0 + timedelta(seconds=17))
    assert ctx.push.sent == ["Загроза балістики з Курська."]


NOT_A_LAUNCH_ON_MONIT0RING = (
    "Не фіксую ракет до нас.",
    "Активність літаків, флоту, ОТРК - не фіксую.",
    "Без балістичних ракет наразі.",
    "Загроза балістики з Воронежа.\n\nUPD: Не по нам.",
    "Розвідспільнота США дала попередженння тільки що.\n\n"
    "25 балістичних ракет/цирконів протягом 48 годин.",
    "❗️Надійшла інформація про ймовірне застосування КР Іскандер-К під ранок.",
    "По плану противника який перехопила наша розвідка:\n\n12 Іскандерів.",
    "❗️Ураження установки С-400 в Брянській області, "
    "яка регулярно наносить удари по столиці.",
    "❗️❗️Увага\n\nВорог збільшив кількість установок Іскандер-М "
    "в Брянській області.",
    "❗️Військові будуть знищувати пускові установки балістики, — Зеленський",
    "1 серпня...\nКиїв же приготувався до осінньо-зимової кампанії "
    "100+ балістичних ракет щомісяця по ТЕЦкам ??",
    "✍🏼 -2 Іскандера з Брянска, а також -2/3 Циркона з Курська.",
)


async def test_m0nitoring_news_and_negations_stay_silent():
    for text in NOT_A_LAUNCH_ON_MONIT0RING:
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(MONIT, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_the_m0nitoring_veto_does_not_reach_other_channels():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(WAR, "☄ Вихід балістики Брянськ", T0)
    assert ctx.push.sent == ["☄ Вихід балістики Брянськ"]


async def test_a_warning_opens_the_bare_target_window():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Загроза балістики з Курська", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітає до нас", T0 + timedelta(minutes=4))
    assert ctx.push.sent == ["Підлітає до нас"]


FORECASTS = (
    "Є попередження про можливе застосування балістики протягом ночі",
    "На цю ніч також діє підвищена загроза по балістиці та Цирконах, "
    "якщо вночі не відстріляються — на наступну ніч таке саме",
    "Також готується балістика по Києву/агломерації протягом ночі",
)


async def test_a_forecast_is_pushed_as_a_warning_but_opens_no_window():
    for text in FORECASTS:
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(NEBO, text, T0)
        assert ctx.push.sent == [text], text
        assert ctx.db.pushes[0][2] == "warning", text
        await ctx.handle_message(NEBO, "Підлітає до нас", T0 + timedelta(minutes=4))
        assert ctx.push.sent == [text], text


async def test_a_forecast_does_not_carry_a_donetsk_wave_onto_kyiv():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, FORECASTS[1], T0)
    await ctx.handle_message(
        MONIT, "4-5 їх. Покидають нас в напрямку Житомира.", T0 + timedelta(minutes=1))
    await ctx.handle_message(
        MONIT,
        "Ще з Донецька вилетіли до нас до 5шт. Ці з високою долею ймовірності "
        "будуть на Київ летіть(як мінімум маршрут звичний зараз).",
        T0 + timedelta(minutes=3))
    assert ctx.push.sent == [FORECASTS[1]]


async def test_a_launch_from_donetsk_is_a_drone_even_inside_a_live_window():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Загроза балістики з Курська.", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(
        MONIT, "Ще з Донецька вилетіли до нас до 5шт.", T0 + timedelta(minutes=2))
    assert ctx.push.sent == []
    await ctx.handle_message(NEBO, "Підлітає до нас", T0 + timedelta(minutes=3))
    assert ctx.push.sent == []


async def test_a_live_strike_with_an_hour_count_still_opens_the_window():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        MONIT, "Криють балістикою. Я вас попереджав про 72 години.", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітає до нас", T0 + timedelta(minutes=3))
    assert ctx.push.sent == ["Підлітає до нас"]


async def test_a_new_one_is_a_drone_continuation_not_a_ballistic_target():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Загроза балістики з Курська", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Новий підлітає до Троєщини",
                             T0 + timedelta(minutes=2))
    assert ctx.push.sent == []
    assert [row[3] for row in ctx.db.pushes] == ["Загроза балістики з Курська"]


async def test_a_new_one_does_not_ride_a_confirmed_launch_either():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Новий підлітає до Троєщини",
                             T0 + timedelta(minutes=4))
    assert ctx.push.sent == []


async def test_a_new_one_marks_the_drone_sky():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Загроза балістики з Курська", T0)
    await ctx.handle_message(NEBO, "Новий підлітає до Броварів",
                             T0 + timedelta(minutes=1))
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітає", T0 + timedelta(minutes=4))
    assert ctx.push.sent == []


async def test_a_series_word_with_a_target_is_still_ballistic():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Ще нові цілі", T0 + timedelta(minutes=4))
    assert ctx.push.sent == ["Ще нові цілі"]


async def test_a_warning_after_a_launch_keeps_the_window_open():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    await ctx.handle_message(NEBO, "Загроза балістики з Курська",
                             T0 + timedelta(minutes=1))
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітають, лівий берег", T0 + timedelta(minutes=4))
    assert ctx.push.sent == ["Підлітають, лівий берег"]


async def test_drone_recon_wording_is_not_a_ballistic_target():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Маневрують, розвідують, шукають цілі", T0)
    assert ctx.push.sent == []
    assert ctx.db.pushes == []


async def test_recon_wording_still_needs_a_confirmed_launch():
    ctx = make_ctx()
    for text in ("Дрони маневрують, ціль над Оболонню",
                 "Розвідують, шукають цілі"):
        ctx = make_ctx()
        await ctx.handle_message(NEBO, text, T0)
        assert ctx.push.sent == [], text


async def test_a_plain_target_on_nebo_is_untouched_by_the_recon_guard():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Ціль", T0)
    assert ctx.push.sent == ["Ціль"]
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(NEBO, "Ціль з Курська", T0)
    assert ctx.push.sent == ["Ціль з Курська"]
    assert ctx.db.pushes[0][2] == "warning"


async def test_a_past_tense_salvo_tally_is_not_a_launch():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Знову відпрацювали 2 установки С-400.", T0)
    assert ctx.push.sent == []


async def test_live_firing_is_still_a_launch():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "По Київщині відпрацювання С-400 з Брянщини.", T0)
    assert ctx.push.sent == ["По Київщині відпрацювання С-400 з Брянщини."]
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Вихід С-400 з Брянська.", T0)
    assert ctx.db.pushes[0][2] == "warning"


async def test_a_past_tense_salvo_recap_is_not_a_launch():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Знову відпрацювали 2 установки С-400.", T0)
    assert ctx.push.sent == []
    assert ctx.db.pushes == []


async def test_live_s400_firing_on_war_monitor_still_alerts():
    ctx = make_ctx()
    await ctx.handle_message(WAR, "По Київщині відпрацювання С-400 з Брянщини.", T0)
    assert ctx.push.sent == ["По Київщині відпрацювання С-400 з Брянщини."]


TRACKED_TARGETS_ON_MONIT0RING = (
    "Є ціль, центр!",
    "Лишається остання ціль, на Оболонь/Трою.",
    "Збиття цілі.",
    "Мимо дали. Назад ціль вилізла на Видубичі.",
    "Ціль втрачено над Русанівкою.",
    "Перша ціль наближається, йдуть парами по 2.",
)


async def test_a_bare_target_on_m0nitoring_needs_a_ballistic_window():
    for text in TRACKED_TARGETS_ON_MONIT0RING:
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(MONIT, "Герань-5 в бік Київщини.", T0)
        await ctx.handle_message(MONIT, text, T0 + timedelta(minutes=2))
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_a_bare_target_on_m0nitoring_rides_a_ballistic_window():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Загроза балістики з Брянська.", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(MONIT, "Ще ціль на Бориспіль.",
                             T0 + timedelta(minutes=2))
    assert ctx.push.sent == ["Ще ціль на Бориспіль."]
    assert ctx.db.pushes[-1] == (
        MONIT, "ballistic", "inbound", "Ще ціль на Бориспіль.", True,
    )


NOT_A_TARGET_ON_MONIT0RING = (
    "Робота наших систем Patriot по ворожим цілям 2 липня 2026.",
    "За попередніми даними - повітряні цілі знищені.",
    "Щонайменше 3 ракети збито Петріотом.",
    "Головна ціль цього удару - зрозуміти місце розташування систем ПРО Києва.",
    "Ціль реактивних дронів - витрата засобів ППО.",
    "Просто літають і шукають собі цілі.",
)


async def test_m0nitoring_prose_targets_are_not_launches():
    for text in NOT_A_TARGET_ON_MONIT0RING:
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(MONIT, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_a_run_in_over_the_city_is_a_drone_track():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Загроза балістики з Курська.", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(MONIT, "Заходить на правий берег Києва.",
                             T0 + timedelta(minutes=2))
    assert ctx.push.sent == []
    assert ctx.db.pushes == [
        (MONIT, "ballistic", "warning", "Загроза балістики з Курська.", True),
    ]


async def test_a_run_in_closes_the_ballistic_window_behind_it():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Загроза балістики з Курська.", T0)
    await ctx.handle_message(MONIT, "Заходить в Київ по Дніпру.",
                             T0 + timedelta(minutes=1))
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Підлітає", T0 + timedelta(minutes=4))
    assert ctx.push.sent == []


async def test_a_western_bearing_is_not_a_run_in():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Ще цілі із заходу", T0 + timedelta(minutes=4))
    assert ctx.push.sent == ["Ще цілі із заходу"]


async def test_a_forecast_for_the_night_is_a_warning_not_a_siren():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        MONIT,
        "Сьогодні вночі останні 24 години на балістику від «вагомого» джерела.",
        T0,
    )
    assert ctx.db.pushes[0][2] == "warning"


async def test_a_strike_in_progress_outranks_the_hours_it_mentions():
    ctx = make_ctx()
    await ctx.handle_message(
        NEBO, "Криють балістикою. Я вас попереджав про 72 години.", T0)
    assert ctx.db.pushes[0][2] == "inbound"


async def test_a_bare_weapon_name_stays_a_siren():
    for text in ("Ще Циркони", "Балістика !!!", "Циркон", "Балістика + Циркони"):
        ctx = make_ctx()
        await ctx.handle_message(NEBO, text, T0)
        assert ctx.push.sent == [text], text
        assert ctx.db.pushes[0][2] == "inbound", text


async def test_an_approach_narration_is_a_drone_track():
    for text in ("Перший наближається до Вишгорода.", "Курс на Бортничі",
                 "Другий повторює курс попереднього"):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(NEBO, "Загроза балістики з Курська", T0)
        ctx.push.sent.clear()
        await ctx.handle_message(MONIT, text, T0 + timedelta(minutes=2))
        assert ctx.push.sent == [], text


async def test_a_salvo_closing_in_is_still_ballistic():
    ctx = make_ctx()
    await ctx.handle_message(
        MONIT, "Повторні залпи балістики та цирконів на Київ, перші наближаються.", T0)
    assert ctx.db.pushes[0][2] == "inbound"


async def test_a_target_passing_another_region_names_no_kyiv_and_stays_silent():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Ще ціль повз Чернігівщину",
                             T0 + timedelta(minutes=4))
    assert ctx.push.sent == []


async def test_a_launch_noun_arms_but_the_verb_does_not():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(NEBO, "Ще пуски з Брянська", T0 + timedelta(minutes=4))
    assert ctx.push.sent == ["Ще пуски з Брянська"]
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(
        MONIT, "МакДональдс на Петра Григоренкa, правда що в паркінг не пускали?",
        T0 + timedelta(minutes=4))
    assert ctx.push.sent == []


async def test_a_timed_forecast_is_a_warning_not_a_siren():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        MONIT,
        "Де-факто атака вже розпочата, реактивні дрони атакують Київщину, "
        "після 00:10 полетить балістика.",
        T0,
    )
    assert ctx.db.pushes[0][2] == "warning"


async def test_a_weapon_that_has_flown_stays_a_siren():
    for text in ("Балістика полетіла", "Полетіли 2 балістики з Брянська"):
        ctx = make_ctx()
        await ctx.handle_message(NEBO, text, T0)
        assert ctx.db.pushes[0][2] == "inbound", text


async def test_a_weapon_that_will_come_is_a_warning_that_opens_the_window():
    ctx = make_ctx(push_warnings=True)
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
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(MONIT, "Загроза балістики з Курська.", T0)
        await ctx.handle_message(MONIT, text, T0 + timedelta(minutes=21))
        assert ctx.push.cleared == [text], text
        assert [p[2] for p in ctx.db.pushes] == ["warning", "clear"], text


async def test_an_absent_threat_does_not_arm_the_bare_window():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "Загроза балістики з Курська.", T0)
    await ctx.handle_message(MONIT, ABSENT_THREAT[0], T0 + timedelta(minutes=21))
    await ctx.handle_message(
        NEBO, "З Черкащини ще 2 летять, ймовірно через них досі тримають тривогу",
        T0 + timedelta(minutes=32))
    assert ctx.push.sent == ["Загроза балістики з Курська."]


async def test_nothing_observed_is_not_a_target():
    for text in (
        "Київ - не спостерігається цілей.",
        "Понад 80 хвилин вже не спостерігається жодних цілей в області та Києві, "
        "але тривогу потримаємо.",
        "Ворожі цілі в області не спостерігаються.",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(MONIT, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_a_bare_target_that_names_no_kyiv_stays_silent_even_in_context():
    for text in (
        "З Черкащини ще 2 летять, ймовірно через них досі тримають тривогу",
        "Підлітають",
        "Ще 2 летять",
        "З Чернігівщини ще летять",
        "Ще пуски",
    ):
        ctx = make_ctx()
        await ctx.handle_message(NEBO, "Балістика на Київ", T0)
        ctx.push.sent.clear()
        await ctx.handle_message(NEBO, text, T0 + timedelta(minutes=4))
        assert ctx.push.sent == [], text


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
        ctx = make_ctx()
        await ctx.handle_message(NEBO, "Балістика на Київ", T0)
        ctx.push.sent.clear()
        await ctx.handle_message(NEBO, text, T0 + timedelta(minutes=4))
        assert ctx.push.sent == [text], text


async def test_declined_suburb_names_count_as_kyiv():
    ctx = make_ctx()
    await ctx.handle_message(NEBO, "Балістика на Київ", T0)
    ctx.push.sent.clear()
    await ctx.handle_message(MONIT, "Ще 2 ракети по Борисполю.",
                             T0 + timedelta(minutes=3))
    assert ctx.db.pushes[-1][2:5] == ("inbound", "Ще 2 ракети по Борисполю.", True)
    for text in ("Дрон біля Ірпеня.", "Бандеролі в бік Обухова.",
                 "Шахед над Голосієвом", "Реактивний над Харківським масивом"):
        ctx = make_ctx()
        await ctx.handle_message(MONIT, text, T0)
        assert ctx.sky.other_live(T0), text


async def test_a_river_bank_places_a_bare_target_but_does_not_lift_the_siren_demote():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(MONIT, "КН-23 падають на правий берег!", T0)
    assert ctx.db.pushes[0][2] == "warning"


async def test_kpszsu_missile_on_kyiv_is_a_launch():
    for text in ("Ракета на Київ!", "Ракета через Київщину!", "🚀 Київ в укриття - ракета."):
        ctx = make_ctx()
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [text], text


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
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [text], text
        assert ctx.db.pushes[0][2] == "warning", text


async def test_voronizh_is_a_launch_site_only_as_an_origin():
    for text in ("Загроза балістики з Вороніжа", "☄ Вихід балістики з Вороніжа"):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text
    # The town in Sumy oblast.
    for text in (
        "🏍 Сумщина: реактивний БпЛА повз Вороніж ➡️ у західному напрямку",
        "🚀Балістична ракета через Вороніж!",
        "🚀Балістична ракета повз Вороніж курсом на захід.",
    ):
        ctx = make_ctx(push_warnings=True)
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
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text


async def test_a_launch_breaks_the_cooldown_a_kpszsu_sector_warning_started():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        KPSZSU, "☄️ Загроза застосування балістичного озброєння з півночі.", T0)
    await ctx.handle_message(
        ROCKETS, "Балістика на Київ/передмістя.", T0 + timedelta(seconds=30))
    assert ctx.push.sent == [
        "☄️ Загроза застосування балістичного озброєння з півночі.",
        "Балістика на Київ/передмістя.",
    ]


async def test_kpszsu_missiles_on_a_cruise_route_stay_silent():
    for text in (
        "🚀Ракети повз Бориспіль на Київ.",
        "🚀Ракети в р-ні. Баришівки західним курсом на Київ.",
        "🚀Ракета пройшла через Київщину у напрямку Житомира.",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(KPSZSU, text, T0)
        assert ctx.push.sent == [], text


async def test_kpszsu_missile_is_dropped_while_cruise_leads():
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(
        WAR, "❗️ 1 група КР Калібр повз Богуслав заходить на Обухівський район Київщини", T0)
    await ctx.handle_message(KPSZSU, "Ракета на Київ!", T0 + timedelta(seconds=20))
    assert ctx.push.sent == []


async def test_kpszsu_missile_is_dropped_after_its_own_kh22_kh32():
    for mention, text in (
        ("🚀Загроза застосування ракет Х-22/32 із літаків Ту-22М3 з північного напрямку",
         "🚀Ще ракета на Київщину"),
        ("✈ Ту-22М3 на пускових рубежах! Висока вірогідність пусків ракет Х-22/32!",
         "🚀Ракета курсом на Київщину"),
        ('✈ Зліт ще 2-х бортів Ту-22 із аеродрому "Оленья". Існує загроза пусків ракет X-32',
         "🚀Ракети на Київщину з півночі!"),
    ):
        ctx = make_ctx(push_warnings=True)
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
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(source, mention, T0)
        await ctx.handle_message(KPSZSU, text, T0 + timedelta(seconds=60))
        assert ctx.push.sent == [text], (mention, text)


async def test_kpszsu_ballistic_still_pushes_after_kh22():
    # Only untyped missile posts are muted: a post naming ballistic still pushes,
    # a ballistic threat still warns.
    for text, severity in (
        ("🚀Балістика на Київ!", "inbound"),
        ("☄️ Загроза застосування балістичного озброєння з півночі.", "warning"),
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(
            KPSZSU, "✈ Ту-22М3 на пускових рубежах! Висока вірогідність пусків ракет Х-22/32!",
            T0)
        await ctx.handle_message(KPSZSU, text, T0 + timedelta(seconds=60))
        assert ctx.push.sent == [text], text
        assert ctx.db.pushes[0][2] == severity, text


async def test_cruise_missiles_never_push():
    ctx = make_ctx(push_warnings=True)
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
        ctx = make_ctx(push_warnings=True)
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
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(WAR, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text
    ctx = make_ctx(push_warnings=True)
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
        (NEBO, "2-4 Цирконів. 6 С-400.  Іскандери в запасі тримають."),
        (NEBO, "По нашому регіону кинули близько 10 балістичних ракет, "
               "ви самі розумієте - це не весь запас."),
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(source, text, T0)
        assert ctx.push.sent == [], text
        assert ctx.db.pushes == [], text
    ctx = make_ctx(push_warnings=True)
    await ctx.handle_message(ROCKETS, "Пішли Іскандери з Брянска !!!", T0)
    await ctx.handle_message(ROCKETS, "спуск 2-4 ракет!", T0 + timedelta(seconds=111))
    assert ctx.push.sent == ["Пішли Іскандери з Брянска !!!", "спуск 2-4 ракет!"]


async def test_a_night_named_ahead_is_a_forecast_warning_that_opens_no_window():
    for text in (
        "Ця ніч, балістика, США.",
        "Цю ніч — балістика.",
        "Наступна ніч — циркони.",
        "У ніч на суботу балістика.",
        "Завтра балістика, ГУР.",
    ):
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(ROCKETS, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text
        await ctx.handle_message(NEBO, "Підлітає до нас", T0 + timedelta(minutes=4))
        assert ctx.push.sent == [text], text


async def test_a_live_call_on_a_named_night_stays_a_siren():
    ctx = make_ctx()
    await ctx.handle_message(ROCKETS, "Ця ніч гаряча, балістика летить на Київ", T0)
    assert [p[2] for p in ctx.db.pushes] == ["inbound"]


async def test_a_forecast_for_tonight_is_still_a_warning():
    ctx = make_ctx(push_warnings=True)
    text = "На цю ніч також діє підвищена загроза по балістиці та Цирконах"
    await ctx.handle_message(NEBO, text, T0)
    assert ctx.push.sent == [text]
    assert ctx.db.pushes[0][2] == "warning"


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


async def test_rocketskyiv_intel_warnings_are_forecast_warnings():
    for text in ROCKETS_INTEL_WARNINGS:
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(ROCKETS, text, T0)
        assert ctx.push.sent == [text], text
        assert [p[2] for p in ctx.db.pushes] == ["warning"], text
        await ctx.handle_message(ROCKETS, "Київ", T0 + timedelta(minutes=2))
        assert len(ctx.push.sent) == 1, text


async def test_rocketskyiv_intel_warnings_stay_quiet_when_warnings_are_off():
    ctx = make_ctx(push_warnings=False)
    await ctx.handle_message(ROCKETS, "48 США балістика.", T0)
    assert ctx.push.sent == []


async def test_rocketskyiv_intel_news_that_is_not_a_warning_stays_silent():
    for text in ROCKETS_NOT_A_WARNING:
        ctx = make_ctx(push_warnings=True)
        await ctx.handle_message(ROCKETS, text, T0)
        assert ctx.push.sent == [], text


async def test_a_rocketskyiv_live_call_is_still_a_siren():
    for text in ("Балістика на Київ/передмістя.", "Циркони на Трипілля/ТеЦ-5."):
        ctx = make_ctx()
        await ctx.handle_message(ROCKETS, text, T0)
        assert [p[2] for p in ctx.db.pushes] == ["inbound"], text
