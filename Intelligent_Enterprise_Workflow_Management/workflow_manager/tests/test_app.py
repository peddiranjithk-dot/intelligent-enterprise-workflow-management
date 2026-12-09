"""Run with:  python -m unittest discover -s tests -v"""
import os
import sys
import tempfile
import unittest

# Use a throw-away database and make the project importable.
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["WORKFLOW_DB"] = _tmp.name
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as flowdesk  # noqa: E402
import intelligence  # noqa: E402


class IntelligenceTests(unittest.TestCase):
    def test_routine_leave_is_low(self):
        _, priority, _ = intelligence.analyze("Leave", "Holiday", "Leave", 0)
        self.assertEqual(priority, "Low")

    def test_urgent_outage_is_critical(self):
        _, priority, _ = intelligence.analyze(
            "Production outage", "Urgent: security breach, blocked", "IT Support", 0)
        self.assertEqual(priority, "Critical")

    def test_route_rules(self):
        self.assertEqual(intelligence.build_route("employee", 0, "Low"), ["manager"])
        self.assertEqual(intelligence.build_route("employee", 60000, "Low"), ["manager", "admin"])
        self.assertEqual(intelligence.build_route("employee", 0, "Critical"), ["manager", "admin"])
        self.assertEqual(intelligence.build_route("manager", 0, "Low"), ["admin"])
        self.assertEqual(intelligence.build_route("admin", 0, "Low"), [])


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.client = flowdesk.app.test_client()

    def login(self, email, password):
        c = flowdesk.app.test_client()
        with c.session_transaction() as s:
            s["csrf_token"] = "t"
        r = c.post("/login", data={"email": email, "password": password, "csrf_token": "t"})
        self.assertEqual(r.status_code, 302)
        with c.session_transaction() as s:  # login clears the session, so re-plant the token
            s["csrf_token"] = "t"
        return c

    def post(self, c, url, **data):
        data["csrf_token"] = "t"
        return c.post(url, data=data, follow_redirects=False)

    def latest_id(self):
        with flowdesk.app.app_context():
            return flowdesk.get_db().execute("SELECT MAX(id) FROM requests").fetchone()[0]

    def fetch(self, rid):
        with flowdesk.app.app_context():
            return dict(flowdesk.get_db().execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone())

    def test_login_required_and_bad_password(self):
        self.assertEqual(self.client.get("/dashboard").status_code, 302)
        with self.client.session_transaction() as s:
            s["csrf_token"] = "t"
        r = self.client.post("/login", data={"email": "admin@example.com", "password": "nope",
                                             "csrf_token": "t"})
        self.assertEqual(r.status_code, 200)

    def test_csrf_enforced(self):
        r = self.client.post("/login", data={"email": "a@b.c", "password": "x"})
        self.assertEqual(r.status_code, 400)

    def test_simple_request_manager_approves(self):
        eve = self.login("employee1@example.com", "employee123")
        self.post(eve, "/requests/new", title="Day off Friday", category="Leave",
                  description="Personal", amount="0")
        rid = self.latest_id()
        req = self.fetch(rid)
        self.assertEqual(req["route"], "manager")
        self.assertEqual(req["status"], "Pending")

        mark = self.login("manager.eng@example.com", "manager123")  # same department
        self.assertIsNotNone(req["approver_id"])
        self.post(mark, f"/requests/{rid}/action", action="approve", comment="ok")
        self.assertEqual(self.fetch(rid)["status"], "Approved")

    def test_high_value_escalates_to_admin(self):
        sam = self.login("employee2@example.com", "employee123")
        self.post(sam, "/requests/new", title="Servers", category="Purchase",
                  description="Rack servers", amount="90000")
        rid = self.latest_id()
        self.assertEqual(self.fetch(rid)["route"], "manager,admin")
        maya = self.login("manager.sales@example.com", "manager123")
        self.post(maya, f"/requests/{rid}/action", action="approve", comment="")
        req = self.fetch(rid)
        self.assertEqual(req["status"], "Pending")
        self.assertEqual(req["stage"], 1)
        admin = self.login("admin@example.com", "admin123")
        self.post(admin, f"/requests/{rid}/action", action="approve", comment="")
        self.assertEqual(self.fetch(rid)["status"], "Approved")

    def test_reject_requires_comment(self):
        eve = self.login("employee1@example.com", "employee123")
        self.post(eve, "/requests/new", title="Standing desk", category="Other",
                  description="", amount="0")
        rid = self.latest_id()
        admin = self.login("admin@example.com", "admin123")
        self.post(admin, f"/requests/{rid}/action", action="reject", comment="")
        self.assertEqual(self.fetch(rid)["status"], "Pending")
        self.post(admin, f"/requests/{rid}/action", action="reject", comment="Budget freeze")
        self.assertEqual(self.fetch(rid)["status"], "Rejected")

    def test_access_control(self):
        eve = self.login("employee1@example.com", "employee123")
        sam = self.login("employee2@example.com", "employee123")
        self.post(eve, "/requests/new", title="Private request", category="Other",
                  description="", amount="0")
        rid = self.latest_id()
        self.assertEqual(sam.get(f"/requests/{rid}").status_code, 403)
        self.assertEqual(self.post(sam, f"/requests/{rid}/action", action="approve").status_code, 403)
        self.assertEqual(eve.get("/admin/users").status_code, 403)
        self.assertEqual(eve.get("/api/stats").status_code, 403)

    def test_requester_can_cancel_but_not_self_approve(self):
        eve = self.login("employee1@example.com", "employee123")
        self.post(eve, "/requests/new", title="Test cancel", category="Other",
                  description="", amount="0")
        rid = self.latest_id()
        self.assertEqual(self.post(eve, f"/requests/{rid}/action", action="approve").status_code, 403)
        self.post(eve, f"/requests/{rid}/action", action="cancel")
        self.assertEqual(self.fetch(rid)["status"], "Cancelled")

    def test_admin_request_is_auto_approved(self):
        admin = self.login("admin@example.com", "admin123")
        self.post(admin, "/requests/new", title="Team lunch", category="Other",
                  description="", amount="0")
        self.assertEqual(self.fetch(self.latest_id())["status"], "Approved")

    def test_pages_render(self):
        for email, pw in [("admin@example.com", "admin123"),
                          ("manager.eng@example.com", "manager123"),
                          ("employee1@example.com", "employee123")]:
            c = self.login(email, pw)
            for url in ("/dashboard", "/requests", "/requests/new", "/requests/1",
                        "/api/analyze?title=urgent&category=Access&amount=100"):
                r = c.get(url)
                self.assertIn(r.status_code, (200, 403), f"{email} {url}")
        admin = self.login("admin@example.com", "admin123")
        self.assertEqual(admin.get("/admin/users").status_code, 200)
        self.assertEqual(admin.get("/api/stats").status_code, 200)

    def test_register(self):
        with self.client.session_transaction() as s:
            s["csrf_token"] = "t"
        r = self.client.post("/register", data={
            "name": "New Hire", "email": "new@example.com", "department": "HR",
            "password": "secret1", "csrf_token": "t"})
        self.assertEqual(r.status_code, 302)
        self.login("new@example.com", "secret1")


if __name__ == "__main__":
    unittest.main()
