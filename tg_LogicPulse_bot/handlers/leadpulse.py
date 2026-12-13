"""Private LeadPulse pilot in the existing LogicPulse bot; no AI calls."""
import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html import escape
import logging
import os
import secrets
import time
from pathlib import Path
from uuid import uuid4

import httpx
from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

router = Router(name="leadpulse")
logger = logging.getLogger(__name__)
OWNER = int((os.getenv("LEADPULSE_OWNER_ID", "") or "0"))
BASE = os.getenv("LEADPULSE_URL", "http://127.0.0.1:18080") + "/integrations/leadpulse"
STATUSES = {"new": "Новое", "contacted": "Ответили клиенту", "won": "Успех", "lost": "Неактуально"}
REMINDERS = {"pending": "ожидает срока", "claimed": "проверяется", "sent": "отправлено",
    "cancelled": "остановлено", "failed": "нужна проверка", "unknown": "доставка не подтверждена"}
VIEWS = {"a": ("Все", "all"), "n": ("Новые", "new"), "o": ("Просроченные", "overdue"),
         "r": ("Ответили", "contacted"), "c": ("Закрытые", "closed")}
SEARCHES = OrderedDict()
SEARCH_TTL = 3600


def view_suffix(view):
    base, separator, token = view.partition("~")
    if base not in VIEWS or (separator and (len(token) != 8 or any(c not in "0123456789abcdef" for c in token))):
        raise ValueError("Invalid view")
    return "" if view == "a" else ":" + view


def search_text(user, company_id, view):
    view_suffix(view)
    if "~" not in view:
        return ""
    key = (user, company_id, view.split("~", 1)[1])
    value = SEARCHES.get(key)
    if value is None or time.monotonic() - value[1] > SEARCH_TTL:
        SEARCHES.pop(key, None)
        raise LeadPulseError("Поиск устарел. Откройте /leadpulse и задайте его заново.")
    return value[0]


def remember_search(user, company_id, text):
    token = secrets.token_hex(4)
    while (user, company_id, token) in SEARCHES:
        token = secrets.token_hex(4)
    SEARCHES[(user, company_id, token)] = (text, time.monotonic())
    while len(SEARCHES) > 128:
        SEARCHES.popitem(last=False)
    return token


class LeadPulseError(Exception):
    pass


class LeadInput(StatesGroup):
    customer = State()
    contact = State()
    request = State()
    confirm = State()


class CompanyInput(StatesGroup):
    mode = State()
    name = State()
    sla = State()
    confirm = State()


class SearchInput(StatesGroup):
    query = State()


async def request(method, path, user, data=None, params=None):
    try:
        token = Path(os.getenv("LEADPULSE_TOKEN_FILE", "/opt/leadpulse/secrets/token")).read_text().strip()
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.request(method, BASE + path, json=data, params=params,
                headers={"Authorization": "Bearer " + token, "X-Telegram-User-Id": str(user)})
        if response.status_code == 409:
            if method == "PUT" and path.startswith("/companies/"):
                raise LeadPulseError("Не удалось сохранить компанию с этим ID. Начните новый черновик: /leadpulse.")
            raise LeadPulseError("Карточка изменилась. Откройте её заново; повторная заявка не создавалась.")
        if response.status_code in (403, 404):
            raise LeadPulseError("Обращение недоступно.")
        response.raise_for_status()
        return response.json()
    except (OSError, httpx.HTTPError):
        raise LeadPulseError("LeadPulse временно недоступен. Повторите действие позже.") from None


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows])


def allowed(target):
    message = target.message if isinstance(target, CallbackQuery) else target
    return (target.from_user is not None and target.from_user.id == OWNER and
            message is not None and message.chat.type == "private" and message.chat.id == OWNER)


async def deny(target):
    if isinstance(target, CallbackQuery):
        await target.answer("Пилот доступен владельцу в личном чате.", show_alert=True)
    else:
        await target.answer("LeadPulse: пилот доступен владельцу в личном чате.")


def deadline(stamp):
    return datetime.fromtimestamp(stamp, timezone(timedelta(hours=3))).strftime("%d.%m %H:%M МСК")


def card(row):
    return (f"<b>LeadPulse · {escape(STATUSES[row['status']])}</b>\n"
        f"Клиент: {escape(row['customer'])}\nКонтакт: {escape(row['contact'])}\n\n"
        f"{escape(row['request'])}\n\nПервый ответ до: {deadline(row['due_at'])}\n"
        f"Задача: <code>{escape(row['task_id'])}</code>\n"
        f"Напоминание: {escape(REMINDERS.get(row['reminder_state'], 'нужна проверка'))}")


