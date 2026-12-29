"""Every screen of the bot: a text and a keyboard, built from the preferences.

The onboarding steps and the settings are the same screens. The only
difference is where "Далі" / "Готово" leads, and it travels in the button
itself, so nothing is lost when the bot restarts in the middle.
"""
import re
from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from ..prefs import COUPLE, DAILY, DISTRICTS, FAMILY, FRIENDS, INSTANT, ROOM, SOLO
from .cards import flats, map_link, money, plural, route_link

FIND, SAVED, SETTINGS, HELP = "🔎 Підбірка", "❤️ Обране", "⚙️ Фільтри", "ℹ️ Допомога"

ONBOARDING, EDITING = "o", "e"
STEPS = ("who", "rooms", "budget", "place", "walk", "extras")


class Go(CallbackData, prefix="go"):
    """Open a screen."""
    to: str
    flow: str = EDITING


class Pick(CallbackData, prefix="p"):
    """Answer a question on a screen."""
    step: str
    value: str
    flow: str


class Nav(CallbackData, prefix="n"):
    """Page through a list: `f` for found, `s` for saved."""
    what: str
    pos: int


# A listing id contains a colon itself, hence another separator
class Act(CallbackData, prefix="a", sep="|"):
    """Do something with a listing. `pos` is -1 outside of a list."""
    do: str
    ad: str
    what: str = "-"
    pos: int = -1


app_url = ""          # set once at startup, empty when there is no web app


def open_app(label, page=""):
    """A button that opens the web app, or None when it is not configured."""
    return InlineKeyboardButton(text=label, web_app=WebAppInfo(url=f"{app_url}/{page}")) if app_url else None


def main_menu():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=FIND), KeyboardButton(text=SAVED)],
                  [KeyboardButton(text=SETTINGS), KeyboardButton(text=HELP)]],
        resize_keyboard=True, is_persistent=True)


def _button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data.pack())


def _rows(buttons, width):
    return [buttons[i:i + width] for i in range(0, len(buttons), width)]


def _on(flag, text):
    return f"✅ {text}" if flag else text


# --------------------------------------------------------------------------
# Words for the current answers
# --------------------------------------------------------------------------

def rooms_line(prefs):
    sizes = ", ".join("4+" if r == 4 else str(r) for r in sorted(prefs.rooms) if r != ROOM)
    if ROOM not in prefs.rooms:
        return f"Кімнат: <b>{sizes or 'не обрано'}</b>"
    return f"Житло: <b>кімната{f' або квартира, кімнат: {sizes}' if sizes else ''}</b>"


def budget_words(prefs):
    if prefs.price_max is None:
        return "не вказано"
    if prefs.price_min:
        return f"{money(prefs.price_min)} – {money(prefs.price_max)}"
    return f"до {money(prefs.price_max)}"


def who_words(prefs):
    return {SOLO: "одна людина", COUPLE: "пара", FAMILY: "сім'я з дітьми",
            FRIENDS: f"друзі, {plural(prefs.people, 'людина', 'людини', 'людей')}"}[prefs.household]


def place_words(prefs):
    if not prefs.has_place:
        return "увесь Львів"
    limit = f", до {prefs.max_walk} хв пішки" if prefs.max_walk else ""
    return f"{prefs.place_name}{limit}"


EXTRAS = (("pets", "Є тварина"), ("no_fee", "Без комісії"),
          ("owner_only", "Лише від власника"), ("power", "Є резервне живлення"),
          ("separate", "Роздільні кімнати"))


def extras_words(prefs):
    chosen = [label.lower() for key, label in EXTRAS if getattr(prefs, key)]
    return ", ".join(chosen) or "немає"


def summary(prefs):
    return "\n".join((
        f"Хто житиме: <b>{escape(who_words(prefs))}</b>",
        rooms_line(prefs),
        f"Бюджет: <b>{budget_words(prefs)}</b>",
        f"Де: <b>{escape(place_words(prefs))}</b>",
        f"Райони: <b>{escape(', '.join(prefs.districts) or 'усі')}</b>",
        f"Умови: <b>{escape(extras_words(prefs))}</b>",
    ))


# --------------------------------------------------------------------------
# Questions
# --------------------------------------------------------------------------

