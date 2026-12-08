import asyncio
import html
import os
from datetime import datetime
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from bot.database import Database
from bot.error_reporter import ErrorReporter
from bot.error_reporter import is_message_not_modified
from bot.keyboards import (
    MAIN_KEYBOARD_VERSION,
    admin_keyboard,
    admin_confirm_keyboard,
    admin_controls_keyboard,
    broadcast_audience_keyboard,
    broadcast_confirmation_keyboard,
    main_keyboard,
)
from bot.models import BOTH_SUBGROUPS
from bot.user_export import build_users_workbook


class AdminBroadcast(StatesGroup):
    choosing_audience = State()
    waiting_for_message = State()
    waiting_for_confirmation = State()


class AdminControl(StatesGroup):
    maintenance_confirm = State()
    shutdown_first = State()
    shutdown_second = State()
    shutdown_phrase = State()


def managed_service_name() -> str | None:
    service_name = os.environ.get("BOT_SERVICE_NAME")
    directories = {
        "university-schedule.service": Path("/home/papaya/UniversitySchedule"),
        "university-schedule-dev.service": Path("/home/papaya/UniversitySchedule-dev"),
    }
    expected = directories.get(service_name)
    if expected is None or Path.cwd().resolve() != expected.resolve():
        return None
    return service_name


