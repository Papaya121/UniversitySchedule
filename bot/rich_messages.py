from aiogram.methods import EditMessageText, TelegramMethod
from aiogram.types import InlineKeyboardMarkup, Message


# The pinned aiogram release predates these Bot API fields.
class SendRichMessage(TelegramMethod[Message]):
    __api_method__ = "sendRichMessage"
    __returning__ = Message

    chat_id: int
    message_thread_id: int | None = None
    rich_message: dict[str, str]
    reply_markup: InlineKeyboardMarkup | None = None


class EditRichMessage(EditMessageText):
    text: str | None = None
    rich_message: dict[str, str]
