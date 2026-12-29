"""The texts of the bot and the buttons under its messages.

The chat only brings news. Everything a person looks through or sets up is in
the web app, so there is one place for each thing.
"""
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from .cards import map_link, route_link


class Go(CallbackData, prefix="go"):
    """Do something with the bot itself."""
    to: str


# A listing id contains a colon itself, hence another separator
class Act(CallbackData, prefix="a", sep="|"):
    """Do something with a listing."""
    do: str
    ad: str


app_url = ""          # set once at startup


def open_app(label, page=""):
    """A button that opens the web app. Only under a message: opened from the keyboard
    below the text field, the app is not told who the person is."""
    return InlineKeyboardButton(text=label, web_app=WebAppInfo(url=f"{app_url}/{page}"))


def _button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data.pack())


def markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def welcome_buttons():
    return markup([[open_app("Налаштувати пошук", "#filters")]])


def search_buttons(paused=False):
    rows = [[open_app("Відкрити пошук")]]
    if paused:
        rows.insert(0, [_button("Увімкнути сповіщення", Go(to="resume"))])
    return markup(rows)


def delete_buttons():
    return markup([[_button("Так, видалити", Go(to="erase")), _button("Ні", Go(to="keep"))]])


def ad_buttons(ad, prefs, liked=False):
    def act(label, do):
        return _button(label, Act(do=do, ad=ad["id"]))

    rows = [[act("Прибрати" if liked else "❤️ Зберегти", "unlike" if liked else "like"),
             act("Не підходить", "hide")]]
    links = [InlineKeyboardButton(text="Оголошення", url=ad["url"])] if ad.get("url") else []
    route = route_link(ad, prefs)
    if route and ad.get("street_conf") != "район":
        links.append(InlineKeyboardButton(
            text="Маршрут" if prefs.has_place else "На мапі", url=route if prefs.has_place else map_link(ad)))
    if links:
        rows.append(links)
    rows.append([open_app("Детальніше", f"#ad={ad['id']}"), act("Щось не так", "report")])
    return markup(rows)


def report_buttons(ad_id):
    def act(label, do):
        return _button(label, Act(do=do, ad=ad_id))
    return markup([[act("Уже здано", "rented"), act("Схоже на шахраїв", "scam")], [act("← Назад", "back")]])


def hidden_buttons(ad_id):
    return markup([[_button("Повернути", Act(do="unhide", ad=ad_id))]])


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
    "Сюди пишу про нове житло під твої фільтри. Якщо збережене подешевшає або його знімуть, теж напишу.\n"
    "Усе, що підходить зараз, мапа, обране й фільтри в застосунку: кнопка «Пошук» біля поля вводу.\n"
    "/pause ставить сповіщення на паузу і знімає її.\n\n"
    "<b>Що означають цифри</b>\n"
    "«≈… з комуналкою й комісією» це скільки виходить на місяць за перший рік. Комуналка приблизна, комісія поділена на 12.\n"
    "«~18 хв» це оцінка: в оголошенні немає точної адреси.\n\n"
    "<b>Щоб не втратити гроші</b>\n"
    "Не переказуй завдаток до огляду. Попроси показати документ на квартиру й паспорт власника. "
    "Якщо щось насторожує, натисни «Щось не так» під карткою.\n\n"
    "<b>Твої дані</b>\n"
    "Зберігаю ім'я в Telegram, фільтри, обране й те, які кнопки натиснуто, щоб покращувати бота. "
    "/delete видаляє все одразу.")
