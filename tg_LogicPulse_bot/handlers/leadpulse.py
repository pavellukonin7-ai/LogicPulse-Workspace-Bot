"""Private LeadPulse pilot in the existing LogicPulse bot; no AI calls."""
import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html import escape
import logging
import os
import re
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
STATUSES = {"new": "Новое", "contacted": "Ответили клиенту", "in_progress":"В работе",
            "waiting":"Ждём клиента", "won": "Успех", "lost": "Неактуально"}
REMINDERS = {"pending": "ожидает срока", "claimed": "проверяется", "sent": "отправлено",
    "cancelled": "остановлено", "failed": "нужна проверка", "unknown": "доставка не подтверждена"}
VIEWS = {"a": ("Все", "all"), "n": ("Без ответа", "new"), "o": ("Просроченные", "overdue"),
         "r": ("Ответили", "contacted"), "c": ("Закрытые", "closed"),
         "i": ("В работе","in_progress"),"w": ("Ждём клиента","waiting"),"f": ("К контакту","followup")}
SEARCHES = OrderedDict()
SEARCH_TTL = 3600
EDIT_CARDS = OrderedDict()


def remember_card(row,view):
    token=secrets.token_hex(6)
    while token in EDIT_CARDS:
        token=secrets.token_hex(6)
    EDIT_CARDS[token]={"company_id":row["company_id"],"lead_id":row["id"],
        "expected_version":row["version"],"view":view,"owner":OWNER,"at":time.monotonic(),
        "contact_operation_id":(row.get("next_contact") or {}).get("operation_id")}
    while len(EDIT_CARDS)>256:
        EDIT_CARDS.popitem(last=False)
    return token


def edit_card(user,token):
    data=EDIT_CARDS.get(token)
    if not data or data["owner"]!=user or time.monotonic()-data["at"]>SEARCH_TTL:
        EDIT_CARDS.pop(token,None)
        raise LeadPulseError("Карточка устарела. Откройте /leadpulse и выберите обращение заново.")
    search_text(user,data["company_id"],data["view"])
    return data.copy()


def parse_contact_time(text,now=None):
    if not re.fullmatch(r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}",text):
        raise ValueError("Use DD.MM.YYYY HH:MM")
    stamp=datetime.strptime(text,"%d.%m.%Y %H:%M").replace(tzinfo=timezone(timedelta(hours=3))).timestamp()
    now=time.time() if now is None else now
    if not now<stamp<=now+366*86400:
        raise ValueError("Use a future date within one year")
    return stamp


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


class NoteInput(StatesGroup):
    text = State()
    confirm = State()


class ContactInput(StatesGroup):
    date = State()
    action = State()
    confirm = State()


async def request(method, path, user, data=None, params=None):
    try:
        token = Path(os.getenv("LEADPULSE_TOKEN_FILE", "/opt/leadpulse/secrets/token")).read_text().strip()
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.request(method, BASE + path, json=data, params=params,
                headers={"Authorization": "Bearer " + token, "X-Telegram-User-Id": str(user)})
        if response.status_code == 409:
            if method == "PUT" and path.startswith("/companies/") and "/leads/" not in path:
                raise LeadPulseError("Не удалось сохранить компанию с этим ID. Начните новый черновик: /leadpulse.")
            raise LeadPulseError("Карточка изменилась. Откройте её заново; повторная заявка не создавалась.")
        if response.status_code in (403, 404):
            raise LeadPulseError("Обращение недоступно.")
        if response.status_code == 422:
            raise LeadPulseError("Проверьте текст и дату. Для контакта нужна будущая дата в пределах года.")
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
    response = (f"Первый ответ отмечен: {deadline(row['responded_at'])}" if row.get("responded_at") is not None
                else f"Первый ответ до: {deadline(row['due_at'])}")
    text = (f"<b>LeadPulse · {escape(STATUSES[row['status']])}</b>\n"
        f"Клиент: {escape(row['customer'])}\nКонтакт: {escape(row['contact'])}\n\n"
        f"{escape(row['request'])}\n\n{response}\n"
        f"Задача: <code>{escape(row['task_id'])}</code>\n"
        f"Напоминание о первом ответе: {escape(REMINDERS.get(row['reminder_state'], 'нужна проверка'))}")
    if "note_count" in row:
        text+=f"\nЗаметок: {row['note_count']}"
    followup=row.get("next_contact")
    if followup:
        text+=(f"\n\n<b>Следующий контакт: {deadline(followup['due_at'])}</b>\n"
               f"{escape(followup['action'])}\nНапоминание владельцу: "
               f"{escape(REMINDERS.get(followup['state'],'нужна проверка'))}")
    return text


