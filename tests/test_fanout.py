from app.danger_service import DangerService
from app.profiles import PROFILES, profile_for

DANGER = DangerService()


def evaluate(text, channel="rocketskyiv"):
    return DANGER.evaluate(text, profile_for(channel))

def test_an_irbm_threat_is_recognised_on_every_channel():
    for text in (
        "‼️Увага! Загроза застосування балістики середньої дальності (БРСД) по всій території України.\n"
        "Імовірний пуск ракети Кедр/Орєшнік (п/п РС-26).",
        "‼️ Загроза застосування балістики середньої дальності (БРСД) по всій території України.",
        "Увага! Загроза застосування балістики середньої дальності!",
        "🚨Загроза застосування балістичної ракети середньої дальності (Орєшнік).",
        "Загроза БРСД.",
        "Повторна загроза БРСД.",
        "❗️Загроза застосування БРСД «Орєшнік» по території України.",
        "пуск Орєшніка",
        "🚀 Є інформація про пуск Орешніка! Протягом 10 хвилин уважно.",
        "🚀 Є інформація про пуск Орешніка! (Протягом 10 хвилин уважно).",
        "❗️Загроза пусків Орєшніка!",
        "🔴❗️Загроза застосування «Орєшніка»!",
        "❗️Загроза нанесення Орешніка!",
        "Upd. Загроза пуски Орєшніка!",
        "загроза орєшніка",
        "тривога по Орєшніку!",
        "🔴По Орєшніку загроза актуальна!",
        "Увага поширення тривоги по всій країні на імовірну активність БРСД з полігону КапЯр!",
        "❗️Додалась загроза застосування балістики з Капустиного Яру (орєшнік).",
        "❗️ Загроза застосування міжконтинентальних балістичних ракет РС-26 «Рубіж».",
    ):
        for channel in PROFILES:
            ev = evaluate(text, channel)
            assert ev.detection is not None and ev.detection.type == "irbm", (channel, text)

def test_non_ballistic_wording_is_ignored():
    for text in (
        "🛵 Шахеди, курсом на Оболонь!",
        "Крилаті ракети на Київ",
        "Оболонь!",
        "Буде гучно, в укриття!",
    ):
        assert evaluate(text).detection is None, text

def test_targets_elsewhere_or_undirected_are_ignored():
    for text in ("Ціль на Сумщині", "Ще ціль", "4 цілі", "Була ціль по Сумщині"):
        assert evaluate(text).detection is None, text

def test_named_drone_aimed_at_kyiv_is_not_a_ballistic_target():
    for text in ("Реактивний Шахед, ціль на Київ", "Ціль на Київ — БпЛА"):
        assert evaluate(text).detection is None, text

def test_a_resolved_or_past_attack_is_safety_on_every_channel():
    for text in (
        "Відбій. Цілі зникли.",
        "Відбій загрози БРСД по території України.",
        "По Києву все, цілей більше немає.",
        "КИЇВ УВАГА!\n\nЦІЛІ ЗНИКЛИ.",
        "🚀 Ракета на Київ.\n\nРакета припинила своє існування.",
        "☄ Балістика на Київ.\n\nРакети припинили своє існування.",
        "Чисто на околицях, Київ трішки на перекур. Присутні цілі в області, але не так близько, очікуємо підліт.",
        "З’являються деталі щодо застосування другої балістичної ракети середньої дальності «Кєдр/Орєшнік» "
        "під час минулої атаки.",
        "У ніч на 24 травня ворог застосував 0/1 БРСД «Кєдр/Орєшнік».",
    ):
        for channel in PROFILES:
            ev = evaluate(text, channel)
            assert ev.safety and ev.detection is None, (channel, text)

def test_aftermath_and_negations_are_vetoed():
    for text in (
        "Влучання балістики по житловому будинку",
        "На Київ нічого наразі.",
        "Під час нічної атаки по Києву було збито 10 БпЛА.",
    ):
        assert evaluate(text).detection is None, text

def test_fundraising_posts_are_ignored():
    assert evaluate("Банка на перехоплювачі балістики знову відкрита. Збір!").detection is None

def test_long_news_posts_are_ignored():
    text = "Огляд: циркони, іскандери та інші ракети — довгий текст про матчастину. " * 3
    assert evaluate(text).detection is None

def test_launch_threat_wording_is_warning():
    for text in ("Загроза балістики з Курська", "Балістика Курськ!!"):
        ev = evaluate(text)
        assert ev.detection is not None, text
        assert (ev.detection.type, ev.detection.severity) == ("ballistic", "warning"), text
