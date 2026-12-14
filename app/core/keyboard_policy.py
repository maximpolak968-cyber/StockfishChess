"""
Политика кнопок бота: всё управление живёт в Mini App.

Бот больше не показывает меню. Этот слой стоит на всех исходящих запросах бота и
переписывает кнопки под сообщениями, чтобы не править каждое место отправки:

- ссылка на страницу нашего сервера (доска партии) → кнопка web_app: доска открывается
  прямо внутри Telegram;
- кнопки админских заявок (adm_*) → «Открыть в приложении» на разделе «Админ»;
- ответ админа в поддержку (support_reply_*) остаётся: это не меню, а рабочий инструмент;
- согласие с правилами честной игры (fp_ack*) и ссылка-вызов на партию остаются: без них
  друг не войдёт в партию на деньги;
- остальные кнопки (меню, выбор времени, подтверждения) убираются; если под сообщением
  были кнопки и ничего не осталось — ставится одна кнопка «Играть».
"""
from typing import Optional

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.core.config import PUBLIC_BASE, BOT_USERNAME

KEEP_CALLBACK_PREFIXES = ("support_reply_", "fp_ack")
ADMIN_CALLBACK_PREFIXES = ("adm_dep_", "adm_wd_", "admin_")


def app_url(screen: str = "") -> str:
    return f"{PUBLIC_BASE}/app" + (f"#{screen}" if screen else "")


def open_button(text: str, url: str) -> InlineKeyboardButton:
    """web_app работает только по https; локально падаем обратно на обычную ссылку."""
    if url.startswith("https://"):
        return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))
    return InlineKeyboardButton(text=text, url=url)


def play_keyboard(text: str = "♟ Играть", screen: str = "") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[open_button(text, app_url(screen))]])


# Ссылки, которые бот может показывать как есть: оплата и выплаты в @CryptoBot
KEEP_URL_PREFIXES = ("https://t.me/CryptoBot", "https://t.me/CryptoTestnetBot", "https://t.me/send?",
                     "https://pay.crypt.bot", "https://testnet-pay.crypt.bot",
                     f"https://t.me/{BOT_USERNAME}?start=join_")


def rewrite_markup(markup) -> Optional[InlineKeyboardMarkup]:
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup
    rows, admin, had_buttons = [], False, False
    for row in markup.inline_keyboard:
        new_row = []
        for b in row:
            had_buttons = True
            if b.web_app:
                new_row.append(b)
            elif b.url and PUBLIC_BASE and b.url.startswith(PUBLIC_BASE):
                new_row.append(open_button(b.text, b.url))
            elif b.url and b.url.startswith(KEEP_URL_PREFIXES):
                new_row.append(b)
            elif b.callback_data and b.callback_data.startswith(KEEP_CALLBACK_PREFIXES):
                new_row.append(b)
            elif b.callback_data and b.callback_data.startswith(ADMIN_CALLBACK_PREFIXES):
                admin = True
        if new_row:
            rows.append(new_row)
    if admin:
        rows.append([open_button("👑 Открыть в приложении", app_url("admin"))])
    if not rows:
        return play_keyboard() if had_buttons else None
    return InlineKeyboardMarkup(inline_keyboard=rows)


class KeyboardPolicy(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        markup = getattr(method, "reply_markup", None)
        if isinstance(markup, InlineKeyboardMarkup):
            method.reply_markup = rewrite_markup(markup)
        return await make_request(bot, method)
