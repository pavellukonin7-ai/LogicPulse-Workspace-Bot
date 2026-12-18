"""Exercise actual aiogram routing/FSM and reminders with a fake Telegram transport."""
import asyncio
import importlib.util
from pathlib import Path
import time
import unittest
import os
from unittest.mock import AsyncMock, patch
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import Message, Update


class CaptureSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
    async def close(self):
        pass
    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message.model_validate({"message_id": len(self.calls), "date": int(time.time()),
                "chat": {"id": method.chat_id, "type": "private"}, "text": method.text,
                "from": {"id": 123456, "is_bot": True, "first_name": "Test"}})
        return True
    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner_env = patch.dict(os.environ, {"LEADPULSE_OWNER_ID": "123456789"})
        self.owner_env.start()
        self.addCleanup(self.owner_env.stop)
        spec = importlib.util.spec_from_file_location("leadpulse_bot_test", Path(__file__).parents[1]/"tg_LogicPulse_bot/handlers/leadpulse.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.session = CaptureSession()
        self.bot = Bot("123456:" + "A"*35, session=self.session)
        self.dp = Dispatcher(storage=MemoryStorage())
        self.dp.include_router(self.module.router)
        self.next_id = 1
        self.api_calls = []
        self.module.request = AsyncMock(side_effect=self.fake_api)

    async def asyncTearDown(self):
        await self.dp.storage.close()
        await self.bot.session.close()

    async def fake_api(self, method, path, user, data=None, params=None):
        self.api_calls.append((method,path,user,data))
        if path == "/companies":
            return {"can_create":True,"items":[{"id":"repair","name":"Demo Repair","demo":True,"sla_minutes":30}]}
        if method == "PUT" and path.startswith("/companies/"):
            return {"company":{"id":path.rsplit("/",1)[1],**data},"already_created":False}
        if path.endswith("/metrics"):
            return {"company":"Demo Repair","total":0,"new":0,"overdue":0,"responded":0,
                    "within_sla":0,"won":0,"reminders_need_review":0}
        if path.endswith("/leads") and method == "POST":
            self.saved = {"id":"1"*32, "company_id":"repair", "version":1,"status":"new",
                "task_id":"task-test", "due_at":2000000000,"reminder_state":"pending", **data}
            return {"lead":self.saved, "already_created":False}
        raise AssertionError((method,path))

    async def feed(self, text=None, data=None, user=123456789, group=False):
        ident=self.next_id
        self.next_id += 1
        person={"id":user,"is_bot":False,"first_name":"Demo"}
        message={"message_id":ident,"date":int(time.time()),"from":person,
                 "chat":{"id":-100123 if group else user,"type":"group" if group else "private"}}
        if text is not None:
            message["text"]=text
        payload={"update_id":ident}
        if data:
            payload["callback_query"]={"id":str(ident),"from":person,"chat_instance":"test",
                "data":data,"message":message}
        else:
            if text and text.startswith("/"):
                message["entities"]=[{"type":"bot_command","offset":0,"length":len(text.split()[0])}]
            payload["message"]=message
        await self.dp.feed_update(self.bot, Update.model_validate(payload))

    def test_html_escaped(self):
        row={"customer":"<script>","contact":"<b>x</b>","request":"<a href='bad'>bad</a>",
            "status":"new","due_at":2000000000,"task_id":"test","reminder_state":"pending"}
        result=self.module.card(row)
        self.assertIn("&lt;script&gt;",result)
        self.assertNotIn("<script>",result)

    async def test_owner_command_and_foreign_private_or_group_denied(self):
        await self.feed(text="/leadpulse")
        self.assertEqual(len(self.api_calls),1)
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        labels=[b.text for buttons in screen.reply_markup.inline_keyboard for b in buttons]
        self.assertIn('Контакты на сегодня',labels)
        self.assertIn('Просроченные контакты',labels)
        await self.feed(text="/leadpulse",user=99)
        await self.feed(text="/leadpulse",group=True)
        self.assertEqual(len(self.api_calls),1)

    async def test_complete_form_and_duplicate_confirm(self):
        await self.feed(data="lp:new:repair")
        await self.feed(text="Demo <Customer>")
        await self.feed(text="No real contact")
        await self.feed(text="Repair request")
        self.assertFalse(any(c[0]=="POST" for c in self.api_calls))
        await self.feed(data="lp:save")
        self.assertEqual(sum(c[0]=="POST" for c in self.api_calls),1)
        self.assertEqual(self.saved["customer"],"Demo <Customer>")
        await self.feed(data="lp:save")
        self.assertEqual(sum(c[0]=="POST" for c in self.api_calls),1)
        self.assertTrue(any("Задача:" in (getattr(c,"text","") or "") for c in self.session.calls))

    async def test_cancel_clears_draft(self):
        await self.feed(data="lp:new:repair")
        await self.feed(text="Demo")
        await self.feed(text="/cancel")
        await self.feed(data="lp:save")
        self.assertFalse(any(c[0]=="POST" for c in self.api_calls))

    async def test_sample_is_draft_until_confirmation(self):
        await self.feed(data="lp:sample:repair")
        self.assertFalse(any(c[0]=="POST" for c in self.api_calls))
        await self.feed(data="lp:save")
        self.assertEqual(sum(c[0]=="POST" for c in self.api_calls),1)

    async def test_callback_by_other_actor_does_not_read_or_mutate(self):
        await self.feed(data="lp:a:repair:"+"1"*32+":1:won",user=99)
        self.assertEqual(self.api_calls,[])

    async def test_oversized_input_not_saved(self):
        await self.feed(data="lp:new:repair")
        await self.feed(text="x"*101)
        self.assertFalse(any(c[0]=="POST" for c in self.api_calls))

    async def test_stopped_reminder_is_not_sent(self):
        row={"id":"1"*32,"company_id":"repair"}
        self.module.request=AsyncMock(side_effect=[
            {"items":[{"lead":row,"token":"2"*32,"chat_id":123456789}]},
            {"active":False},{"state":"cancelled"}])
        send=AsyncMock()
        await self.module.notify_once(type("FakeBot",(),{"send_message":send})())
        send.assert_not_awaited()
        self.assertEqual(self.module.request.call_args.args[3]["outcome"],"cancelled")

    async def test_uncertain_telegram_result_is_recorded_without_retry(self):
        row={"id":"1"*32,"company_id":"repair","version":1,"status":"new",
             "customer":"Demo","contact":"Demo","request":"Test","task_id":"test",
             "due_at":1,"reminder_state":"claimed"}
        self.module.request=AsyncMock(side_effect=[
            {"items":[{"lead":row,"token":"2"*32,"chat_id":123456789}]},
            {"active":True},{"state":"unknown"}])
        send=AsyncMock(side_effect=TimeoutError("fake timeout"))
        await self.module.notify_once(type("FakeBot",(),{"send_message":send})())
        self.assertEqual(send.await_count,1)
        self.assertEqual(self.module.request.call_args.args[3]["outcome"],"unknown")


    async def show_company(self, items, total, offset=0):
        self.module.request = AsyncMock(side_effect=[
            {"items":items, "has_more":False},
            {"company":"Demo", "total":total, "new":total, "overdue":0,
             "responded":0, "within_sla":0, "won":0, "reminders_need_review":0}])
        await self.feed(data=f"lp:c:repair:{offset}")
        return [c for c in self.session.calls if isinstance(c,SendMessage)][-1]

    async def test_empty_company_has_empty_state_and_create_action(self):
        message = await self.show_company([],0)
        self.assertIn("Пустой список",message.text)
        callbacks = [b.callback_data for row in message.reply_markup.inline_keyboard for b in row]
        self.assertIn("lp:new:repair",callbacks)

    async def test_existing_lead_never_shows_empty_list_hint(self):
        row={"id":"1"*32,"status":"new","customer":"Existing lead"}
        message = await self.show_company([row],1)
        self.assertNotIn("Пустой список",message.text)
        self.assertIn("Выберите обращение",message.text)
        callbacks = [b.callback_data for buttons in message.reply_markup.inline_keyboard for b in buttons]
        self.assertIn("lp:v:repair:"+"1"*32,callbacks)

    async def test_empty_page_with_existing_leads_offers_back_navigation(self):
        message = await self.show_company([],1,10)
        self.assertNotIn("Пустой список",message.text)
        self.assertIn("На этой странице",message.text)
        callbacks = [b.callback_data for buttons in message.reply_markup.inline_keyboard for b in buttons]
        self.assertIn("lp:c:repair:0",callbacks)

    async def report(self, responded=2, average=10.0, demo=True):
        self.module.request = AsyncMock(return_value={
            "company":"<Demo>", "demo":demo, "period_from":1799395200, "period_to":1800000000,
            "total":6, "new":3, "overdue":2, "responded":responded, "within_sla":1 if responded else 0,
            "mean_response_minutes":average, "won":1, "lost":1, "reminders_need_review":1})
        await self.feed(data="lp:r:video:7")
        return [c for c in self.session.calls if isinstance(c,SendMessage)][-1]

    async def test_report_button_renders_cohort_numbers_and_uses_selected_company(self):
        message = await self.report()
        self.module.request.assert_awaited_once_with("GET", "/companies/video/metrics", 123456789, params={"days":7})
        for value in ("Сводка за 7 дней", "&lt;Demo&gt;", "50.0%", "10.0 мин.",
                      "неактуально: 1", "не подтверждает доставку", "Демонстрационные данные"):
            self.assertIn(value, message.text)
        buttons = [b.callback_data for row in message.reply_markup.inline_keyboard for b in row]
        self.assertIn("lp:r:video:14", buttons)
        self.assertIn("lp:c:video:0", buttons)

    async def test_empty_report_has_no_percentage_or_zero_response_time(self):
        message = await self.report(responded=0, average=None, demo=False)
        self.assertIn("нет отмеченных ответов", message.text)
        self.assertNotIn("0.0%", message.text)
        self.assertNotIn("0.0 мин.", message.text)
        self.assertIn("Данные пилота", message.text)
        self.assertNotIn("Демонстрационные данные", message.text)

    async def test_report_invalid_period_and_foreign_callback_never_request_api(self):
        await self.feed(data="lp:r:video:999")
        await self.feed(data="lp:r:video:14",user=99)
        self.assertEqual(self.api_calls, [])

    async def test_company_panel_exposes_both_report_periods(self):
        message = await self.show_company([],0)
        buttons = [b.callback_data for row in message.reply_markup.inline_keyboard for b in row]
        self.assertIn("lp:r:repair:7",buttons)
        self.assertIn("lp:r:repair:14",buttons)

    async def draft_company(self,mode="pilot",name="Test <Company>",sla="45"):
        await self.feed(data="lp:company-new")
        await self.feed(data="lp:company-mode:"+mode)
        await self.feed(text=name)
        await self.feed(text=sla)

    async def test_company_form_requires_confirmation_then_handles_duplicate_click(self):
        await self.draft_company()
        self.assertFalse(any(c[0]=="PUT" for c in self.api_calls))
        preview=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn("Test &lt;Company&gt;",preview.text)
        await self.feed(data="lp:company-save")
        writes=[c for c in self.api_calls if c[0]=="PUT"]
        self.assertEqual(len(writes),1)
        self.assertRegex(writes[0][1],r"^/companies/p[a-f0-9]{8}$")
        self.assertEqual(writes[0][3],{"name":"Test <Company>","sla_minutes":45,"demo":False})
        await self.feed(data="lp:company-save")
        self.assertEqual(sum(c[0]=="PUT" for c in self.api_calls),1)

    async def test_company_cancel_and_invalid_sla_never_save(self):
        await self.draft_company(mode="demo",sla="4")
        for text in ("1.5","1441","wrong","9"*100):await self.feed(text=text)
        await self.feed(data="lp:company-save")
        self.assertFalse(any(c[0]=="PUT" for c in self.api_calls))
        await self.feed(text="30")
        await self.feed(text="/cancel")
        await self.feed(data="lp:company-save")
        self.assertFalse(any(c[0]=="PUT" for c in self.api_calls))

    async def test_company_timeout_retry_uses_same_id_and_retains_draft(self):
        await self.draft_company(mode="demo")
        calls=[]
        async def save(method,path,user,data=None,params=None):
            calls.append((path,data))
            if len(calls)==1:raise self.module.LeadPulseError("Fake unavailable")
            return {"company":{"id":path.rsplit("/",1)[1],**data},"already_created":True}
        self.module.request=AsyncMock(side_effect=save)
        await self.feed(data="lp:company-save")
        await self.feed(data="lp:company-save")
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1])
        self.assertTrue(calls[0][1]["demo"])

    async def test_company_creation_foreign_actor_and_group_are_blocked(self):
        await self.feed(data="lp:company-new",user=99)
        await self.feed(data="lp:company-new",group=True)
        await self.feed(data="lp:company-save",user=99)
        self.assertEqual(self.api_calls,[])

    async def test_pilot_company_hides_and_rejects_sample(self):
        metrics={"company":"Pilot", "demo":False,"total":0,"new":0,"overdue":0,"responded":0,
                 "within_sla":0,"won":0,"reminders_need_review":0}
        self.module.request=AsyncMock(side_effect=[{"items":[],"has_more":False},metrics,metrics])
        await self.feed(data="lp:c:p1234abcd:0")
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn("Данные пилота",screen.text)
        self.assertNotIn("откройте пример",screen.text)
        buttons=[b.callback_data for row in screen.reply_markup.inline_keyboard for b in row]
        self.assertNotIn("lp:sample:p1234abcd",buttons)
        await self.feed(data="lp:sample:p1234abcd")
        await self.feed(data="lp:save")
        self.assertEqual(self.module.request.await_count,3)

    async def test_custom_company_buttons_fit_telegram_callback_limit(self):
        row={"company_id":"p1234abcd","id":"a"*32,"version":3,"status":"new"}
        keys=self.module.card_keys(row)
        for buttons in keys.inline_keyboard:
            for b in buttons:self.assertLessEqual(len(b.callback_data.encode()),64)

    async def test_home_advertises_creation_only_when_backend_allows_it(self):
        await self.feed(text="/leadpulse")
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertTrue(any(b.callback_data=="lp:company-new" for row in screen.reply_markup.inline_keyboard for b in row))
        self.module.request=AsyncMock(return_value={"can_create":False,"items":[]})
        await self.feed(text="/leadpulse")
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertFalse(any(b.callback_data=="lp:company-new" for row in screen.reply_markup.inline_keyboard for b in row))

    async def filtered_list(self,items,total=11,offset=10,view="o",more=True):
        self.module.request=AsyncMock(side_effect=[
            {"items":items,"total":total,"has_more":more},
            {"company":"Fixture","demo":True,"total":30,"new":20,"overdue":11,
             "responded":5,"within_sla":5,"won":3,"reminders_need_review":0}])
        await self.feed(data=f"lp:c:repair:{offset}:{view}")
        return [c for c in self.session.calls if isinstance(c,SendMessage)][-1]

    async def test_filtered_list_preserves_view_in_pages_and_card_links(self):
        row={"id":"a"*32,"status":"new","customer":"Fixture"}
        message=await self.filtered_list([row])
        self.assertEqual(self.module.request.await_args_list[0].kwargs["params"],{"offset":10,"view":"overdue"})
        buttons=[b.callback_data for row in message.reply_markup.inline_keyboard for b in row]
        self.assertIn("lp:c:repair:0:o",buttons)
        self.assertIn("lp:c:repair:20:o",buttons)
        self.assertIn("lp:v:repair:"+"a"*32+":o",buttons)
        self.assertIn("Фильтр: Просроченные · найдено: 11",message.text)
        self.assertIn("Обращений: 30",message.text)

    async def test_empty_filter_is_not_reported_as_empty_company(self):
        message=await self.filtered_list([],total=0,offset=0,more=False)
        self.assertIn("В этом фильтре обращений нет",message.text)
        self.assertNotIn("Пустой список",message.text)
        self.assertNotIn("Вернитесь назад",message.text)
        self.assertTrue(any(b.callback_data=="lp:c:repair:0" for row in message.reply_markup.inline_keyboard for b in row))

    async def test_filtered_card_and_status_change_keep_back_navigation(self):
        row={"id":"a"*32,"company_id":"repair","customer":"Fixture","contact":"Fake contact",
             "request":"Fixture request","status":"new","due_at":1800000000,"task_id":"test",
             "version":1,"reminder_state":"pending"}
        self.module.request=AsyncMock(side_effect=[row,{**row,"status":"contacted","version":2}])
        await self.feed(data="lp:v:repair:"+row["id"]+":o")
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        buttons=[b.callback_data for row in screen.reply_markup.inline_keyboard for b in row]
        self.assertIn("lp:a:repair:"+row["id"]+":1:contacted:o",buttons)
        await self.feed(data="lp:a:repair:"+row["id"]+":1:contacted:o")
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertTrue(any(b.callback_data=="lp:c:repair:0:o" for row in screen.reply_markup.inline_keyboard for b in row))
        self.assertEqual(self.module.request.await_args_list[1].args[3],{"expected_version":1,"status":"contacted"})

    async def test_invalid_filter_never_reads_or_changes_api(self):
        for data in ("lp:c:repair:0:bad","lp:v:repair:"+"a"*32+":bad",
                     "lp:a:repair:"+"a"*32+":1:won:bad"):
            await self.feed(data=data)
        await self.feed(data="lp:c:repair:0:o",user=99)
        self.assertEqual(self.api_calls,[])

    async def test_filtered_action_buttons_fit_telegram_limit_and_legacy_buttons_still_work(self):
        row={"company_id":"p1234abcd","id":"a"*32,"version":3,"status":"new"}
        for view in self.module.VIEWS:
            for buttons in self.module.card_keys(row,view).inline_keyboard:
                for b in buttons:self.assertLessEqual(len(b.callback_data.encode()),64)
        message=await self.show_company([],0)
        self.assertTrue(any(b.callback_data=="lp:c:repair:0:o" for row in message.reply_markup.inline_keyboard for b in row))

    async def test_search_form_sends_body_and_preserves_filters_pages_and_safe_text(self):
        await self.feed(data="lp:s:repair:o")
        self.module.request=AsyncMock(side_effect=[
            {"items":[{"id":"a"*32,"status":"new","customer":"Found"}],"total":12,"has_more":True},
            {"company":"Fixture","demo":True,"total":20,"new":20,"overdue":12,"responded":0,
             "within_sla":0,"won":0,"reminders_need_review":0}])
        await self.feed(text="  <Анна>  ")
        self.module.request.assert_any_await("POST","/companies/repair/leads/search",123456789,
            {"q":"<Анна>","view":"overdue","offset":0})
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn("Поиск: &lt;Анна&gt;",screen.text)
        keys=[b.callback_data for row in screen.reply_markup.inline_keyboard for b in row]
        self.assertTrue(any(k.startswith("lp:c:repair:10:o~") for k in keys))
        self.assertTrue(any(k.startswith("lp:c:repair:0:n~") for k in keys))
        self.assertIn("lp:x:repair:o",keys)

    async def test_search_empty_oversize_and_cancel_do_not_search(self):
        await self.feed(data="lp:s:repair:a")
        before=len(self.api_calls)
        await self.feed(text=" ")
        await self.feed(text="x"*161)
        await self.feed(text="/cancel")
        self.assertEqual(len(self.api_calls),before)
        self.assertEqual(len(self.module.SEARCHES),0)

    async def test_search_context_is_scoped_expires_and_blocks_stale_mutation(self):
        token=self.module.remember_search(123456789,"repair","Needle")
        self.assertEqual(self.module.search_text(123456789,"repair","o~"+token),"Needle")
        with self.assertRaises(self.module.LeadPulseError):self.module.search_text(123456789,"video","o~"+token)
        self.module.SEARCHES[(123456789,"repair",token)]=("Needle",-1000000000)
        await self.feed(data="lp:a:repair:"+"a"*32+":1:r:o~"+token)
        self.assertEqual(self.api_calls,[])

    async def test_search_card_callbacks_fit_limit_and_decode_legacy_status(self):
        token=self.module.remember_search(123456789,"p1234abcd","Needle")
        row={"company_id":"p1234abcd","id":"a"*32,"version":1,"status":"new",
             "customer":"Demo","contact":"Fake","request":"Needle","due_at":1800000000,
             "task_id":"test","reminder_state":"pending"}
        for view in self.module.VIEWS:
            for buttons in self.module.card_keys(row,view+"~"+token).inline_keyboard:
                for b in buttons:self.assertLessEqual(len(b.callback_data.encode()),64)
        self.module.request=AsyncMock(return_value={**row,"status":"contacted","version":2})
        await self.feed(data=f"lp:a:p1234abcd:{row['id']}:1:r:o~{token}")
        self.assertEqual(self.module.request.await_args.args[3]["status"],"contacted")

    async def test_clear_search_keeps_view_and_does_not_expose_query_in_callbacks(self):
        token=self.module.remember_search(123456789,"repair","Private Name")
        self.module.request=AsyncMock(side_effect=[
            {"items":[],"total":0,"has_more":False},
            {"company":"Demo","demo":True,"total":1,"new":1,"overdue":1,"responded":0,
             "within_sla":0,"won":0,"reminders_need_review":0}])
        await self.feed(data="lp:x:repair:o")
        self.assertEqual(self.module.request.await_args_list[0].args[0],"GET")
        self.assertEqual(self.module.request.await_args_list[0].kwargs["params"],{"offset":0,"view":"overdue"})
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertNotIn("Поиск:",screen.text)
        self.assertEqual(self.module.search_text(123456789,"repair","o~"+token),"Private Name")

    async def test_no_search_matches_has_reset_action_not_empty_company_hint(self):
        token=self.module.remember_search(123456789,"repair","Not found")
        self.module.request=AsyncMock(side_effect=[
            {"items":[],"total":0,"has_more":False},
            {"company":"Fixture","demo":True,"total":5,"new":5,"overdue":0,
             "responded":0,"within_sla":0,"won":0,"reminders_need_review":0}])
        await self.feed(data="lp:c:repair:0:a~"+token)
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn("По этому запросу обращений нет",screen.text)
        self.assertNotIn("Пустой список",screen.text)
        self.assertTrue(any(b.callback_data=="lp:x:repair:a" for row in screen.reply_markup.inline_keyboard for b in row))

    def followup_row(self, **changes):
        return {"id":"1"*32,"company_id":"p12345678","version":123456789,
            "customer":"<Клиент>","contact":"Test only","request":"Нужен бот",
            "status":"waiting","responded_at":None,"due_at":2000000000,
            "task_id":"test-task","reminder_state":"pending","note_count":2,
            "next_contact":{"due_at":2000000000,"action":"Уточнить <срок>","state":"pending",
                            "operation_id":"c"*32},**changes}

    def test_followup_card_renders_context_and_safe_buttons(self):
        row=self.followup_row()
        text=self.module.card(row)
        self.assertIn('Ждём клиента',text)
        self.assertIn('Следующий контакт',text)
        self.assertIn('&lt;срок&gt;',text)
        self.assertIn('Заметок: 2',text)
        token=self.module.remember_search(123456789,row['company_id'],'бот')
        keys=self.module.card_keys(row,'a~'+token)
        labels=[b.text for buttons in keys.inline_keyboard for b in buttons]
        self.assertIn('Заметки',labels)
        self.assertIn('Следующий контакт',labels)
        self.assertIn('Сменить статус',labels)
        self.assertIn('Связались',labels)
        self.assertIn('Напоминание о первом ответе:',text)
        for buttons in keys.inline_keyboard:
            for b in buttons:self.assertLessEqual(len(b.callback_data.encode()),64)

    def test_contact_time_requires_explicit_moscow_format(self):
        stamp=self.module.parse_contact_time('25.12.2026 15:30',now=1797552000)
        self.assertEqual(self.module.datetime.fromtimestamp(stamp,self.module.timezone.utc).hour,12)
        for text in ['завтра','31.02.2027 10:00','25.12.2026 15:30 UTC','01.01.2000 12:00']:
            with self.assertRaises(ValueError):self.module.parse_contact_time(text,now=1797552000)

    async def test_note_form_requires_confirmation_and_preserves_search(self):
        row=self.followup_row(version=1,status='new',next_contact=None,note_count=0)
        token=self.module.remember_search(123456789,row['company_id'],'бот')
        context=self.module.remember_card(row,'a~'+token)
        writes=[]
        async def api(method,path,user,data=None,params=None):
            if method=='PUT':
                writes.append(data);row['version']+=1;row['note_count']=1
                return {'version':row['version']}
            return row
        self.module.request=AsyncMock(side_effect=api)
        await self.feed(data=f'lp:e:{context}:add-note')
        await self.feed(text='Обсудили <срок>')
        self.assertEqual(writes,[])
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn('&lt;срок&gt;',screen.text)
        save=screen.reply_markup.inline_keyboard[0][0].callback_data
        await self.feed(data=save)
        self.assertEqual(len(writes),1)
        self.assertEqual(writes[0]['text'],'Обсудили <срок>')
        await self.feed(data=save)
        self.assertEqual(len(writes),1)
        returned=[c for c in self.session.calls if isinstance(c,SendMessage)][-2]
        self.assertTrue(any(b.callback_data.endswith(':a~'+token) for buttons in returned.reply_markup.inline_keyboard for b in buttons))

    async def test_next_contact_form_validates_date_and_cancels_without_save(self):
        row=self.followup_row(version=1,next_contact=None)
        self.module.request=AsyncMock(return_value=row)
        context=self.module.remember_card(row,'a')
        await self.feed(data=f'lp:e:{context}:contact')
        await self.feed(text='31.02.2027 10:00')
        self.assertIn('будущая дата',[c for c in self.session.calls if isinstance(c,SendMessage)][-1].text)
        future=(self.module.datetime.now(self.module.timezone(self.module.timedelta(hours=3)))+
                self.module.timedelta(days=2)).strftime('%d.%m.%Y %H:%M')
        await self.feed(text=future)
        await self.feed(text='Уточнить решение')
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn('Клиенту бот не пишет',screen.text)
        cancel=screen.reply_markup.inline_keyboard[1][0].callback_data
        await self.feed(data=cancel)
        self.assertTrue(all(call.args[0]=='GET' for call in self.module.request.call_args_list))

    async def test_edit_expiry_wrong_actor_and_old_save_do_not_mutate(self):
        row=self.followup_row()
        context=self.module.remember_card(row,'a')
        await self.feed(data=f'lp:e:{context}:set-won',user=99)
        await self.feed(data=f'lp:e:{context}:set-won',group=True)
        self.assertEqual(self.api_calls,[])
        self.module.EDIT_CARDS[context]['at']-=3601
        await self.feed(data=f'lp:e:{context}:set-won')
        await self.feed(data='lp:edit-save:'+'0'*32)
        self.assertEqual(self.api_calls,[])

    async def test_complete_contact_requires_confirmation_and_preserves_search(self):
        row=self.followup_row(version=2)
        search=self.module.remember_search(123456789,row['company_id'],'бот')
        context=self.module.remember_card(row,'f~'+search)
        self.module.request=AsyncMock(side_effect=[row,{**row,'version':3,'note_count':3,'next_contact':None}])
        await self.feed(data=f'lp:e:{context}:complete')
        self.assertTrue(all(call.args[0]=='GET' for call in self.module.request.call_args_list))
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn('Отметить контакт',screen.text)
        self.assertIn('&lt;срок&gt;',screen.text)
        save=screen.reply_markup.inline_keyboard[0][0].callback_data
        await self.feed(data=save)
        request=self.module.request.await_args
        self.assertEqual(request.args[0],'POST')
        self.assertTrue(request.args[1].endswith('/next-contact/complete'))
        self.assertEqual(request.args[3],{'expected_version':2,'operation_id':'c'*32})
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        buttons=[b for bs in screen.reply_markup.inline_keyboard for b in bs]
        self.assertNotIn('Связались',[b.text for b in buttons])
        self.assertTrue(any(b.callback_data.endswith(':f~'+search) for b in buttons))

    async def test_stale_contact_completion_and_other_actor_do_not_mutate(self):
        row=self.followup_row(version=2)
        context=self.module.remember_card(row,'a')
        self.module.request=AsyncMock(return_value={**row,'version':3})
        await self.feed(data=f'lp:e:{context}:complete')
        self.assertIn('изменился',[c for c in self.session.calls if isinstance(c,SendMessage)][-1].text)
        self.assertEqual(self.module.request.await_count,1)
        self.module.request.reset_mock()
        await self.feed(data=f'lp:e:{context}:complete-save',user=99)
        await self.feed(data=f'lp:e:{context}:complete-save',group=True)
        self.module.request.assert_not_awaited()

    async def test_contact_reminder_has_completion_button_and_distinct_first_response_label(self):
        row=self.followup_row()
        self.module.request=AsyncMock(side_effect=[
            {'items':[{'lead':row,'contact':row['next_contact'],'token':'b'*32,'chat_id':123456789}]},
            {'active':True},{'state':'sent'}])
        send=AsyncMock()
        await self.module.notify_contacts_once(type('FakeBot',(),{'send_message':send})())
        self.assertIn('Пора связаться',send.call_args.args[1])
        self.assertIn('Напоминание о первом ответе:',send.call_args.args[1])
        labels=[b.text for bs in send.call_args.kwargs['reply_markup'].inline_keyboard for b in bs]
        self.assertIn('Связались',labels)
        self.assertEqual(self.module.request.await_args.args[3]['outcome'],'sent')

    async def test_agenda_opens_current_card_with_short_callbacks_and_pagination(self):
        row={**self.followup_row(),'company_name':'Демо: ремонт','company_demo':True}
        self.module.request=AsyncMock(side_effect=[
            {'items':[row],'total':12,'has_more':True,'as_of':2000000000},row])
        await self.feed(data='lp:g:overdue:0')
        self.assertEqual(self.module.request.await_args.kwargs['params'],{'view':'overdue','offset':0})
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn('Просроченные контакты',screen.text)
        buttons=[b for bs in screen.reply_markup.inline_keyboard for b in bs]
        self.assertIn('Далее',[b.text for b in buttons])
        self.assertTrue(any('Демо: ремонт' in b.text for b in buttons))
        for b in buttons:self.assertLessEqual(len(b.callback_data.encode()),64)
        open_card=next(b.callback_data for b in buttons if b.callback_data.startswith('lp:e:'))
        await self.feed(data=open_card)
        self.assertEqual(self.module.request.await_args.args[:2],('GET',f"/companies/{row['company_id']}/leads/{row['id']}"))
        card=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn('&lt;Клиент&gt;',card.text)
        self.assertIn('Связались',[b.text for bs in card.reply_markup.inline_keyboard for b in bs])

    async def test_agenda_empty_page_and_invalid_or_foreign_callbacks(self):
        self.module.request=AsyncMock(return_value={'items':[],'total':0,'has_more':False,'as_of':2000000000})
        await self.feed(data='lp:g:today:0')
        self.assertIn('Предстоящих контактов на сегодня нет.',[c for c in self.session.calls if isinstance(c,SendMessage)][-1].text)
        self.module.request.return_value={'items':[],'total':12,'has_more':False,'as_of':2000000000}
        await self.feed(data='lp:g:overdue:20')
        screen=[c for c in self.session.calls if isinstance(c,SendMessage)][-1]
        self.assertIn('На этой странице',screen.text)
        self.assertTrue(any(b.callback_data=='lp:g:overdue:10' for bs in screen.reply_markup.inline_keyboard for b in bs))
        self.module.request.reset_mock()
        for data in ('lp:g:all:0','lp:g:today:-1','lp:g:today:1000001','lp:g:today:invalid'):
            await self.feed(data=data)
        await self.feed(data='lp:g:today:0',user=99)
        await self.feed(data='lp:g:today:0',group=True)
        self.module.request.assert_not_awaited()

    async def test_uncertain_contact_delivery_has_one_attempt_and_no_customer_send(self):
        row=self.followup_row()
        self.module.request=AsyncMock(side_effect=[
            {'items':[{'lead':row,'contact':row['next_contact'],'token':'b'*32,'chat_id':123456789}]},
            {'active':True},{'state':'unknown'}])
        send=AsyncMock(side_effect=TimeoutError('fake timeout'))
        await self.module.notify_contacts_once(type('FakeBot',(),{'send_message':send})())
        self.assertEqual(send.await_count,1)
        self.assertEqual(send.call_args.args[0],123456789)
        self.assertEqual(self.module.request.call_args.args[3]['outcome'],'unknown')

if __name__ == "__main__":
    unittest.main(verbosity=2)