def card_keys(row, view="a"):
    company_id, ident, version = row["company_id"], row["id"], row["version"]
    suffix = view_suffix(view)
    context=remember_card(row,view)
    def action(status):
        code = {"contacted":"r", "won":"w", "lost":"l"}[status] if "~" in view else status
        callback=f"lp:a:{company_id}:{ident}:{version}:{code}{suffix}"
        return callback if len(callback.encode())<=64 else f"lp:e:{context}:set-{status}"
    rows = []
    if row["status"] in ("new","in_progress","waiting") and row.get("responded_at") is None:
        rows.append([("Ответили клиенту", action("contacted"))])
    if row["status"] not in ("won", "lost"):
        rows.append([("Успех", action("won")), ("Неактуально", action("lost"))])
        rows.append([("Сменить статус",f"lp:e:{context}:status"),
                     ("Следующий контакт",f"lp:e:{context}:contact")])
        if (row.get("next_contact") or {}).get("operation_id"):
            rows.append([("Связались",f"lp:e:{context}:complete")])
    rows.append([("Заметки",f"lp:e:{context}:notes")])
    rows.append([("К обращениям", f"lp:c:{company_id}:0{suffix}")])
    return keyboard(rows)


async def panel(message, user):
    data = await request("GET", "/companies", user)
    rows = [[("Контакты на сегодня", "lp:g:today:0")],
            [("Просроченные контакты", "lp:g:overdue:0")]]
    for c in data["items"]:
        name = c["name"]
        if c["demo"]:
            name = name.removeprefix("Демо:").strip() or name
        else:
            name = "Пилот · " + name
        rows.append([(name[:52], "lp:c:" + c["id"] + ":0")])
    if data.get("can_create"):
        rows.append([("Добавить компанию", "lp:company-new")])
    await message.answer("<b>LeadPulse</b>\nВыберите компанию или откройте контакты.\n"
        "Демо — тестовые данные; пилот — отдельный кабинет для ваших обращений. "
        "Доступ остаётся только у владельца. Внешним клиентам сообщения не отправляются.",
        reply_markup=keyboard(rows),
        parse_mode="HTML")


async def agenda_panel(message, user, view, offset):
    if view not in ("today", "overdue") or not 0 <= offset <= 1_000_000:
        raise ValueError("Invalid agenda page")
    data = await request("GET", "/agenda", user, params={"view":view, "offset":offset})
    title = "Контакты на сегодня" if view == "today" else "Просроченные контакты"
    period = ("Предстоящие до конца дня по Москве." if view == "today"
              else "Срок контакта уже прошёл; выполненные планы скрыты.")
    rows = [[("Сегодня", "lp:g:today:0"), ("Просроченные", "lp:g:overdue:0")]]
    for row in data["items"]:
        name = row["company_name"]
        if row["company_demo"] and not name.startswith("Демо"):
            name = "Демо · " + name
        due = datetime.fromtimestamp(row["next_contact"]["due_at"], timezone(timedelta(hours=3)))
        label = f"{due:%d.%m %H:%M} · {name[:18]} · {row['customer'][:20]}"
        context = remember_card(row, "a")
        rows.append([(label, f"lp:e:{context}:card")])
    navigation = []
    if offset:
        navigation.append(("Назад", f"lp:g:{view}:{max(0,offset-10)}"))
    if data["has_more"]:
        navigation.append(("Далее", f"lp:g:{view}:{offset+10}"))
    if navigation:
        rows.append(navigation)
    rows.append([("Обновить", f"lp:g:{view}:{offset}"), ("Компании", "lp:home")])
    hint = ("Выберите контакт, чтобы открыть актуальную карточку заявки." if data["items"] else
            "На этой странице контактов нет. Вернитесь назад." if data["total"] else
            "Предстоящих контактов на сегодня нет." if view == "today" else "Просроченных контактов нет.")
    await message.answer(f"<b>LeadPulse · {title}</b>\nВсе ваши компании · МСК\n{period}\n"
        f"Контактов: {data['total']} · обновлено {deadline(data['as_of'])}\n\n{hint}",
        parse_mode="HTML", reply_markup=keyboard(rows))