def _frame(prefs, step, flow, title, hint, count):
    """The progress in onboarding and the number of matches on every step.

    The number answers "is my filter too strict" before the person is left
    with an empty list.
    """
    lines = []
    if flow == ONBOARDING:
        lines.append(f"<i>Крок {STEPS.index(step) + 1} з {len(STEPS)}</i>")
    lines.append(f"<b>{title}</b>")
    if hint:
        lines.append(hint)
    if count is not None:
        lines += ["", f"Зараз підходить: <b>{flats(count, prefs.rooms)}</b>"]
    return "\n".join(lines)


def _footer(step, flow, ready=True):
    if flow == EDITING:
        return [[_button("← До фільтрів", Go(to="settings"))]]
    row = []
    at = STEPS.index(step)
    if at:
        row.append(_button("← Назад", Go(to=STEPS[at - 1], flow=flow)))
    if ready:
        last = at == len(STEPS) - 1
        row.append(_button("Готово ✓" if last else "Далі →",
                           Go(to="finish" if last else STEPS[at + 1], flow=flow)))
    return [row] if row else []


def who(prefs, flow, count=None):
    kinds = ((SOLO, "Я сам / сама"), (COUPLE, "Пара"),
             (FAMILY, "Сім'я з дітьми"), (FRIENDS, "Друзі"))
    buttons = [_button(_on(prefs.household == k, label), Pick(step="who", value=k, flow=flow))
               for k, label in kinds]
    rows = _rows(buttons, 2)
    if prefs.household == FRIENDS:
        rows.append([_button(_on(prefs.people == n, f"{n}"), Pick(step="people", value=str(n), flow=flow))
                     for n in (2, 3, 4, 5)])
    hint = "Від цього залежить, які оголошення тобі підійдуть і як ділити ціну."
    if prefs.household == FRIENDS:
        hint += "\nСкільки вас буде? Обери число нижче."
    return _frame(prefs, "who", flow, "Хто житиме?", hint, count), rows + _footer("who", flow)


def rooms(prefs, flow, count=None):
    def pick(n, label):
        return _button(_on(n in prefs.rooms, label), Pick(step="rooms", value=str(n), flow=flow))

    hint = "Можна обрати кілька. «Кімната» це кімната в квартирі, де живе ще хтось, або в гуртожитку."
    return (_frame(prefs, "rooms", flow, "Скільки кімнат?", hint, count if prefs.rooms else None),
            [[pick(ROOM, "Кімната")], [pick(n, "4+" if n == 4 else str(n)) for n in (1, 2, 3, 4)],
             *_footer("rooms", flow, ready=bool(prefs.rooms))])


FALLBACK_RATE = {ROOM: 6000, 1: 20000, 2: 26000, 3: 32000, 4: 42000}


def budget_presets(prefs, table=None):
    """Six round sums around the current middle of the market, mostly below it."""
    rooms = max(prefs.rooms or [1])
    middle = (table or {}).get((rooms, None)) or FALLBACK_RATE[rooms]
    step = 500 if middle < 10000 else 1000          # for a room two thousands would be one button
    return [round(middle * share / step) * step for share in (0.5, 0.65, 0.8, 1, 1.2, 1.5)]


def going_rate(prefs, table):
    """What the chosen number of rooms costs now, so the budget is not a guess."""
    known = [(n, table[(n, None)]) for n in sorted(prefs.rooms) if (n, None) in table]
    return ", ".join(f"{'кімната' if n == ROOM else '4+-кімн.' if n == 4 else f'{n}-кімн.'} {money(price)}"
                     for n, price in known)


def budget(prefs, flow, count=None, table=None):
    buttons = [_button(_on(prefs.price_max == v and not prefs.price_min, f"до {money(v)}"),
                       Pick(step="budget", value=str(v), flow=flow)) for v in budget_presets(prefs, table)]
    hint = ("За всю квартиру або кімнату на місяць. Обери або напиши своє, наприклад "
            "<code>17500</code>, <code>10000-17500</code> чи <code>400$</code>.")
    rate = going_rate(prefs, table or {})
    if rate:
        hint += f"\nСередина ринку зараз: {rate}."
    if prefs.price_max:
        hint += f"\nЗараз: <b>{budget_words(prefs)}</b>"
    return (_frame(prefs, "budget", flow, "Який бюджет?", hint, count if prefs.price_max else None),
            _rows(buttons, 2) + _footer("budget", flow, ready=prefs.price_max is not None))


