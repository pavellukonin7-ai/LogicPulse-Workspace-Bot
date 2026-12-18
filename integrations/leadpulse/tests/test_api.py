"""Integration checks against the real Text-to-Action models, isolated SQLite only."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

TEMP = tempfile.TemporaryDirectory(prefix="leadpulse-test-")
os.environ["DATABASE_URL"] = "sqlite:///" + str(Path(TEMP.name) / "test.db")
os.environ["AI_PROVIDER"] = "mock"
os.environ["LEADPULSE_TOKEN"] = "unit-test-token-not-a-real-secret-" * 2

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from app.db.database import Base, SessionLocal, engine
from app.db.models import Task
assert Path(engine.url.database).resolve().parent == Path(TEMP.name).resolve(), 'Refusing non-test database'

source = Path(__file__).parents[1] / "src" / "leadpulse_api.py"
spec = importlib.util.spec_from_file_location("leadpulse_candidate", source)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
OWNER = 123456789
headers = {"Authorization": "Bearer " + os.environ["LEADPULSE_TOKEN"], "X-Telegram-User-Id": str(OWNER)}
app = FastAPI()
app.include_router(api.router)
PREFIX = "/integrations/leadpulse"


def no_network(*args, **kwargs):
    raise AssertionError("External network/AI requests are forbidden in this test")


class LeadPulseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.network = patch.object(httpx.HTTPTransport, "handle_request", no_network)
        cls.network.start()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.network.stop()
        engine.dispose()
        TEMP.cleanup()

    def setUp(self):
        self.creator_env = patch.dict(os.environ, {"LEADPULSE_OWNER_ID": str(OWNER)})
        self.creator_env.start()
        self.addCleanup(self.creator_env.stop)
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        with SessionLocal() as db:
            api.seed_demo_companies(db, OWNER)
            db.add(api.Company(id="private", name="Other", owner_id=99, demo=False, sla_minutes=20))
            db.commit()

    def call(self, method, path, body=None, user=OWNER):
        return self.client.request(method, PREFIX + path, json=body,
            headers={**headers, "X-Telegram-User-Id": str(user)})

    def create(self, company="repair", key="tg:1:1", **changes):
        body = {"source_key": key, "customer": "Test Customer", "contact": "DEMO ONLY",
                "request": "Test service request", **changes}
        response = self.call("POST", f"/companies/{company}/leads", body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["lead"]

    def age(self, row):
        with SessionLocal() as db:
            obj = db.get(api.Lead, row["id"])
            obj.due_at = 1
            db.commit()

    def test_authentication_required(self):
        response = self.client.get(PREFIX + "/companies", headers={"X-Telegram-User-Id": str(OWNER)})
        self.assertEqual(response.status_code, 403)

    def test_owner_header_required_and_scoped(self):
        self.assertEqual(self.client.get(PREFIX + "/companies",
            headers={"Authorization": headers["Authorization"]}).status_code, 422)
        self.assertEqual(len(self.call("GET", "/companies").json()["items"]), 2)
        self.assertEqual(self.call("GET", "/companies", user=555).json()["items"], [])

    def test_creates_real_task_in_same_transaction(self):
        row = self.create()
        with SessionLocal() as db:
            task = db.get(Task, row["task_id"])
            self.assertEqual(task.status, "open")
            self.assertEqual(task.user_id, f"leadpulse:repair:{OWNER}")
            self.assertIn("Test service request", task.source_text)
            self.assertEqual(db.scalar(select(func.count()).select_from(api.Event)), 1)

    def test_duplicate_delivery_creates_one_task(self):
        first = self.create()
        again = self.create()
        self.assertEqual(first["id"], again["id"])
        with SessionLocal() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Task)), 1)

    def test_changed_duplicate_rejected(self):
        self.create()
        response = self.call("POST", "/companies/repair/leads",
            {"source_key":"tg:1:1","customer":"Changed","contact":"DEMO","request":"Changed"})
        self.assertEqual(response.status_code, 409)

    def test_company_boundary_blocks_read_and_write(self):
        row = self.create()
        self.assertEqual(self.call("GET", f"/companies/video/leads/{row['id']}").status_code, 404)
        self.assertEqual(self.call("PATCH", f"/companies/video/leads/{row['id']}",
            {"status":"won","expected_version":1}).status_code, 404)
        self.assertEqual(self.call("GET", "/companies/private/leads").status_code, 404)
        self.assertEqual(self.call("GET", f"/companies/repair/leads/{row['id']}", user=99).status_code, 404)

    def test_empty_and_oversized_input_rejected(self):
        for body in [
            {"source_key":"x","customer":" ","contact":"DEMO","request":"Test"},
            {"source_key":"x","customer":"Test","contact":"DEMO","request":"x"*1501},
            {"source_key":"x","customer":"Test","contact":"DEMO","request":"Test","user_id":"victim"},
        ]:
            self.assertEqual(self.call("POST", "/companies/repair/leads", body).status_code, 422)

    def test_contacted_closes_task_and_cancels_reminder(self):
        row = self.create()
        self.age(row)
        response = self.call("PATCH", f"/companies/repair/leads/{row['id']}",
            {"status":"contacted","expected_version":1})
        self.assertEqual(response.status_code, 200)
        with SessionLocal() as db:
            self.assertEqual(db.get(Task, row["task_id"]).status, "done")
        self.assertEqual(self.call("POST", "/reminders/claim").json()["items"], [])

    def test_existing_task_completion_stops_reminder(self):
        row = self.create()
        self.age(row)
        with SessionLocal() as db:
            db.get(Task,row["task_id"]).status = "done"
            db.commit()
        self.assertEqual(self.call("POST", "/reminders/claim").json()["items"], [])
        self.assertEqual(self.call("GET", f"/companies/repair/leads/{row['id']}").json()["status"], "contacted")

    def test_closed_lost_does_not_count_as_customer_response(self):
        row = self.create()
        response = self.call("PATCH", f"/companies/repair/leads/{row['id']}",
            {"status":"lost","expected_version":1})
        self.assertEqual(response.json()["reminder_state"], "cancelled")
        self.assertEqual(self.call("GET", "/companies/repair/metrics").json()["responded"], 0)

    def test_stale_status_change_rejected(self):
        row = self.create()
        path = f"/companies/repair/leads/{row['id']}"
        self.call("PATCH",path,{"status":"contacted","expected_version":1})
        self.assertEqual(self.call("PATCH",path,{"status":"won","expected_version":1}).status_code,409)
        self.assertEqual(self.call("PATCH",path,{"status":"won","expected_version":2}).status_code,200)
        self.assertEqual(self.call("PATCH",path,{"status":"lost","expected_version":3}).status_code,409)

    def test_not_due_never_claimed(self):
        self.create()
        self.assertEqual(self.call("POST","/reminders/claim").json()["items"], [])

    def test_reminder_claimed_once_across_restart(self):
        row=self.create()
        self.age(row)
        self.assertEqual(len(self.call("POST","/reminders/claim").json()["items"]),1)
        engine.dispose()
        self.assertEqual(self.call("POST","/reminders/claim").json()["items"], [])

    def test_parallel_claim_is_single(self):
        row=self.create()
        self.age(row)
        with ThreadPoolExecutor(max_workers=2) as pool:
            result=list(pool.map(lambda _: self.call("POST","/reminders/claim").json(), range(2)))
        self.assertEqual(sum(len(x["items"]) for x in result),1)

    def test_reply_after_claim_blocks_send(self):
        row=self.create()
        self.age(row)
        item=self.call("POST","/reminders/claim").json()["items"][0]
        self.call("PATCH",f"/companies/repair/leads/{row['id']}",{"status":"contacted","expected_version":1})
        response=self.client.get(PREFIX+f"/companies/repair/leads/{row['id']}/reminder-ready",
            params={"token":item["token"]},headers=headers)
        self.assertFalse(response.json()["active"])

    def test_unknown_delivery_not_retried(self):
        row=self.create()
        self.age(row)
        item=self.call("POST","/reminders/claim").json()["items"][0]
        path=f"/companies/repair/leads/{row['id']}/reminder-result"
        self.assertEqual(self.call("POST",path,{"token":"0"*32,"outcome":"sent"}).status_code,409)
        self.assertEqual(self.call("POST",path,{"token":item["token"],"outcome":"unknown"}).status_code,200)
        self.assertEqual(self.call("POST","/reminders/claim").json()["items"],[])
        self.assertEqual(self.call("GET","/companies/repair/metrics").json()["reminders_need_review"],1)

    def test_metrics_and_pagination_are_company_scoped(self):
        for i in range(12): self.create(key=f"tg:1:{i}")
        self.create(company="video")
        result=self.call("GET","/companies/repair/leads").json()
        self.assertEqual(len(result["items"]),10)
        self.assertTrue(result["has_more"])
        self.assertEqual(self.call("GET","/companies/repair/metrics").json()["total"],12)
        self.assertEqual(self.call("GET","/companies/video/metrics").json()["total"],1)

    def test_missing_task_is_not_recreated_silently(self):
        row=self.create()
        with SessionLocal() as db:
            db.delete(db.get(Task,row["task_id"]))
            db.commit()
        response=self.call("POST","/companies/repair/leads",{"source_key":"tg:1:1",
            "customer":"Test Customer","contact":"DEMO ONLY","request":"Test service request"})
        self.assertEqual(response.status_code,409)

    def test_report_period_boundaries_and_existing_all_time_metrics(self):
        now = 1800000000.0
        for i, age in enumerate([0, 7*86400, 7*86400+1, 14*86400, 14*86400+1, -1]):
            row = self.create(key=f"report:{i}")
            with SessionLocal() as db:
                db.get(api.Lead, row["id"]).created_at = now-age
                db.commit()
        with patch.object(api.time, "time", return_value=now):
            week = self.call("GET", "/companies/repair/metrics?days=7").json()
            fortnight = self.call("GET", "/companies/repair/metrics?days=14").json()
            all_time = self.call("GET", "/companies/repair/metrics").json()
        self.assertEqual(week["total"], 2)
        self.assertEqual(fortnight["total"], 4)
        self.assertEqual(all_time["total"], 6)
        self.assertEqual((week["period_days"], week["period_from"], week["period_to"]),
                         (7, now-7*86400, now))
        self.assertIsNone(all_time["period_from"])

    def test_report_counts_responses_outcomes_and_average_for_selected_cohort(self):
        now = 1800000000.0
        scenarios = [("new", None, -1, "pending"), ("new", None, 100, "pending"),
                     ("contacted", 5, 600, "cancelled"), ("won", 15, 600, "cancelled"),
                     ("lost", None, 600, "cancelled"), ("new", None, -1, "unknown")]
        for i, (status, minutes, due, reminder) in enumerate(scenarios):
            item = self.create(key=f"counts:{i}")
            with SessionLocal() as db:
                row = db.get(api.Lead, item["id"])
                row.created_at = now-3600
                row.due_at = row.created_at+due if minutes else now+due
                row.status = status
                row.responded_at = row.created_at+minutes*60 if minutes else None
                row.reminder_state = reminder
                db.commit()
        self.create(company="video", key="outside-company")
        old = self.create(key="outside-period")
        with SessionLocal() as db:
            db.get(api.Lead, old["id"]).created_at = now-15*86400
            db.commit()
        with patch.object(api.time, "time", return_value=now):
            result = self.call("GET", "/companies/repair/metrics?days=7").json()
        self.assertEqual({k:result[k] for k in ("total","new","overdue","responded","within_sla",
            "mean_response_minutes","won","lost","reminders_need_review")},
            {"total":6,"new":3,"overdue":2,"responded":2,"within_sla":1,
             "mean_response_minutes":10.0,"won":1,"lost":1,"reminders_need_review":1})

    def test_report_empty_cohort_has_no_invented_response_time(self):
        result = self.call("GET", "/companies/video/metrics?days=14").json()
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["responded"], 0)
        self.assertIsNone(result["mean_response_minutes"])

    def test_report_period_validation_and_access(self):
        for days in ("0", "-1", "91", "abc", "1.5"):
            self.assertEqual(self.call("GET", f"/companies/repair/metrics?days={days}").status_code, 422)
        self.assertEqual(self.call("GET", "/companies/private/metrics?days=7").status_code, 404)
        self.assertEqual(self.call("GET", "/companies/repair/metrics?days=7", user=99).status_code, 404)
        self.assertEqual(self.client.get(PREFIX+"/companies/repair/metrics?days=7").status_code, 403)

    def test_report_syncs_existing_task_completion_and_stops_reminder(self):
        row = self.create()
        with SessionLocal() as db:
            db.get(Task,row["task_id"]).status = "done"
            db.commit()
        result = self.call("GET", "/companies/repair/metrics?days=7").json()
        self.assertEqual(result["responded"], 1)
        self.assertEqual(result["new"], 0)
        detail = self.call("GET", f"/companies/repair/leads/{row['id']}").json()
        self.assertEqual(detail["reminder_state"], "cancelled")

    def put_company(self, ident="p1234abcd", demo=False, **changes):
        return self.call("PUT", f"/companies/{ident}",
            {"name":"Pilot fixture", "sla_minutes":45, "demo":demo, **changes})

    def test_company_creation_is_empty_owner_scoped_and_idempotent(self):
        first=self.put_company()
        self.assertEqual(first.status_code,200,first.text)
        self.assertFalse(first.json()["already_created"])
        self.assertFalse(first.json()["company"]["demo"])
        self.assertTrue(self.put_company().json()["already_created"])
        self.assertEqual(self.put_company(name="Changed").status_code,409)
        self.assertEqual(self.call("GET","/companies/p1234abcd/metrics").json()["total"],0)
        with SessionLocal() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(api.Company)),4)
            self.assertEqual(db.scalar(select(func.count()).select_from(Task)),0)
            self.assertEqual(db.get(api.Company,"p1234abcd").owner_id,OWNER)

    def test_company_creation_fails_closed_for_unconfigured_or_other_actor(self):
        payload={"name":"Denied", "sla_minutes":30, "demo":False}
        self.assertEqual(self.call("PUT","/companies/p00000001",payload,user=99).status_code,403)
        for configured in ("", "0", "oops", "99"):
            with patch.dict(os.environ,{"LEADPULSE_OWNER_ID":configured}):
                self.assertEqual(self.put_company().status_code,403)
                self.assertFalse(self.call("GET","/companies").json()["can_create"])
                # Configuration affects creation only, not existing authorized data.
                self.assertEqual(len(self.call("GET","/companies").json()["items"]),2)

    def test_company_creation_validates_id_name_sla_mode_and_actor_override(self):
        for changes in ({"name":" "},{"name":"X"*101},{"name":"One\nTwo"},
                        {"sla_minutes":4},{"sla_minutes":1441},{"sla_minutes":True},
                        {"sla_minutes":"30"},{"demo":"false"},{"owner_id":99}):
            self.assertEqual(self.put_company(**changes).status_code,422,changes)
        for ident in ("repair","p123", "p"+"a"*32, "pGGGGGGGG"):
            self.assertEqual(self.put_company(ident=ident).status_code,422)
        response=self.client.put(PREFIX+"/companies/p1234abcd",json={"name":"No token","sla_minutes":30,"demo":True})
        self.assertEqual(response.status_code,403)

    def test_custom_company_sla_and_mode_reach_actual_task_without_cross_company_leaks(self):
        self.assertEqual(self.put_company(demo=True).status_code,200)
        self.assertEqual(self.put_company(ident="p00000002",demo=False).status_code,200)
        for ident,tag in (("p1234abcd","demo"),("p00000002","pilot")):
            row=self.create(company=ident)
            self.assertEqual(row["due_at"]-row["created_at"],45*60)
            with SessionLocal() as db:
                task=db.get(Task,row["task_id"])
                self.assertIn(tag,task.tags_json)
                self.assertEqual(task.user_id,f"leadpulse:{ident}:{OWNER}")
            other="p00000002" if ident=="p1234abcd" else "p1234abcd"
            self.assertEqual(self.call("GET",f"/companies/{other}/leads/{row['id']}").status_code,404)
            self.assertEqual(self.call("GET",f"/companies/{ident}/metrics",user=99).status_code,404)

    def test_parallel_company_save_creates_one_company(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.put_company(),range(2)))
        self.assertTrue(all(r.status_code==200 for r in results),[r.text for r in results])
        self.assertEqual(sum(not r.json()["already_created"] for r in results),1)

    def test_existing_foreign_company_cannot_be_reclaimed(self):
        with SessionLocal() as db:
            db.add(api.Company(id="p1234abcd",name="Other",owner_id=99,demo=True,sla_minutes=30))
            db.commit()
        self.assertEqual(self.put_company().status_code,409)
        with SessionLocal() as db:self.assertEqual(db.get(api.Company,"p1234abcd").owner_id,99)

    def test_lead_filters_classify_statuses_and_exact_deadline(self):
        now=1800000000.0
        expected={"all":set(),"new":set(),"overdue":set(),"contacted":set(),"closed":set()}
        for i,(status,due) in enumerate((("new",now+1),("new",now),("new",now-1),
                                       ("contacted",now-1),("won",now-1),("lost",now-1))):
            item=self.create(key=f"filter:{i}")
            with SessionLocal() as db:
                row=db.get(api.Lead,item["id"]);row.status=status;row.due_at=due;db.commit()
            expected["all"].add(item["id"])
            if status=="new":expected["new"].add(item["id"])
            if status=="new" and due<=now:expected["overdue"].add(item["id"])
            if status=="contacted":expected["contacted"].add(item["id"])
            if status in ("won","lost"):expected["closed"].add(item["id"])
        with patch.object(api.time,"time",return_value=now):
            for view,ids in expected.items():
                response=self.call("GET",f"/companies/repair/leads?view={view}")
                self.assertEqual(response.status_code,200,response.text)
                result=response.json()
                self.assertEqual({r["id"] for r in result["items"]},ids,view)
                self.assertEqual(result["total"],len(ids))
                self.assertEqual(result["view"],view)

    def test_lead_filter_is_applied_before_pagination(self):
        for i in range(12):
            row=self.create(key=f"closed:{i}")
            self.call("PATCH",f"/companies/repair/leads/{row['id']}",{"status":"lost","expected_version":1})
            self.create(key=f"open:{i}")
        first=self.call("GET","/companies/repair/leads?view=closed").json()
        second=self.call("GET","/companies/repair/leads?view=closed&offset=10").json()
        self.assertEqual((len(first["items"]),first["has_more"],first["total"]),(10,True,12))
        self.assertEqual((len(second["items"]),second["has_more"],second["total"]),(2,False,12))
        self.assertTrue(all(r["status"]=="lost" for r in first["items"]+second["items"]))
        self.assertEqual(len({r["id"] for r in first["items"]+second["items"]}),12)
        self.assertEqual(self.call("GET","/companies/repair/leads?view=closed&offset=20").json()["items"],[])

    def test_lead_filter_syncs_completed_task_before_filtering(self):
        row=self.create();self.age(row)
        with SessionLocal() as db:db.get(Task,row["task_id"]).status="done";db.commit()
        self.assertEqual(self.call("GET","/companies/repair/leads?view=overdue").json()["total"],0)
        self.assertEqual(self.call("GET","/companies/repair/leads?view=contacted").json()["total"],1)
        self.assertEqual(self.call("GET",f"/companies/repair/leads/{row['id']}").json()["reminder_state"],"cancelled")

    def test_lead_filters_validate_and_preserve_company_and_actor_boundaries(self):
        self.create(company="video")
        self.assertEqual(self.call("GET","/companies/repair/leads?view=new").json()["total"],0)
        self.assertEqual(self.call("GET","/companies/video/leads?view=new").json()["total"],1)
        self.assertEqual(self.call("GET","/companies/video/leads?view=new",user=99).status_code,404)
        self.assertEqual(self.call("GET","/companies/private/leads?view=all").status_code,404)
        self.assertEqual(self.call("GET","/companies/repair/leads?view=invalid").status_code,422)
        self.assertEqual(self.call("GET","/companies/repair/leads?view=all&offset=-1").status_code,422)
        self.assertEqual(self.client.get(PREFIX+"/companies/repair/leads?view=all").status_code,403)

    def search(self,q,company="repair",**extra):
        return self.call("POST",f"/companies/{company}/leads/search",{"q":q,**extra})

    def test_search_unicode_substring_in_customer_and_request(self):
        first=self.create(customer="АнНа ЁлКина",request="Ремонт НоутБуКа ThinkPad")
        second=self.create(key="search:2",customer="STRASSE",request="Съёмка видео")
        for q,ident in (("  анНА  ",first["id"]),("ёлК",first["id"]),("ноутБУ",first["id"]),
                        ("THINKpad",first["id"]),("straße",second["id"])):
            data=self.search(q).json()
            self.assertEqual([r["id"] for r in data["items"]],[ident],q)
        engine.dispose()
        self.assertEqual(self.search("АННА").json()["total"],1)

    def test_search_symbols_are_literals_and_contacts_are_not_searched(self):
        self.create(customer="Test 100%_quote'",contact="secret-contact",request="Example")
        self.create(key="other",customer="Ordinary",request="Other")
        self.assertEqual(self.search("%_").json()["total"],1)
        self.assertEqual(self.search("' OR 1=1 --").json()["total"],0)
        self.assertEqual(self.search("secret-contact").json()["total"],0)
        self.assertEqual(self.search("   ").json()["total"],2)

    def test_search_combines_view_and_pagination_and_clears(self):
        for i in range(12):self.create(key=f"search:{i}",request="Нужен ремонт")
        closed=self.create(key="closed-match",request="Нужен ремонт")
        self.call("PATCH",f"/companies/repair/leads/{closed['id']}",{"status":"lost","expected_version":1})
        self.create(key="non-match",request="Другой запрос")
        first=self.search("РЕМОНТ",view="new").json()
        second=self.search("РЕМОНТ",view="new",offset=10).json()
        self.assertEqual((first["total"],len(first["items"]),first["has_more"]),(12,10,True))
        self.assertEqual((second["total"],len(second["items"]),second["has_more"]),(12,2,False))
        self.assertEqual(self.search("ремонт",view="closed").json()["total"],1)
        self.assertEqual(self.search("",view="new").json()["total"],13)

    def test_search_access_limits_and_get_compatibility(self):
        self.create(company="video",customer="Isolated")
        self.assertEqual(self.search("Isolated").json()["total"],0)
        self.assertEqual(self.search("Isolated",company="video").json()["total"],1)
        self.assertEqual(self.call("POST","/companies/video/leads/search",{"q":"Isolated"},user=99).status_code,404)
        self.assertEqual(self.search("x"*161).status_code,422)
        self.assertEqual(self.search("x",view="invalid").status_code,422)
        self.assertEqual(self.search("x",offset=-1).status_code,422)
        self.assertEqual(self.client.post(PREFIX+"/companies/repair/leads/search",json={"q":"x"}).status_code,403)
        self.assertEqual(self.call("GET","/companies/video/leads?q=isolated").json()["total"],1)

    def test_bot_search_workflow_against_real_api_and_isolated_database(self):
        import asyncio
        import time
        from aiogram import Bot, Dispatcher
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.methods import SendMessage
        from aiogram.types import Update
        root=Path(__file__).parents[3]
        def load(name,path):
            spec=importlib.util.spec_from_file_location(name,path)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            return module
        capture=load("capture_search",root/"tests/test_leadpulse.py")
        bot_module=load("search_workflow_bot",root/"tg_LogicPulse_bot/handlers/leadpulse.py")
        leads=[self.create(key=f"workflow:{i}",customer=f"Анна {i}") for i in range(12)]
        self.create(key="other-customer",customer="Другой клиент")
        self.create(company="video",customer="Анна в другой компании")

        async def run():
            session=capture.CaptureSession();bot=Bot("123456:"+"A"*35,session=session)
            dp=Dispatcher(storage=MemoryStorage());dp.include_router(bot_module.router)
            index=0
            async def real_api(method,path,user,data=None,params=None):
                result=self.client.request(method,PREFIX+path,json=data,params=params,
                    headers={**headers,"X-Telegram-User-Id":str(user)})
                if result.status_code>=400:raise bot_module.LeadPulseError("Test API request failed")
                return result.json()
            bot_module.request=real_api
            async def feed(data=None,text=None):
                nonlocal index
                index+=1;person={"id":OWNER,"is_bot":False,"first_name":"Fixture"}
                message={"message_id":index,"date":int(time.time()),"from":person,
                    "chat":{"id":OWNER,"type":"private"}}
                update={"update_id":index}
                if data:update["callback_query"]={"id":str(index),"from":person,"chat_instance":"test","data":data,"message":message}
                else:message["text"]=text;update["message"]=message
                await dp.feed_update(bot,Update.model_validate(update))
                return [c for c in session.calls if isinstance(c,SendMessage)][-1]
            try:
                await feed(data="lp:s:repair:n")
                first=await feed(text="  АННА  ")
                self.assertIn("найдено: 12",first.text)
                keys=[b.callback_data for row in first.reply_markup.inline_keyboard for b in row]
                next_page=next(k for k in keys if k.startswith("lp:c:repair:10:n~"))
                token=next_page.rsplit("~",1)[1]
                second=await feed(data=next_page)
                cards=[b.callback_data for row in second.reply_markup.inline_keyboard for b in row if b.callback_data.startswith("lp:v:")]
                self.assertEqual(len(cards),2)
                opened=await feed(data=cards[0])
                action=next(b.callback_data for row in opened.reply_markup.inline_keyboard for b in row if ":1:r:" in b.callback_data)
                await feed(data=action)
                refreshed=await feed(data=f"lp:c:repair:0:n~{token}")
                self.assertIn("найдено: 11",refreshed.text)
                responded=await feed(data=f"lp:c:repair:0:r~{token}")
                self.assertIn("найдено: 1",responded.text)
                cleared=await feed(data="lp:x:repair:n")
                self.assertNotIn("Поиск:",cleared.text)
                self.assertIn("найдено: 12",cleared.text)
                for call in session.calls:
                    markup=getattr(call,"reply_markup",None)
                    if markup:
                        for row in markup.inline_keyboard:
                            for b in row:self.assertLessEqual(len(b.callback_data.encode()),64)
            finally:
                await dp.storage.close();await bot.session.close()
        asyncio.run(run())
        self.assertEqual(self.search("АННА",company="video").json()["total"],1)
        with SessionLocal() as db:
            self.assertEqual(sum(db.get(Task,row["task_id"]).status=="done" for row in leads),1)

    def test_working_status_preserves_first_response_obligation(self):
        row = self.create()
        path = f"/companies/repair/leads/{row['id']}"
        self.age(row)
        for version, status in [(1, "in_progress"), (2, "waiting")]:
            response = self.call("PATCH", path, {"expected_version":version, "status":status})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIsNone(response.json()["responded_at"])
            self.assertEqual(response.json()["reminder_state"], "pending")
        self.assertEqual(len(self.call("POST", "/reminders/claim").json()["items"]), 1)
        response = self.call("PATCH", path, {"expected_version":3,"status":"contacted"})
        self.assertIsNotNone(response.json()["responded_at"])
        with SessionLocal() as db:
            self.assertEqual(db.get(Task, row["task_id"]).status, "done")

    def test_notes_are_persistent_idempotent_and_do_not_finish_task(self):
        row = self.create()
        path = f"/companies/repair/leads/{row['id']}/notes/" + "a"*32
        body = {"expected_version":1,"text":"Обсудили <бюджет>. Перезвонить."}
        first = self.call("PUT", path, body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.call("PUT", path, body).status_code, 200)
        engine.dispose()
        history = self.call("GET", path.rsplit("/",1)[0]).json()
        self.assertEqual(history["total"], 1)
        self.assertEqual(history["items"][0]["text"], body["text"])
        with SessionLocal() as db:
            self.assertEqual(db.get(Task, row["task_id"]).status, "open")
            self.assertEqual(db.get(api.Lead,row["id"]).version, 2)
            self.assertFalse(any(body["text"] in x.action for x in db.scalars(select(api.Event))))

    def test_note_validation_stale_draft_and_scope(self):
        row = self.create()
        path = f"/companies/repair/leads/{row['id']}/notes/" + "b"*32
        for text in [" ", "x"*1001]:
            self.assertEqual(self.call("PUT",path,{"expected_version":1,"text":text}).status_code,422)
        body={"expected_version":1,"text":"Internal note"}
        self.assertEqual(self.call("PUT",path,body,user=99).status_code,404)
        self.assertEqual(self.call("PUT",path.replace('/repair/','/video/'),body).status_code,404)
        self.call("PATCH",path.split('/notes/')[0],{"expected_version":1,"status":"contacted"})
        self.assertEqual(self.call("PUT",path,body).status_code,409)

    def schedule_contact(self, row, version=1, key="c"*32, **changes):
        import time
        body={"expected_version":version,"operation_id":key,
              "due_at":time.time()+3600,"action":"Уточнить решение клиента",**changes}
        path=f"/companies/{row['company_id']}/leads/{row['id']}/next-contact"
        response=self.call("PUT",path,body)
        return path,body,response

    def test_next_contact_survives_restart_and_duplicate_save(self):
        row=self.create()
        path,body,response=self.schedule_contact(row)
        self.assertEqual(response.status_code,200,response.text)
        again=self.call("PUT",path,body)
        self.assertEqual(again.status_code,200,again.text)
        engine.dispose()
        detail=self.call("GET",path.removesuffix('/next-contact')).json()
        self.assertEqual(detail['next_contact']['action'],body['action'])
        self.assertEqual(detail['next_contact']['due_at'],body['due_at'])
        self.assertEqual(detail['version'],2)
        changed={**body,"action":"Different"}
        self.assertEqual(self.call("PUT",path,changed).status_code,409)

    def test_next_contact_requires_future_valid_date_and_open_card(self):
        row=self.create()
        path,body,_=self.schedule_contact(row,due_at=1)
        self.assertEqual(self.call("PUT",path,body).status_code,422)
        for value in ["not a date",-1,True]:
            self.assertEqual(self.call("PUT",path,{**body,"due_at":value}).status_code,422)
        _,body,_=self.schedule_contact(row,action=" ")
        self.assertEqual(self.call("PUT",path,body).status_code,422)
        self.call("PATCH",path.removesuffix('/next-contact'),{"expected_version":1,"status":"lost"})
        _,_,response=self.schedule_contact(row,version=2)
        self.assertEqual(response.status_code,409)

    def test_closing_or_clearing_next_contact_stops_owner_reminder(self):
        row=self.create()
        path,body,response=self.schedule_contact(row)
        self.assertEqual(response.status_code,200,response.text)
        with SessionLocal() as db:
            db.get(api.NextContact,row['id']).due_at=1
            db.commit()
        self.call("PATCH",path.removesuffix('/next-contact'),{"expected_version":2,"status":"won"})
        self.assertEqual(self.call("POST","/next-contacts/claim").json()['items'],[])
        other=self.create(key="other")
        path,body,response=self.schedule_contact(other)
        cleared=self.call("PUT",path,{"expected_version":2,"operation_id":"d"*32,"due_at":None,"action":""})
        self.assertEqual(cleared.status_code,200,cleared.text)
        self.assertIsNone(self.call("GET",path.removesuffix('/next-contact')).json()['next_contact'])

    def test_first_response_does_not_cancel_next_contact(self):
        row=self.create()
        path,_,_=self.schedule_contact(row)
        self.call("PATCH",path.removesuffix('/next-contact'),{"expected_version":2,"status":"contacted"})
        with SessionLocal() as db:
            db.get(api.NextContact,row['id']).due_at=1
            db.commit()
        items=self.call("POST","/next-contacts/claim").json()['items']
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]['lead']['id'],row['id'])
        self.assertEqual(self.call("POST","/next-contacts/claim").json()['items'],[])

    def test_next_contact_scope_stale_edit_and_private_history(self):
        row=self.create()
        path,body,_=self.schedule_contact(row)
        for user,company in [(99,'repair'),(OWNER,'video')]:
            target=path.replace('/repair/','/'+company+'/')
            self.assertEqual(self.call('PUT',target,body,user=user).status_code,404)
        self.assertEqual(self.call('PUT',path,{**body,'operation_id':'e'*32}).status_code,409)
        self.assertEqual(self.call('POST','/next-contacts/claim',user=99).json()['items'],[])

    def test_rescheduling_invalidates_claim_and_unknown_delivery_is_not_retried(self):
        row=self.create()
        path,_,_=self.schedule_contact(row)
        with SessionLocal() as db:
            db.get(api.NextContact,row['id']).due_at=1
            db.commit()
        claimed=self.call('POST','/next-contacts/claim').json()['items'][0]
        _,_,response=self.schedule_contact(row,version=2,key='f'*32)
        self.assertEqual(response.status_code,200,response.text)
        check=self.client.get(PREFIX+path+'-ready',params={'token':claimed['token']},headers=headers)
        self.assertFalse(check.json()['active'])
        self.assertEqual(self.call('POST',path+'-result',{'token':claimed['token'],'outcome':'sent'}).status_code,409)
        with SessionLocal() as db:
            db.get(api.NextContact,row['id']).due_at=1
            db.commit()
        current=self.call('POST','/next-contacts/claim').json()['items'][0]
        result=self.call('POST',path+'-result',{'token':current['token'],'outcome':'unknown'})
        self.assertEqual(result.json()['state'],'unknown')
        engine.dispose()
        self.assertEqual(self.call('POST','/next-contacts/claim').json()['items'],[])

    def test_parallel_next_contact_claim_is_single(self):
        row=self.create()
        self.schedule_contact(row)
        with SessionLocal() as db:
            db.get(api.NextContact,row['id']).due_at=1
            db.commit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.call('POST','/next-contacts/claim').json(),range(2)))
        self.assertEqual(sum(len(x['items']) for x in results),1)

    def test_note_history_has_bounded_pages_and_cross_company_denial(self):
        row=self.create()
        path=f"/companies/repair/leads/{row['id']}/notes"
        for i in range(5):
            response=self.call('PUT',path+'/'+f'{i:032x}',{'expected_version':i+1,'text':f'Note {i}'})
            self.assertEqual(response.status_code,200,response.text)
        first=self.call('GET',path).json()
        second=self.call('GET',path+'?offset=3').json()
        self.assertEqual((len(first['items']),len(second['items'])),(3,2))
        self.assertTrue(first['has_more']);self.assertFalse(second['has_more'])
        self.assertEqual(self.call('GET',path.replace('/repair/','/video/')).status_code,404)
        self.assertEqual(self.call('GET',path+'?offset=-1').status_code,422)

    def test_task_completion_keeps_work_status_and_next_contact(self):
        row=self.create()
        self.schedule_contact(row)
        path=f"/companies/repair/leads/{row['id']}"
        self.call('PATCH',path,{'expected_version':2,'status':'waiting'})
        with SessionLocal() as db:
            db.get(Task,row['task_id']).status='done';db.commit()
        response=self.call('GET',path).json()
        self.assertEqual(response['status'],'waiting')
        self.assertIsNotNone(response['responded_at'])
        self.assertIsNotNone(response['next_contact'])

    def test_followup_filter_combines_search_and_excludes_closed_cards(self):
        rows=[self.create(key=f'contact-filter:{i}',customer='Анна '+str(i)) for i in range(3)]
        for i,row in enumerate(rows[:2]):
            self.schedule_contact(row,key=f'{i:032x}')
        self.call('PATCH',f"/companies/repair/leads/{rows[1]['id']}",{'expected_version':2,'status':'lost'})
        self.call('PATCH',f"/companies/repair/leads/{rows[0]['id']}",{'expected_version':2,'status':'waiting'})
        result=self.search('АННА',view='followup').json()
        self.assertEqual([x['id'] for x in result['items']],[rows[0]['id']])
        self.assertEqual(self.search('АННА',view='waiting').json()['total'],1)
        self.assertEqual(self.search('АННА',view='new').json()['total'],2)

    def complete_contact(self, row, version=2, operation_id="c"*32, company="repair", user=OWNER):
        return self.call("POST", f"/companies/{company}/leads/{row['id']}/next-contact/complete",
            {"expected_version":version,"operation_id":operation_id}, user=user)

    def test_complete_contact_records_history_and_keeps_first_response_open(self):
        row=self.create()
        self.schedule_contact(row,action="Уточнить решение")
        response=self.complete_contact(row)
        self.assertEqual(response.status_code,200,response.text)
        detail=response.json()
        self.assertIsNone(detail['next_contact'])
        self.assertEqual((detail['status'],detail['version'],detail['note_count']),('new',3,1))
        self.assertIsNone(detail['responded_at'])
        self.assertEqual(detail['reminder_state'],'pending')
        with SessionLocal() as db:
            self.assertEqual(db.get(Task,row['task_id']).status,'open')
            self.assertEqual(db.get(api.NextContact,row['id']).state,'completed')
            note=db.scalar(select(api.LeadNote))
            self.assertIn('Контакт выполнен.',note.text)
            self.assertIn('Уточнить решение',note.text)
            self.assertIn('МСК',note.text)
        self.assertEqual(self.search('',view='followup').json()['total'],0)
        self.assertEqual(self.call('POST','/next-contacts/claim').json()['items'],[])

    def test_repeated_completion_is_idempotent_after_new_plan_and_restart(self):
        row=self.create();self.schedule_contact(row)
        self.assertEqual(self.complete_contact(row).status_code,200)
        self.schedule_contact(row,version=3,key='d'*32)
        engine.dispose()
        result=self.complete_contact(row)
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['version'],4)
        self.assertEqual(result.json()['next_contact']['operation_id'],'d'*32)
        self.assertEqual(result.json()['note_count'],1)
        with SessionLocal() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(api.Event).where(api.Event.action=='contact_completed')),1)

    def test_stale_completion_cannot_finish_a_rescheduled_or_changed_card(self):
        row=self.create();self.schedule_contact(row)
        self.assertEqual(self.complete_contact(row,version=1).status_code,409)
        self.schedule_contact(row,version=2,key='d'*32)
        self.assertEqual(self.complete_contact(row,version=3).status_code,409)
        with SessionLocal() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(api.LeadNote)),0)
            self.assertEqual(db.get(api.NextContact,row['id']).state,'pending')

    def test_completion_enforces_scope_and_requires_active_plan(self):
        row=self.create()
        self.assertEqual(self.complete_contact(row,version=1).status_code,409)
        path,body,_=self.schedule_contact(row)
        self.assertEqual(self.complete_contact(row,company='video').status_code,404)
        self.assertEqual(self.complete_contact(row,user=99).status_code,404)
        self.call('PUT',path,{**body,'operation_id':'e'*32,'expected_version':2,'due_at':None,'action':''})
        self.assertEqual(self.complete_contact(row,version=3).status_code,409)
        self.call('PATCH',path.removesuffix('/next-contact'),{'expected_version':3,'status':'lost'})
        self.assertEqual(self.complete_contact(row,version=4).status_code,409)

    def test_completing_claimed_contact_blocks_ready_and_late_result(self):
        row=self.create();path,_,_=self.schedule_contact(row)
        with SessionLocal() as db:
            db.get(api.NextContact,row['id']).due_at=1;db.commit()
        claimed=self.call('POST','/next-contacts/claim').json()['items'][0]
        self.assertEqual(self.complete_contact(row).status_code,200)
        self.assertFalse(self.call('GET',path+'-ready?token='+claimed['token']).json()['active'])
        result=self.call('POST',path+'-result',{'token':claimed['token'],'outcome':'sent'})
        self.assertEqual(result.json()['state'],'completed')
        self.assertEqual(self.call('POST','/next-contacts/claim').json()['items'],[])

    def test_parallel_contact_completion_has_one_history_entry(self):
        row=self.create();self.schedule_contact(row)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.complete_contact(row),range(2)))
        self.assertTrue(all(r.status_code in (200,409) for r in results),[r.text for r in results])
        self.assertTrue(any(r.status_code==200 for r in results))
        with SessionLocal() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(api.LeadNote)),1)
            self.assertEqual(db.get(api.Lead,row['id']).version,3)

    def test_agenda_uses_moscow_midnight_and_disjoint_time_boundaries(self):
        from datetime import datetime
        now=datetime.fromisoformat('2026-12-18T21:15:00+00:00').timestamp()
        end=datetime.fromisoformat('2026-12-19T21:00:00+00:00').timestamp()
        stamps=[now-1,now,now+1,end-1,end]
        ids=[]
        for i,stamp in enumerate(stamps):
            row=self.create(key=f'agenda:{i}');self.schedule_contact(row)
            with SessionLocal() as db:
                db.get(api.NextContact,row['id']).due_at=stamp;db.commit()
            ids.append(row['id'])
        with patch.object(api.time,'time',return_value=now):
            today=self.call('GET','/agenda').json();overdue=self.call('GET','/agenda?view=overdue').json()
        self.assertEqual(today['day_end'],end)
        self.assertEqual([x['id'] for x in today['items']],ids[1:4])
        self.assertEqual([x['id'] for x in overdue['items']],ids[:1])

    def test_agenda_combines_owned_companies_but_excludes_foreign_and_inactive_plans(self):
        rows=[]
        for i in range(7):
            row=self.create(company='video' if i==0 else 'repair',key=f'agenda-state:{i}')
            self.schedule_contact(row);rows.append(row)
        with SessionLocal() as db:
            for i,row in enumerate(rows):
                db.get(api.NextContact,row['id']).due_at=1
                if i==2:db.get(api.NextContact,row['id']).state='completed'
                if i==3:db.get(api.NextContact,row['id']).state='cancelled'
                if i==4:db.get(api.Lead,row['id']).status='lost'
                if i==5:
                    db.get(api.NextContact,row['id']).company_id='private'
                    db.get(api.Lead,row['id']).company_id='private'
                if i==6:db.get(api.NextContact,row['id']).company_id='video'
            db.commit()
        response=self.call('GET','/agenda?view=overdue').json()
        self.assertEqual({x['id'] for x in response['items']},{x['id'] for x in rows[:2]})
        self.assertTrue(all(x['company_demo'] for x in response['items']))
        self.assertEqual(self.call('GET','/agenda?view=overdue',user=555).json()['items'],[])

    def test_agenda_paginates_in_time_order_and_validates_input(self):
        for i in range(12):
            row=self.create(key=f'agenda-page:{i}');self.schedule_contact(row)
            with SessionLocal() as db:
                db.get(api.NextContact,row['id']).due_at=12-i;db.commit()
        first=self.call('GET','/agenda?view=overdue').json()
        second=self.call('GET','/agenda?view=overdue&offset=10').json()
        self.assertEqual((first['total'],len(first['items']),first['has_more']),(12,10,True))
        self.assertEqual((len(second['items']),second['has_more']),(2,False))
        self.assertEqual([x['next_contact']['due_at'] for x in first['items']+second['items']],list(range(1,13)))
        for query in ('view=all','offset=-1','offset=1000001'):
            self.assertEqual(self.call('GET','/agenda?'+query).status_code,422)
        response=self.client.get(PREFIX+'/agenda',headers={'X-Telegram-User-Id':str(OWNER)})
        self.assertEqual(response.status_code,403)

    def test_crm_bot_flow_uses_real_api_and_isolated_sqlite(self):
        import asyncio,time
        from datetime import datetime,timedelta,timezone
        from aiogram import Bot,Dispatcher
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.methods import SendMessage
        from aiogram.types import Update
        root=Path(__file__).parents[3]
        def load(name,path):
            spec=importlib.util.spec_from_file_location(name,path)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            return module
        capture=load('crm_capture',root/'tests/test_leadpulse.py')
        module=load('crm_bot',root/'tg_LogicPulse_bot/handlers/leadpulse.py')
        row=self.create(customer='Тест CRM')
        path=f"/companies/repair/leads/{row['id']}"
        async def run():
            session=capture.CaptureSession();bot=Bot('123456:'+'A'*35,session=session)
            dp=Dispatcher(storage=MemoryStorage());dp.include_router(module.router)
            counter=0
            async def real_api(method,path,user,data=None,params=None):
                result=self.client.request(method,PREFIX+path,json=data,params=params,
                    headers={**headers,'X-Telegram-User-Id':str(user)})
                self.assertEqual(result.status_code,200,result.text)
                return result.json()
            module.request=real_api
            async def feed(data=None,text=None):
                nonlocal counter
                counter+=1;person={'id':OWNER,'is_bot':False,'first_name':'Fixture'}
                message={'message_id':counter,'date':int(time.time()),'from':person,'chat':{'id':OWNER,'type':'private'}}
                update={'update_id':counter}
                if data:update['callback_query']={'id':str(counter),'from':person,'chat_instance':'test','data':data,'message':message}
                else:message['text']=text;update['message']=message
                await dp.feed_update(bot,Update.model_validate(update))
                return [m for m in session.calls if isinstance(m,SendMessage)][-1]
            def button(message,label):
                return next(b.callback_data for buttons in message.reply_markup.inline_keyboard for b in buttons if b.text==label)
            try:
                screen=await feed(data=f"lp:v:repair:{row['id']}")
                menu=await feed(data=button(screen,'Сменить статус'))
                screen=await feed(data=button(menu,'В работе'))
                history=await feed(data=button(screen,'Заметки'))
                await feed(data=button(history,'Добавить заметку'))
                preview=await feed(text='Обсудили <срок>')
                screen=await feed(data=button(preview,'Сохранить'))
                await feed(data=button(screen,'Следующий контакт'))
                date=(datetime.now(timezone(timedelta(hours=3)))+timedelta(days=2)).strftime('%d.%m.%Y %H:%M')
                await feed(text=date)
                preview=await feed(text='Уточнить решение')
                screen=await feed(data=button(preview,'Сохранить'))
                self.assertIn('Следующий контакт:',screen.text)
                with SessionLocal() as db:
                    db.get(api.NextContact,row['id']).due_at=1;db.commit()
                overview=await feed(data='lp:g:overdue:0')
                self.assertIn('Контактов: 1',overview.text)
                open_card=next(b.callback_data for bs in overview.reply_markup.inline_keyboard for b in bs
                               if b.callback_data.startswith('lp:e:'))
                screen=await feed(data=open_card)
                self.assertIn('Следующий контакт:',screen.text)
                before=len([m for m in session.calls if isinstance(m,SendMessage)])
                await module.notify_contacts_once(bot)
                await module.notify_contacts_once(bot)
                self.assertEqual(len([m for m in session.calls if isinstance(m,SendMessage)])-before,1)
                notification=[m for m in session.calls if isinstance(m,SendMessage)][-1]
                confirmation=await feed(data=button(notification,'Связались'))
                screen=await feed(data=button(confirmation,'Подтвердить контакт'))
                self.assertNotIn('Следующий контакт:',screen.text)
                self.assertEqual(self.search('',view='followup').json()['total'],0)
                self.assertEqual(self.call('GET','/agenda?view=overdue').json()['total'],0)
                detail=self.call('GET',path).json()
                self.assertEqual(detail['status'],'in_progress')
                self.assertIsNone(detail['responded_at'])
                screen=await feed(data=button(screen,'Ответили клиенту'))
                screen=await feed(data=button(screen,'Успех'))
                self.assertNotIn('Следующий контакт:',screen.text)
                for method in session.calls:
                    markup=getattr(method,'reply_markup',None)
                    if markup:
                        for buttons in markup.inline_keyboard:
                            for b in buttons:self.assertLessEqual(len(b.callback_data.encode()),64)
            finally:
                await dp.storage.close();await bot.session.close()
        asyncio.run(run())
        with SessionLocal() as db:
            self.assertEqual(db.get(Task,row['task_id']).status,'done')
            self.assertEqual(db.get(api.Lead,row['id']).status,'won')
            self.assertEqual(db.get(api.NextContact,row['id']).state,'cancelled')
            self.assertEqual(db.scalar(select(func.count()).select_from(api.LeadNote)),2)

    def test_additive_schema_upgrade_keeps_existing_lead_and_task(self):
        row=self.create()
        api.LeadNote.__table__.drop(engine)
        api.NextContact.__table__.drop(engine)
        Base.metadata.create_all(engine)
        detail=self.call('GET',f"/companies/repair/leads/{row['id']}").json()
        self.assertEqual(detail['customer'],row['customer'])
        self.assertEqual(detail['note_count'],0)
        self.assertIsNone(detail['next_contact'])
        with SessionLocal() as db:
            self.assertEqual(db.get(Task,row['task_id']).status,'open')

if __name__ == "__main__":
    unittest.main(verbosity=2)