@router.message(Command("leadpulse"))
async def command(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    await state.clear()
    try:
        await panel(message, message.from_user.id)
    except LeadPulseError as exc:
        await message.answer(str(exc))


@router.message(StateFilter(LeadInput, CompanyInput, SearchInput, NoteInput, ContactInput), Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    if not allowed(message):
        return await deny(message)
    await state.clear()
    await message.answer("Черновик отменён. Данные не сохранены. /leadpulse")


def lead_path(data):
    return f"/companies/{data['company_id']}/leads/{data['lead_id']}"


def edit_confirmation(data):
    token=data["operation_id"]
    return keyboard([[("Сохранить",f"lp:edit-save:{token}")],
                     [("Отменить",f"lp:edit-cancel:{token}")]])


async def show_notes(message,user,data,token,offset=0):
    if offset<0:
        raise ValueError("Invalid page")
    history=await request("GET",lead_path(data)+"/notes",user,params={"offset":offset})
    text=f"<b>Заметки LeadPulse · {history['total']}</b>\n"
    for note in history["items"]:
        text+=f"\n{deadline(note['at'])}\n{escape(note['text'])}\n"
    if not history["items"]:
        text+="\nЗдесь пока нет заметок." if not history["total"] else "\nНа этой странице заметок нет."
    rows=[[("Добавить заметку",f"lp:e:{token}:add-note")]]
    navigation=[]
    if offset:
        navigation.append(("Назад",f"lp:e:{token}:page-{max(0,offset-3)}"))
    if history["has_more"]:
        navigation.append(("Далее",f"lp:e:{token}:page-{offset+3}"))
    if navigation:
        rows.append(navigation)
    rows.append([("К карточке",f"lp:e:{token}:card")])
    await message.answer(text,parse_mode="HTML",reply_markup=keyboard(rows))


async def edit_action(query,state,token,command):
    user=query.from_user.id
    data=edit_card(user,token)
    path=lead_path(data)
    if command=="complete-save":
        if not data.get("contact_operation_id"):
            raise LeadPulseError("План контакта устарел. Откройте карточку заново.")
        row=await request("POST",path+"/next-contact/complete",user,
            {"expected_version":data["expected_version"],"operation_id":data["contact_operation_id"]})
        await state.clear()
        await query.message.answer("Контакт отмечен как выполненный и сохранён в заметках. "
            "Текущее состояние заявки — в карточке ниже.")
        return await query.message.answer(card(row),reply_markup=card_keys(row,data["view"]),parse_mode="HTML")
    if command.startswith("set-"):
        status=command.removeprefix("set-")
        if status not in STATUSES or status=="new":
            raise ValueError("Invalid status")
        row=await request("PATCH",path,user,{"expected_version":data["expected_version"],"status":status})
        await state.clear()
        return await query.message.answer(card(row),reply_markup=card_keys(row,data["view"]),parse_mode="HTML")
    row=await request("GET",path,user)
    if command=="complete":
        contact=row.get("next_contact")
        if (row["status"] in ("won","lost") or not contact or
                row["version"]!=data["expected_version"] or not data.get("contact_operation_id") or
                contact.get("operation_id")!=data["contact_operation_id"]):
            raise LeadPulseError("План контакта изменился. Откройте карточку заново.")
        await state.clear()
        return await query.message.answer("<b>Отметить контакт как выполненный?</b>\n"
            f"{deadline(contact['due_at'])}\n{escape(contact['action'])}\n\n"
            "План останется в истории заметок. Заявка и отметка первого ответа не изменятся.",
            parse_mode="HTML",reply_markup=keyboard([[("Подтвердить контакт",f"lp:e:{token}:complete-save")],
                [("Отменить",f"lp:e:{token}:card")]]))
    data["expected_version"]=row["version"]
    token=remember_card(row,data["view"])
    await state.clear()
    if command=="card":
        return await query.message.answer(card(row),reply_markup=card_keys(row,data["view"]),parse_mode="HTML")
    if command=="notes" or command.startswith("page-"):
        return await show_notes(query.message,user,data,token,int(command[5:]) if command.startswith("page-") else 0)
    if command=="status":
        if row["status"] in ("won","lost"):
            return await query.message.answer("Закрытая заявка не переоткрывается.")
        options=[(STATUSES[s],f"lp:e:{token}:set-{s}") for s in STATUSES if s not in ("new",row["status"])]
        return await query.message.answer("Выберите статус. «В работе» и «Ждём клиента» не отмечают первый ответ.",
            reply_markup=keyboard([[item] for item in options]+[[("К карточке",f"lp:e:{token}:card")]]))
    data["operation_id"]=uuid4().hex
    if command=="add-note":
        await state.update_data(**data,kind="note")
        await state.set_state(NoteInput.text)
        return await query.message.answer("Заметка к этой заявке: от 1 до 1000 символов. Текст останется в истории. /cancel")
    if command in ("contact","date","clear"):
        if row["status"] in ("won","lost"):
            return await query.message.answer("Для закрытой заявки следующий контакт не назначается.")
        if command=="contact" and row.get("next_contact"):
            return await query.message.answer("Следующий контакт уже назначен. Изменить дату или убрать его?",
                reply_markup=keyboard([[("Изменить контакт",f"lp:e:{token}:date")],
                    [("Убрать контакт",f"lp:e:{token}:clear")],[("К карточке",f"lp:e:{token}:card")]]))
        await state.update_data(**data,kind="contact")
        if command=="clear":
            await state.update_data(due_at=None,action="")
            await state.set_state(ContactInput.confirm)
            return await query.message.answer("Убрать следующий контакт и остановить его напоминание?",
                reply_markup=edit_confirmation(await state.get_data()))
        await state.set_state(ContactInput.date)
        return await query.message.answer("Когда связаться? Введите ДД.ММ.ГГГГ ЧЧ:ММ по московскому времени. "
            "Например: "+(datetime.now(timezone(timedelta(hours=3)))+timedelta(days=1)).strftime("%d.%m.%Y 12:00")+". /cancel")
    raise ValueError("Unknown action")


@router.message(StateFilter(NoteInput, ContactInput), ~F.text.startswith("/"))
async def edit_input(message: Message,state: FSMContext):
    if not allowed(message):
        return await deny(message)
    data=await state.get_data()
    current=await state.get_state()
    text=(message.text or "").strip()
    if current==NoteInput.text.state:
        if not text or len(text)>1000:
            return await message.answer("Введите заметку от 1 до 1000 символов. /cancel")
        await state.update_data(note_text=text)
        await state.set_state(NoteInput.confirm)
        return await message.answer("<b>Сохранить заметку?</b>\n"+escape(text),parse_mode="HTML",
                                    reply_markup=edit_confirmation(data))
    if current==ContactInput.date.state:
        try:
            stamp=parse_contact_time(text)
        except ValueError:
            return await message.answer("Нужна будущая дата в пределах года: ДД.ММ.ГГГГ ЧЧ:ММ, время московское. /cancel")
        await state.update_data(due_at=stamp)
        await state.set_state(ContactInput.action)
        return await message.answer("Что сделать при контакте? Например: уточнить решение. До 300 символов. /cancel")
    if current==ContactInput.action.state:
        if not text or len(text)>300:
            return await message.answer("Опишите действие: от 1 до 300 символов. /cancel")
        await state.update_data(action=text)
        await state.set_state(ContactInput.confirm)
        return await message.answer(f"<b>Запланировать контакт?</b>\n{deadline(data['due_at'])}\n{escape(text)}\n\n"
            "Напоминание придёт владельцу. Клиенту бот не пишет.",parse_mode="HTML",reply_markup=edit_confirmation(data))
    await message.answer("Проверьте черновик и нажмите «Сохранить» или /cancel.")


async def save_edit(query,state,operation_id,cancel=False):
    data=await state.get_data()
    current=await state.get_state()
    if data.get("operation_id")!=operation_id or not current or not current.startswith(("NoteInput:","ContactInput:")):
        return await query.message.answer("Черновик уже обработан или устарел. Откройте /leadpulse.")
    user=query.from_user.id
    path=lead_path(data)
    search_text(user,data["company_id"],data["view"])
    if not cancel:
        if current==NoteInput.confirm.state:
            await request("PUT",path+"/notes/"+operation_id,user,
                {"expected_version":data["expected_version"],"text":data["note_text"]})
        elif current==ContactInput.confirm.state:
            await request("PUT",path+"/next-contact",user,{key:data[key] for key in
                ("expected_version","operation_id","due_at","action")})
        else:
            return await query.message.answer("Сначала заполните и проверьте черновик. /cancel")
    await state.clear()
    row=await request("GET",path,user)
    await query.message.answer("Изменения отменены." if cancel else "Сохранено.")
    await query.message.answer(card(row),reply_markup=card_keys(row,data["view"]),parse_mode="HTML")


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
    rows.extend(filters[i:i+2] for i in range(0,len(filters),2))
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
        f"Обращений: {metrics['total']} · без первого ответа: {metrics['new']} · просрочено: {metrics['overdue']}\n"
        f"Отметили ответ: {metrics['responded']} · в срок: {metrics['within_sla']}\n"
        f"Успех: {metrics['won']} · напоминания требуют проверки: {metrics['reminders_need_review']}\n"
        f"Напоминания о контакте требуют проверки: {metrics.get('contact_reminders_need_review',0)}\n"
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
        f"Напоминания о контакте требуют проверки: {data.get('contact_reminders_need_review',0)}\n\n"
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
        elif action == "g":
            await state.clear()
            await agenda_panel(query.message, user, parts[2], int(parts[3]))
        elif action == "e":
            await edit_action(query,state,parts[2],parts[3])
        elif action in ("edit-save","edit-cancel"):
            await save_edit(query,state,parts[2],action=="edit-cancel")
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
            await state.clear()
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


async def notify_contacts_once(bot):
    data=await request("POST","/next-contacts/claim",OWNER)
    for item in data["items"]:
        row,contact,token=item["lead"],item["contact"],item["token"]
        path=f"/companies/{row['company_id']}/leads/{row['id']}/next-contact"
        ready=await request("GET",path+"-ready",OWNER,params={"token":token})
        outcome="cancelled"
        if ready["active"]:
            try:
                await bot.send_message(item["chat_id"],
                    f"<b>Пора связаться с клиентом</b>\n{deadline(contact['due_at'])}\n"
                    f"{escape(contact['action'])}\n\n"+card(row),
                    reply_markup=card_keys({**row,"next_contact":contact}),parse_mode="HTML")
                outcome="sent"
            except asyncio.CancelledError:
                raise
            except Exception:
                outcome="unknown"
        await request("POST",path+"-result",OWNER,{"token":token,"outcome":outcome})


async def reminder_loop(bot):
    while True:
        for notify in (notify_once,notify_contacts_once):
            try:
                await notify(bot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("LeadPulse reminder iteration failed: %s", type(exc).__name__)
        await asyncio.sleep(30)