def card_keys(row, view="a"):
    company_id, ident, version = row["company_id"], row["id"], row["version"]
    suffix = view_suffix(view)
    def action(status):
        code = {"contacted":"r", "won":"w", "lost":"l"}[status] if "~" in view else status
        return f"lp:a:{company_id}:{ident}:{version}:{code}{suffix}"
    rows = []
    if row["status"] == "new":
        rows.append([("Ответили клиенту", action("contacted"))])
    if row["status"] in ("new", "contacted"):
        rows.append([("Успех", action("won")), ("Неактуально", action("lost"))])
    rows.append([("К обращениям", f"lp:c:{company_id}:0{suffix}")])
    return keyboard(rows)


async def panel(message, user):
    data = await request("GET", "/companies", user)
    rows = []
    for c in data["items"]:
        name = c["name"]
        if c["demo"]:
            name = name.removeprefix("Демо:").strip() or name
        else:
            name = "Пилот · " + name
        rows.append([(name[:52], "lp:c:" + c["id"] + ":0")])
    if data.get("can_create"):
        rows.append([("Добавить компанию", "lp:company-new")])
    await message.answer("<b>LeadPulse</b>\nВыберите компанию.\n"
        "Демо — тестовые данные; пилот — отдельный кабинет для ваших обращений. "
        "Доступ остаётся только у владельца. Внешним клиентам сообщения не отправляются.",
        reply_markup=keyboard(rows),
        parse_mode="HTML")


