"""Пошаговый опрос для подбора кабельной сборки в Telegram."""

from dataclasses import dataclass
from decimal import Decimal
from secrets import token_hex

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.ext import ContextTypes


@dataclass(frozen=True)
class CableOption:
    value: str | Decimal
    label: str


@dataclass(frozen=True)
class CableStep:
    field: str
    label: str
    options: tuple[CableOption, ...]


# Варианты с листа «Списки» в опроснике. Единицы в ключах полей задают
# формат значений для поиска, а подписи сохраняют единицы из опросника.
CABLE_TYPES = tuple(CableOption(name, name) for name in ("Стандартный", "Бортовой", "Фазостабильный"))
FREQUENCIES = tuple(
    CableOption(Decimal(ghz), ghz.replace(".", ",") + " ГГц")
    for ghz in ("2.5", "8", "11", "18", "26.5", "40", "50", "67")
)
CONNECTORS = tuple(
    CableOption(name, name)
    for name in (
        "Тип III вилка", "TNC вилка", "N вилка", "N розетка",
        "SMA вилка", "SMA розетка", "3,5 вилка", "3,5 розетка",
        "2,92 вилка", "2,92 розетка", "2,4 вилка", "2,4 розетка",
        "1,85 вилка", "1,85 розетка",
    )
)
LENGTHS = tuple(
    CableOption(Decimal(meters) * 1000, meters.replace(".", ",") + " м")
    for meters in ("0.3", "0.6", "1", "1.5", "2", "3", "6")
) + tuple(CableOption(inches * Decimal("25.4"), f"{inches}″") for inches in (25, 38, 48))
STEPS = (
    CableStep("cable_type", "Тип кабеля", CABLE_TYPES),
    CableStep("frequency_ghz", "Частота", FREQUENCIES),
    CableStep("connector_1", "Разъём 1", CONNECTORS),
    CableStep("connector_2", "Разъём 2", CONNECTORS),
    CableStep("length_mm", "Длина", LENGTHS),
)
TYPE_OPTIONS = {
    "Стандартный": {
        "length_mm": LENGTHS[:5],  # 0,3–2 м
    },
    "Бортовой": {
        "frequency_ghz": FREQUENCIES[1:],  # 8–67 ГГц
        "connector_1": CONNECTORS[2:],  # начиная с N
        "connector_2": CONNECTORS[2:],
        "length_mm": LENGTHS[2:7],  # 1–6 м
    },
    "Фазостабильный": {
        "frequency_ghz": FREQUENCIES[4:],  # 26,5–67 ГГц
        "connector_1": CONNECTORS[6:],  # начиная с 3,5
        "connector_2": CONNECTORS[6:],
        "length_mm": LENGTHS[7:],  # 25, 38 и 48 дюймов
    },
}
CALLBACK_PATTERN = r"^cable:(?:start|[0-9a-f]{12}:(?:[0-9]+|back|cancel|restart))$"


@dataclass(frozen=True)
class Selection:
    choices: tuple[CableOption, ...] = ()

    @property
    def parameters(self) -> dict[str, CableOption]:
        return {step.field: option for step, option in zip(STEPS, self.choices)}

    def current_options(self) -> tuple[CableOption, ...]:
        step = len(self.choices)
        if step == len(STEPS):
            return ()
        current = STEPS[step]
        if not self.choices:
            return current.options
        return TYPE_OPTIONS[self.choices[0].label].get(current.field, current.options)

    def screen(self, token: str) -> tuple[str, InlineKeyboardMarkup]:
        def button(label: str, action: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(label, callback_data=f"cable:{token}:{action}")

        step = len(self.choices)
        parameters = self.parameters
        summary = "\n".join(f"{item.label} — {parameters[item.field].label}" for item in STEPS[:step])
        if step == len(STEPS):
            text = f"Параметры кабельной сборки\n\n{summary}\n\nПрайс на кабели пока не подключён."
            rows = [[button("Начать заново", "restart")]]
        else:
            current = STEPS[step]
            text = f"Шаг {step + 1} из {len(STEPS)}. {current.label}"
            if summary:
                text = f"{summary}\n\n{text}"
            options_buttons = [button(option.label, str(index)) for index, option in enumerate(self.current_options())]
            rows = [options_buttons[index:index + 2] for index in range(0, len(options_buttons), 2)]

        navigation = [button("Отмена", "cancel")]
        if step:
            navigation.insert(0, button("Назад", "back"))
        return text, InlineKeyboardMarkup(rows + [navigation])


def cable_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Подобрать кабель", callback_data="cable:start")]])


async def start_cable_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    message = update.effective_message
    if not isinstance(message, Message):
        if query:
            await query.answer("Откройте подбор командой /cable.")
        return
    if query:
        await query.answer()

    selection = Selection()
    token = token_hex(6)
    text, keyboard = selection.screen(token)
    sent = await message.reply_text(text, reply_markup=keyboard)
    sessions = context.user_data.setdefault("cable_selection", {})
    sessions[message.chat_id] = (sent.message_id, token, selection)


async def handle_cable_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.data == "cable:start":
        await start_cable_selection(update, context)
        return

    message = query.message
    _, token, action = query.data.split(":")
    sessions = context.user_data.get("cable_selection", {})
    session = sessions.get(message.chat_id) if isinstance(message, Message) else None
    if session is None or session[:2] != (message.message_id, token):
        await query.answer("Эта кнопка устарела. Откройте подбор командой /cable.")
        return

    selection = session[2]
    if action == "cancel":
        await query.answer()
        await query.edit_message_text("Подбор кабеля отменён.", reply_markup=cable_start_keyboard())
        del sessions[message.chat_id]
        return
    if action == "restart":
        selection = Selection()
    elif action == "back":
        selection = Selection(selection.choices[:-1])
    else:
        options = selection.current_options()
        index = int(action)
        if index >= len(options):
            await query.answer("Выберите вариант на текущем шаге.")
            return
        selection = Selection((*selection.choices, options[index]))

    next_token = token_hex(6)
    text, keyboard = selection.screen(next_token)
    await query.answer()
    await query.edit_message_text(text, reply_markup=keyboard)
    sessions[message.chat_id] = (message.message_id, next_token, selection)