# Public places most people measure their way to
PLACES = {
    "lp": ("Львівська політехніка", 49.8355, 24.0149),
    "lnu": ("ЛНУ ім. Франка", 49.8403, 24.0222),
    "center": ("Площа Ринок", 49.8419, 24.0324),
    "station": ("Залізничний вокзал", 49.8398, 23.9940),
}


def place(prefs, flow, count=None):
    buttons = [_button(_on(prefs.place_name == name, name), Pick(step="place", value=key, flow=flow))
               for key, (name, _, _) in PLACES.items()]
    rows = _rows(buttons, 2)
    rows.append([_button(_on(not prefs.has_place, "Не важливо, увесь Львів"),
                         Pick(step="place", value="none", flow=flow))])
    hint = ("Це може бути робота чи навчання: у картці буде час дороги туди.\n\n"
            "Обери, <b>напиши адресу</b> або надішли геопозицію (📎 → Геопозиція).")
    if prefs.has_place:
        hint += f"\nЗараз: <b>{escape(prefs.place_name)}</b>"
    return _frame(prefs, "place", flow, "Куди ходитимеш найчастіше?", hint, count), rows + _footer("place", flow)


def walk(prefs, flow, count=None):
    buttons = [_button(_on(prefs.max_walk == n, f"{n} хв"), Pick(step="walk", value=str(n), flow=flow))
               for n in (15, 25, 40, 60)]
    rows = [buttons, [_button(_on(prefs.max_walk is None, "Без обмежень"),
                              Pick(step="walk", value="0", flow=flow))]]
    hint = f"Пішки до «{escape(prefs.place_name or '')}». 25 хв це приблизно 2 км."
    return _frame(prefs, "walk", flow, "Скільки йти пішки?", hint, count), rows + _footer("walk", flow)


def extras(prefs, flow, count=None):
    buttons = [[_button(_on(getattr(prefs, key), label), Pick(step="extras", value=key, flow=flow))]
               for key, label in EXTRAS if key != "separate" or max(prefs.rooms or [1]) > 1]
    hint = ("Познач, що важливо, або пропусти.\nЯкщо в оголошенні про це не сказано, "
            "картка все одно прийде з позначкою «запитай».")
    return _frame(prefs, "extras", flow, "Особливі умови?", hint, count), buttons + _footer("extras", flow)


def districts(prefs, flow, count=None):
    buttons = [_button(_on(d in prefs.districts, d), Pick(step="districts", value=d, flow=flow))
               for d in DISTRICTS]
    rows = _rows(buttons, 2)
    rows.append([_button(_on(not prefs.districts, "Усі райони"), Pick(step="districts", value="all", flow=flow))])
    return _frame(prefs, "districts", EDITING, "Які райони?", "Можна обрати кілька.", count), rows + _footer("districts", EDITING)


def alerts(prefs, flow, count=None):
    def pick(value, label, on):
        return _button(_on(on, label), Pick(step="alerts", value=value, flow=flow))

    rows = [
        [pick("all", "Усі", prefs.quality == "all"),
         pick("good", "Хороші", prefs.quality == "good"),
         pick("top", "Найкращі", prefs.quality == "top")],
        [pick(INSTANT, "Одразу", prefs.schedule == INSTANT),
         pick(DAILY, "Раз на день", prefs.schedule == DAILY)],
        [pick("quiet", "Тихо з 22 до 8", prefs.quiet)],
    ]
    text = ("<b>Сповіщення про нові оголошення</b>\n"
            "«Хороші» відсіюють далекі, дорогі й сумнівні варіанти з тих, що підходять під фільтри. "
            "У «Підбірці» завжди видно всі.\n\n«Раз на день» приходить о 19:00.")
    return text, rows + _footer("alerts", EDITING)


def resume_button():
    return _button("Увімкнути сповіщення", Go(to="resume"))


def settings(prefs, state, count):
    paused = state == "paused"
    text = f"<b>Твої фільтри</b>\n\n{summary(prefs)}\n\nЗараз підходить: <b>{flats(count, prefs.rooms)}</b>"
    if paused:
        text = f"<b>Сповіщення на паузі</b>, про нові оголошення не пишу.\n\n{text}"

    def go(label, to):
        return _button(label, Go(to=to))

    rows = [[go("Хто житиме", "who"), go("Кімнати", "rooms")],
            [go("Бюджет", "budget"), go("Місце", "place")],
            [go("Райони", "districts"), go("Умови", "extras")],
            [go("Сповіщення", "alerts")] + ([] if paused else [go("Пауза", "pause")]),
            [go("Житло знайдено", "found")],
            [go("Показати " + re.sub("а$", "у", flats(count, prefs.rooms)), "find")] if count else []]
    if prefs.has_place:
        rows[1].append(go("Час пішки", "walk"))
    if paused:
        rows.insert(0, [resume_button()])
    return text, [r for r in rows if r]