@router.message(Command("leadpulse"))
async def command(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    await state.clear()
    try:
        await panel(message, message.from_user.id)
    except LeadPulseError as exc:
        await message.answer(str(exc))


@router.message(StateFilter(LeadInput, CompanyInput, SearchInput), Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    await state.clear()
    await message.answer("Черновик отменён. Данные не сохранены. /leadpulse")


@router.message(StateFilter(SearchInput), ~F.text.startswith("/"))
async def search_input(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    text = (message.text or "").strip()
    if not text or len(text) > 160:
        return await message.answer("Введите от 1 до 160 символов: имя клиента или часть запроса. /cancel")
    data = await state.get_data()
    company_id, base = data["company_id"], data["search_view"]
    token = remember_search(message.from_user.id, company_id, text)
    await state.clear()
    try:
        await company_panel(message, message.from_user.id, company_id, 0, base + "~" + token)
    except LeadPulseError as error:
        await message.answer(str(error))


@router.message(StateFilter(CompanyInput), ~F.text.startswith("/"))
async def company_input(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    current = await state.get_state()
    text = (message.text or "").strip()
    if current == CompanyInput.name.state:
        if not text or len(text) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in text):
            return await message.answer("Название: от 1 до 100 символов в одну строку.")
        await state.update_data(name=text)
        await state.set_state(CompanyInput.sla)
        await message.answer("За сколько минут нужен первый ответ? Целое число от 5 до 1440. Например: 30. /cancel")
    elif current == CompanyInput.sla.state:
        if not text.isascii() or not text.isdigit() or not 5 <= int(text) <= 1440:
            return await message.answer("Введите целое число минут от 5 до 1440, например 30.")
        await state.update_data(sla_minutes=int(text))
        await state.set_state(CompanyInput.confirm)
        data = await state.get_data()
        mode = "Демо — тестовая компания" if data["demo"] else "Кабинет для пилота"
        await message.answer(f"<b>Проверьте компанию</b>\n{escape(data['name'])}\n{mode}\n"
            f"Первый ответ: {data['sla_minutes']} мин. от сохранения обращения.\n\n"
            "Создаётся пустой кабинет. Сотрудники и клиенты автоматически не подключаются.",
            parse_mode="HTML", reply_markup=keyboard([[("Создать компанию", "lp:company-save")],
                                                     [("Отменить", "lp:home")]]))
    else:
        await message.answer("Выберите вариант кнопкой или начните заново: /leadpulse.")


@router.message(StateFilter(LeadInput), ~F.text.startswith("/"))
async def input_message(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    text = (message.text or "").strip()
    current = await state.get_state()
    if current == LeadInput.confirm.state:
        return await message.answer("Проверьте карточку и нажмите «Сохранить» или начните заново: /leadpulse.")
    limits = {LeadInput.customer.state: 100, LeadInput.contact.state: 200, LeadInput.request.state: 1500}
    if not text or len(text) > limits.get(current, 0):
        return await message.answer(f"Отправьте текст длиной от 1 до {limits.get(current, 1500)} символов.")
    if current == LeadInput.customer.state:
        await state.update_data(customer=text)
        await state.set_state(LeadInput.contact)
        await message.answer("Контакт клиента: телефон, @username или ссылка. Для демо можно написать «тестовый контакт».")
    elif current == LeadInput.contact.state:
        await state.update_data(contact=text)
        await state.set_state(LeadInput.request)
        await message.answer("Что нужно клиенту? Кратко опишите обращение.")
    elif current == LeadInput.request.state:
        await state.update_data(request=text, source_key=f"tg:{message.chat.id}:{message.message_id}")
        await state.set_state(LeadInput.confirm)
        data = await state.get_data()
        await preview(message, data)


async def preview(message, data):
    await message.answer(f"<b>Проверьте обращение</b>\nКлиент: {escape(data['customer'])}\n"
        f"Контакт: {escape(data['contact'])}\n\n{escape(data['request'])}\n\n"
        "После сохранения появится задача на первый ответ.",
        reply_markup=keyboard([[("Сохранить", "lp:save")], [("Отменить", "lp:home")]]),
        parse_mode="HTML")


async def company_panel(message, user, company_id, offset, view="a"):
    suffix = view_suffix(view)
    base = view.split("~", 1)[0]
    query = search_text(user, company_id, view)
    params = {"offset": offset}
    if base != "a":
        params["view"] = VIEWS[base][1]
    if query:
        listing = await request("POST", f"/companies/{company_id}/leads/search", user,
                                {"q":query, "view":VIEWS[base][1], "offset":offset})
    else:
        listing = await request("GET", f"/companies/{company_id}/leads", user, params=params)
    metrics = await request("GET", f"/companies/{company_id}/metrics", user)
    create_row = [("Добавить обращение", "lp:new:" + company_id)]
    if metrics.get("demo", True):
        create_row.append(("Пример", "lp:sample:" + company_id))
    rows = [create_row]
    token_suffix = "~" + view.split("~", 1)[1] if "~" in view else ""
    tabs = [("✓ " if key == base else "") + label for key, (label, _) in VIEWS.items()]
    filters = [(tabs[i], f"lp:c:{company_id}:0{view_suffix(key + token_suffix)}") for i, key in enumerate(VIEWS)]
    rows.extend([filters[:2], filters[2:4], filters[4:]])
    search_row = [("Поиск обращений", f"lp:s:{company_id}:{view}")]
    if query:
        search_row.append(("Сбросить поиск", f"lp:x:{company_id}:{base}"))
    rows.append(search_row)
    for row in listing["items"]:
        rows.append([(f"{STATUSES[row['status']]} · {row['customer'][:28]}",
                      f"lp:v:{company_id}:{row['id']}{suffix}")])
    navigation = []
    if offset:
        navigation.append(("Назад", f"lp:c:{company_id}:{max(0,offset-10)}{suffix}"))
    if listing["has_more"]:
        navigation.append(("Далее", f"lp:c:{company_id}:{offset+10}{suffix}"))
    if navigation:
        rows.append(navigation)
    rows.append([("Сводка за 7 дней", f"lp:r:{company_id}:7"),
                 ("За 14 дней", f"lp:r:{company_id}:14")])
    rows.append([("Выбор компании", "lp:home")])
    if listing["items"]:
        hint = "Выберите обращение из списка или добавьте новое."
    elif query and not listing.get("total", 0):
        hint = "По этому запросу обращений нет. Измените запрос или нажмите «Сбросить поиск»."
    elif base != "a" and not listing.get("total", 0):
        hint = "В этом фильтре обращений нет. Нажмите «Все», чтобы вернуться к общему списку."
    elif metrics["total"]:
        hint = "На этой странице обращений нет. Вернитесь назад."
    else:
        hint = ("Пустой список — добавьте обращение или откройте пример." if metrics.get("demo", True)
                else "Пока обращений нет — добавьте первое обращение.")
    label = "Демонстрационные данные" if metrics.get("demo", True) else "Данные пилота"
    found = listing.get("total", metrics["total"])
    search_label = f"Поиск: {escape(query)}\n" if query else ""
    text = (f"<b>{escape(metrics['company'])}</b>\n{label}\n"
        f"Обращений: {metrics['total']} · новых: {metrics['new']} · просрочено: {metrics['overdue']}\n"
        f"Отметили ответ: {metrics['responded']} · в срок: {metrics['within_sla']}\n"
        f"Успех: {metrics['won']} · напоминания требуют проверки: {metrics['reminders_need_review']}\n"
        f"Счётчики компании — за всё время.\n{search_label}Фильтр: {VIEWS[base][0]} · найдено: {found}\n\n"
        + hint)
    await message.answer(text, reply_markup=keyboard(rows), parse_mode="HTML")


async def summary(message, user, company_id, days):
    if days not in (7, 14):
        raise ValueError("Unsupported report period")
    data = await request("GET", f"/companies/{company_id}/metrics", user, params={"days": days})
    label = "Демонстрационные данные" if data["demo"] else "Данные пилота"
    responded = data["responded"]
    rate = f"{100 * data['within_sla'] / responded:.1f}%" if responded else "нет отмеченных ответов"
    average = data["mean_response_minutes"]
    average_text = f"{average:.1f} мин." if average is not None else "нет отмеченных ответов"
    text = (f"<b>LeadPulse · Сводка за {days} дней</b>\n{escape(data['company'])}\n{label}\n"
        f"{deadline(data['period_from'])} — {deadline(data['period_to'])}\n"
        "Выборка: обращения, сохранённые в этот период; статусы на момент отчёта.\n\n"
        f"Обращений: {data['total']}\nНовых без ответа: {data['new']} · просрочено: {data['overdue']}\n"
        f"Отметили ответ: {responded} · в срок: {data['within_sla']}\n"
        f"Доля в срок среди отмеченных ответов: {rate}\nСреднее время до отметки ответа: {average_text}\n"
        f"Успех: {data['won']} · неактуально: {data['lost']}\n"
        f"Напоминания требуют проверки: {data['reminders_need_review']}\n\n"
        "Время считается от сохранения обращения. Отметка ответа не подтверждает доставку клиенту.")
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard([
        [("7 дней", f"lp:r:{company_id}:7"), ("14 дней", f"lp:r:{company_id}:14")],
        [("К обращениям", f"lp:c:{company_id}:0")]]))


@router.callback_query(F.data.startswith("lp:"))
async def callback(query: CallbackQuery, state: FSMContext):
    if not allowed(query):
        return await deny(query)
    await query.answer()
    try:
        parts = query.data.split(":")
        action = parts[1]
        user = query.from_user.id
        if action == "home":
            await state.clear()
            await panel(query.message, user)
        elif action == "company-new":
            access = await request("GET", "/companies", user)
            if not access.get("can_create"):
                return await query.message.answer("Создание компаний не настроено. Существующие компании доступны через /leadpulse.")
            await state.clear()
            await state.set_state(CompanyInput.mode)
            await query.message.answer("Какую компанию добавить? Для вымышленных данных выбирайте демо.",
                reply_markup=keyboard([[("Тестовая компания", "lp:company-mode:demo")],
                                       [("Компания для пилота", "lp:company-mode:pilot")],
                                       [("Отменить", "lp:home")]]))
        elif action == "company-mode":
            if await state.get_state() != CompanyInput.mode.state or parts[2] not in ("demo", "pilot"):
                return await query.message.answer("Черновик устарел. Начните заново: /leadpulse.")
            # Short IDs keep every Telegram callback within its 64-byte limit.
            await state.update_data(company_id="p" + uuid4().hex[:8], demo=parts[2] == "demo")
            await state.set_state(CompanyInput.name)
            await query.message.answer("Название компании? До 100 символов в одну строку. /cancel")
        elif action == "company-save":
            data = await state.get_data()
            if await state.get_state() != CompanyInput.confirm.state:
                return await query.message.answer("Черновик уже обработан или устарел. Откройте /leadpulse.")
            payload = {key:data[key] for key in ("name", "sla_minutes", "demo")}
            result = await request("PUT", f"/companies/{data['company_id']}", user, payload)
            await state.clear()
            saved = result["company"]
            await query.message.answer(f"Компания сохранена: {escape(saved['name'])}. Первый ответ за {saved['sla_minutes']} мин.",
                parse_mode="HTML", reply_markup=keyboard([[("Открыть компанию", f"lp:c:{saved['id']}:0")],
                                                         [("Выбор компании", "lp:home")]]))
        elif action == "c":
            view = parts[4] if len(parts) > 4 else "a"
            view_suffix(view)
            await state.clear()
            await company_panel(query.message, user, parts[2], int(parts[3]), view)
        elif action == "s":
            view = parts[3]
            search_text(user, parts[2], view)
            await request("GET", f"/companies/{parts[2]}/metrics", user)
            await state.clear()
            await state.update_data(company_id=parts[2], search_view=view.split("~", 1)[0])
            await state.set_state(SearchInput.query)
            await query.message.answer("Введите имя клиента или часть текста заявки — от 1 до 160 символов. Отмена: /cancel.")
        elif action == "x":
            view = parts[3]
            if view not in VIEWS:
                raise ValueError("Invalid view")
            await state.clear()
            await company_panel(query.message, user, parts[2], 0, view)
        elif action == "r":
            await state.clear()
            await summary(query.message, user, parts[2], int(parts[3]))
        elif action in ("new", "sample"):
            company_id = parts[2]
            # Read access before creating a draft, including a forged callback.
            access = await request("GET", f"/companies/{company_id}/metrics", user)
            if action == "sample" and not access.get("demo", True):
                return await query.message.answer("Пример доступен только в демокомпании. Для теста выберите демо через /leadpulse.")
            await state.clear()
            await state.update_data(company_id=company_id)
            if action == "new":
                await state.set_state(LeadInput.customer)
                await query.message.answer("Имя клиента или название организации? Отмена: /cancel.")
            else:
                data = {"company_id": company_id, "customer": "Демо-клиент",
                    "contact": "Тестовый контакт — не использовать для отправки",
                    "request": "Нужна диагностика ноутбука и стоимость ремонта." if company_id == "repair"
                               else "Нужен короткий ролик о компании. Уточнить сроки и бюджет.",
                    "source_key": f"demo:{query.message.chat.id}:{query.message.message_id}"}
                await state.update_data(**data)
                await state.set_state(LeadInput.confirm)
                await preview(query.message, data)
        elif action == "save":
            data = await state.get_data()
            if await state.get_state() != LeadInput.confirm.state or "source_key" not in data:
                return await query.message.answer("Черновик уже обработан или устарел. Откройте /leadpulse.")
            payload = {key: data[key] for key in ("source_key", "customer", "contact", "request")}
            result = await request("POST", f"/companies/{data['company_id']}/leads", user, payload)
            await state.clear()
            row = result["lead"]
            await query.message.answer(card(row), reply_markup=card_keys(row), parse_mode="HTML")
        elif action == "v":
            view = parts[4] if len(parts) > 4 else "a"
            search_text(user, parts[2], view)
            row = await request("GET", f"/companies/{parts[2]}/leads/{parts[3]}", user)
            await query.message.answer(card(row), reply_markup=card_keys(row, view), parse_mode="HTML")
        elif action == "a":
            view = parts[6] if len(parts) > 6 else "a"
            search_text(user, parts[2], view)
            row = await request("PATCH", f"/companies/{parts[2]}/leads/{parts[3]}", user,
                {"expected_version": int(parts[4]), "status": {"r":"contacted", "w":"won", "l":"lost"}.get(parts[5],parts[5])})
            await query.message.answer(card(row), reply_markup=card_keys(row, view), parse_mode="HTML")
    except (LeadPulseError, ValueError, IndexError) as exc:
        await query.message.answer(str(exc) if isinstance(exc, LeadPulseError) else "Кнопка устарела. Откройте /leadpulse.")


async def notify_once(bot):
    data = await request("POST", "/reminders/claim", OWNER)
    for item in data["items"]:
        row, token = item["lead"], item["token"]
        path = f"/companies/{row['company_id']}/leads/{row['id']}"
        ready = await request("GET", path + "/reminder-ready", OWNER, params={"token": token})
        outcome = "cancelled"
        if ready["active"]:
            try:
                await bot.send_message(item["chat_id"], "Срок первого ответа истёк.\n\n" + card(row),
                    reply_markup=card_keys(row), parse_mode="HTML")
                outcome = "sent"
            except asyncio.CancelledError:
                raise
            except Exception:
                # A timeout may mean Telegram accepted it. Do not retry blindly.
                outcome = "unknown"
        await request("POST", path + "/reminder-result", OWNER, {"token": token, "outcome": outcome})


async def reminder_loop(bot):
    while True:
        try:
            await notify_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("LeadPulse reminder iteration failed: %s", type(exc).__name__)
        await asyncio.sleep(30)

