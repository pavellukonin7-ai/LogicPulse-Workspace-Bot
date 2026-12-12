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

if __name__ == "__main__":
    unittest.main(verbosity=2)