QUESTIONS = {"who": who, "rooms": rooms, "budget": budget, "place": place, "walk": walk,
             "extras": extras, "districts": districts, "alerts": alerts}


# --------------------------------------------------------------------------
# Listing buttons
# --------------------------------------------------------------------------

def ad_buttons(ad, prefs, liked=False, what="-", pos=-1, total=0):
    def act(label, do):
        return _button(label, Act(do=do, ad=ad["id"], what=what, pos=pos))

    rows = [[act("Прибрати" if liked else "❤️ Зберегти", "unlike" if liked else "like"),
             act("Не підходить", "hide")]]
    links = [InlineKeyboardButton(text="Оголошення", url=ad["url"])] if ad.get("url") else []
    route = route_link(ad, prefs)
    if route and ad.get("street_conf") != "район":
        links.append(InlineKeyboardButton(
            text="Маршрут" if prefs.has_place else "На мапі", url=route if prefs.has_place else map_link(ad)))
    if links:
        rows.append(links)
    more = [act("Щось не так", "report")]
    details = open_app("Детальніше", f"#ad={ad['id']}")
    if details:
        more.insert(0, details)
    elif (ad.get("photos") or 0) > 1 and ad.get("photo_urls"):
        more.insert(0, act(f"Усі фото ({min(ad['photos'], 10)})", "photos"))
    rows.append(more)
    if total > 1:
        rows.append([_button("◀", Nav(what=what, pos=(pos - 1) % total)),
                     _button(f"{pos + 1} з {total}", Nav(what=what, pos=pos)),
                     _button("▶", Nav(what=what, pos=(pos + 1) % total))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def report_buttons(ad_id, what, pos):
    def act(label, do):
        return _button(label, Act(do=do, ad=ad_id, what=what, pos=pos))
    return InlineKeyboardMarkup(inline_keyboard=[
        [act("Уже здано", "rented"), act("Схоже на шахраїв", "scam")],
        [act("← Назад", "back")]])


def hidden_buttons(ad_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [_button("Повернути", Act(do="unhide", ad=ad_id))]])


def markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


WELCOME = (
    "🏠 <b>Допоможу знайти житло у Львові</b>\n\n"
    "Переглядаю OLX, ЛУН і DIM.RIA та пишу, лише коли з'являється квартира чи кімната під твої умови.\n\n"
    "<blockquote><b>Без повторів.</b> Одне житло приходить один раз, навіть якщо його виклали п'ять агенцій.\n\n"
    "<b>Повна ціна.</b> Одразу з комуналкою й комісією.\n\n"
    "<b>Дорога.</b> Скільки йти до роботи чи навчання.\n\n"
    "<b>Обережність.</b> Попереджаю про ознаки шахрайства.</blockquote>\n\n"
    "Розкажи, що шукаєш. Це займе хвилину.")

HELP_TEXT = (
    "<b>Як це працює</b>\n"
    f"{FIND}: усе, що зараз підходить під твої фільтри, найкраще спочатку.\n"
    f"{SAVED}: збережене. Якщо ціна впаде або оголошення знімуть, я напишу.\n"
    f"{SETTINGS}: бюджет, місце, райони, сповіщення, пауза.\n\n"
    "<b>Що означають цифри</b>\n"
    "«≈… з комуналкою й комісією» це скільки виходить на місяць за перший рік. Комуналка приблизна, комісія поділена на 12.\n"
    "«~18 хв» це оцінка: в оголошенні немає точної адреси.\n\n"
    "<b>Щоб не втратити гроші</b>\n"
    "Не переказуй завдаток до огляду. Попроси показати документ на квартиру й паспорт власника. "
    "Якщо щось насторожує, натисни «Щось не так» під карткою.\n\n"
    "<b>Твої дані</b>\n"
    "Зберігаю ім'я в Telegram, фільтри, обране й те, які кнопки натиснуто, щоб покращувати бота. "
    "/delete видаляє все одразу.")