def build_admin_router(
    bot: Bot, db: Database, admin_ids: set[int], reporter: ErrorReporter
) -> Router:
    router = Router(name="admin")

    def is_admin(user_id: int) -> bool:
        return user_id in admin_ids

    async def deny_callback(callback: CallbackQuery) -> None:
        await callback.answer("Доступно только администратору", show_alert=True)

    async def statistics_text() -> str:
        stats = await db.statistics()
        groups = stats["groups"]
        group_lines = "\n".join(
            f"• {html.escape(name)} — {count}" for name, count in groups[:20]
        ) or "• пока нет"
        if len(groups) > 20:
            group_lines += f"\n• …ещё {len(groups) - 20} групп"
        subgroup_counts = dict(stats["subgroups"])
        mode = await db.access_mode()
        return (
            "👑 <b>Панель администратора</b>\n\n"
            f"👥 Всего профилей: <b>{stats['total']}</b>\n"
            f"✅ Активных: <b>{stats['active']}</b>\n"
            f"🚫 Заблокировали бота: <b>{stats['blocked']}</b>\n"
            f"🆕 Новых сегодня: <b>{stats['new_today']}</b>\n"
            f"1️⃣ Первая подгруппа: <b>{subgroup_counts.get(1, 0)}</b>\n"
            f"2️⃣ Вторая подгруппа: <b>{subgroup_counts.get(2, 0)}</b>\n"
            f"Обе подгруппы: <b>{subgroup_counts.get(BOTH_SUBGROUPS, 0)}</b>\n"
            f"🔔 Уведомления о парах включены: <b>{stats['notifications']}</b>\n"
            f"✉️ Автоуведомлений сегодня: <b>{stats['deliveries_today']}</b>\n"
            f"🚨 Ошибок сегодня: <b>{stats['errors_today']}</b>\n"
            f"📣 Массовых рассылок: <b>{stats['broadcast_count']}</b> "
            f"({stats['broadcast_delivered']} доставлено)\n\n"
            f"🛑 Режим: <b>{'Пауза для пользователей' if mode == 'maintenance' else 'Обычный'}</b>\n\n"
            f"<b>Группы:</b>\n{group_lines}"
            f"\n\n<b>Версия 0.4.1</b>"
        )

    @router.message(Command("myid"))
    async def my_id(message: Message) -> None:
        await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>")

    @router.message(Command("admin"))
    async def admin_menu(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id):
            await message.answer("⛔ Эта команда доступна только администратору.")
            return
        await state.clear()
        await message.answer(await statistics_text(), reply_markup=admin_keyboard())

    @router.callback_query(F.data == "admin:stats")
    async def refresh_statistics(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await state.clear()
        try:
            await callback.message.edit_text(
                await statistics_text(), reply_markup=admin_keyboard()
            )
            await callback.answer("Обновлено")
        except TelegramBadRequest as error:
            if is_message_not_modified(error):
                await callback.answer("Статистика пока не изменилась")
                return
            raise

    async def show_controls(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        maintenance = await db.access_mode() == "maintenance"
        await callback.answer()
        await callback.message.edit_text(
            "🛑 <b>Отключения</b>\n\n"
            f"Режим для пользователей: <b>{'приостановлен' if maintenance else 'обычный'}</b>\n\n"
            "При паузе пользователи не получают автоматические уведомления и бот "
            "не отвечает им. Админка и ручная рассылка работают.\n\n"
            "Полное отключение останавливает и отключает systemd-сервис. "
            "Восстановить его можно только вручную на сервере.",
            reply_markup=admin_controls_keyboard(maintenance),
        )

    @router.callback_query(F.data == "admin:controls")
    async def controls(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await show_controls(callback, state)

    @router.callback_query(F.data == "admin:maintenance:request")
    async def request_maintenance(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        if await db.access_mode() == "maintenance":
            await show_controls(callback, state)
            return
        await state.set_state(AdminControl.maintenance_confirm)
        await callback.answer()
        await callback.message.edit_text(
            "⏸ <b>Приостановить бота для пользователей?</b>\n\n"
            "Обычные пользователи не смогут пользоваться ботом и не получат "
            "автоматические сообщения. Ты сможешь пользоваться ботом и отправлять "
            "ручную рассылку.",
            reply_markup=admin_confirm_keyboard("admin:maintenance:confirm"),
        )

    @router.callback_query(AdminControl.maintenance_confirm, F.data == "admin:maintenance:confirm")
    async def confirm_maintenance(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await db.set_access_mode("maintenance")
        await show_controls(callback, state)

    @router.callback_query(F.data == "admin:maintenance:off")
    async def disable_maintenance(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await db.set_access_mode("normal")
        await show_controls(callback, state)

    @router.callback_query(F.data == "admin:shutdown:request")
    async def request_shutdown(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        service_name = managed_service_name()
        if service_name is None:
            await callback.answer("Неизвестен systemd-сервис бота", show_alert=True)
            return
        await state.set_state(AdminControl.shutdown_first)
        await callback.answer()
        await callback.message.edit_text(
            "🔴 <b>Полностью отключить бота?</b>\n\n"
            "Он перестанет отвечать всем, включая администраторов. Рассылки тоже "
            "остановятся. Восстановление потребует доступа к серверу и ручного "
            "удаления маркера отключения.",
            reply_markup=admin_confirm_keyboard("admin:shutdown:first"),
        )

    @router.callback_query(AdminControl.shutdown_first, F.data == "admin:shutdown:first")
    async def confirm_shutdown_first(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await state.set_state(AdminControl.shutdown_second)
        await callback.answer()
        await callback.message.edit_text(
            "⚠️ <b>Подтверди ещё раз.</b>\n\n"
            "Этот рубильник отключит весь сервис. Кнопки админки после этого не помогут.",
            reply_markup=admin_confirm_keyboard("admin:shutdown:second"),
        )

    @router.callback_query(AdminControl.shutdown_second, F.data == "admin:shutdown:second")
    async def confirm_shutdown_second(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await state.set_state(AdminControl.shutdown_phrase)
        await callback.answer()
        await callback.message.edit_text(
            "Последний шаг: отправь отдельным сообщением точную фразу "
            "<code>ОТКЛЮЧИТЬ БОТА</code>. Для отмены отправь /cancel."
        )

    @router.message(AdminControl.shutdown_phrase, Command("cancel"))
    async def cancel_shutdown(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id):
            return
        await state.clear()
        await message.answer("Отключение отменено.", reply_markup=admin_keyboard())

    @router.message(AdminControl.shutdown_phrase)
    async def finish_shutdown(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id):
            return
        if message.text != "ОТКЛЮЧИТЬ БОТА":
            await message.answer("Фраза не совпала. Для отмены отправь /cancel.")
            return
        service_name = managed_service_name()
        if service_name is None:
            await message.answer("Неизвестен systemd-сервис. Отключение отменено.")
            await state.clear()
            return
        process = await asyncio.create_subprocess_exec(
            "systemctl", "--user", "disable", service_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if await process.wait() != 0:
            await message.answer("Не удалось отключить systemd-сервис. Бот продолжает работу.")
            await state.clear()
            return
        marker = db.path.parent / "bot-disabled"
        marker.touch(exist_ok=True)
        await state.clear()
        await message.answer(
            "🔴 Бот отключён. Сейчас остановлю сервис. Для восстановления "
            "нужно удалить маркер bot-disabled и вручную включить сервис."
        )
        await asyncio.create_subprocess_exec(
            "systemctl", "--user", "stop", service_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    @router.callback_query(F.data == "admin:broadcast")
    async def request_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        groups = await db.active_groups()
        await state.set_state(AdminBroadcast.choosing_audience)
        await state.set_data({"audience_groups": groups})
        await callback.answer()
        await callback.message.answer(
            "📣 <b>Кому отправить сообщение?</b>",
            reply_markup=broadcast_audience_keyboard(groups),
        )

    @router.callback_query(F.data == "admin:users_export")
    async def export_users(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await callback.answer("Готовлю Excel-файл…")
        try:
            users = await db.all_users()
            content = await asyncio.to_thread(build_users_workbook, users)
            filename = f"users-{datetime.now():%Y-%m-%d_%H-%M-%S}.xlsx"
            await callback.message.answer_document(
                BufferedInputFile(content, filename=filename),
                caption=f"Все пользователи бота: <b>{len(users)}</b>",
            )
        except Exception as error:
            await reporter.report("Выгрузка пользователей в Excel", error)
            await callback.message.answer(
                "Не удалось сформировать Excel-файл. Ошибка отправлена администратору."
            )

    @router.callback_query(
        AdminBroadcast.choosing_audience,
        F.data.startswith("admin:audience:"),
    )
    async def choose_audience(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        value = callback.data.rsplit(":", 1)[1]
        data = await state.get_data()
        groups = data.get("audience_groups", [])
        if value == "all":
            target_group = None
            audience_label = "всем активным пользователям"
        else:
            try:
                target_group = groups[int(value)]
            except (ValueError, IndexError, TypeError):
                await callback.answer("Список групп устарел", show_alert=True)
                return
            audience_label = f"группе {target_group}"
        await state.update_data(
            target_group=target_group,
            audience_label=audience_label,
        )
        await state.set_state(AdminBroadcast.waiting_for_message)
        await callback.answer()
        await callback.message.edit_text(
            f"Выбрана рассылка <b>{html.escape(audience_label)}</b>.\n\n"
            "Теперь отправь текст, фото, видео, документ или другое сообщение.\n\n"
            "Для отмены: /cancel"
        )

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id):
            return
        await state.clear()
        await message.answer("Действие отменено.", reply_markup=admin_keyboard())

    @router.message(AdminBroadcast.waiting_for_message)
    async def preview_broadcast(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id):
            await state.clear()
            return
        await state.update_data(source_chat_id=message.chat.id, source_message_id=message.message_id)
        await state.set_state(AdminBroadcast.waiting_for_confirmation)
        await message.answer("Вот как выглядит сообщение:")
        await bot.copy_message(message.chat.id, message.chat.id, message.message_id)
        target_group = (await state.get_data()).get("target_group")
        recipients = len(await db.active_users(group_name=target_group))
        audience_label = (await state.get_data()).get(
            "audience_label", "всем активным пользователям"
        )
        await message.answer(
            f"Отправить его <b>{html.escape(audience_label)}</b>? "
            f"Получателей: <b>{recipients}</b>.",
            reply_markup=broadcast_confirmation_keyboard(),
        )

    @router.callback_query(F.data == "admin:broadcast_cancel")
    async def cancel_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        await state.clear()
        await callback.answer("Отменено")
        await callback.message.edit_text("Рассылка отменена.")

    @router.callback_query(
        AdminBroadcast.waiting_for_confirmation,
        F.data == "admin:broadcast_confirm",
    )
    async def confirm_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await deny_callback(callback)
            return
        data = await state.get_data()
        source_chat_id = data.get("source_chat_id")
        source_message_id = data.get("source_message_id")
        target_group = data.get("target_group")
        if not source_chat_id or not source_message_id:
            await state.clear()
            await callback.answer("Сообщение устарело", show_alert=True)
            return
        await state.clear()
        await callback.answer("Рассылка началась")
        await callback.message.edit_text("⏳ Отправляю сообщение пользователям…")

        users = await db.active_users(group_name=target_group)
        delivered = 0
        failed = 0
        first_unexpected_error: Exception | None = None
        for user in users:
            chat_id = user["chat_id"]
            refresh_menu = False
            copied = False
            try:
                refresh_menu = await db.claim_menu_refresh(chat_id, MAIN_KEYBOARD_VERSION)
                copy_options = {"reply_markup": main_keyboard()} if refresh_menu else {}
                try:
                    await bot.copy_message(chat_id, source_chat_id, source_message_id, **copy_options)
                except TelegramRetryAfter as error:
                    await asyncio.sleep(error.retry_after)
                    await bot.copy_message(chat_id, source_chat_id, source_message_id, **copy_options)
                copied = True
                delivered += 1
            except TelegramForbiddenError:
                failed += 1
                await db.deactivate_user(chat_id)
            except Exception as error:
                failed += 1
                first_unexpected_error = first_unexpected_error or error
            finally:
                if refresh_menu and not copied:
                    await db.release_menu_refresh(chat_id, MAIN_KEYBOARD_VERSION)

        await db.record_broadcast(
            callback.from_user.id, len(users), delivered, failed, target_group
        )
        await callback.message.edit_text(
            "✅ <b>Рассылка завершена</b>\n\n"
            f"Доставлено: <b>{delivered}</b>\n"
            f"Не доставлено: <b>{failed}</b>",
            reply_markup=admin_keyboard(),
        )
        if first_unexpected_error:
            await reporter.report("Ошибки массовой рассылки", first_unexpected_error)

    return router
